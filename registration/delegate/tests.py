import threading
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.forms import model_to_dict
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone
from django.contrib.auth.models import User
from django.urls import reverse

from fact_admin.models import RegistrationFlag
from registration.admin import registration_problems
from registration.models import (
    Delegate,
    Location,
    NewSchool,
    Registration,
    School,
    Workshop,
    WorkshopPick,
)


class CreateDelegatePOST(TestCase):
    def setUp(self):
        self.client = Client()

        self.school = School.objects.create(name="School")

        self.good_data = {
            "f_name": "First",
            "l_name": "Second",
            "email": "email@email.com",
            "password": "pass-1243__?",
            "pronouns": "she/her",
            "year": "Junior",
            "school_id": self.school.pk,
        }

        self.url = reverse("registration:delegates_create")

    def test_create_delegate_success(self):
        response = self.client.post(
            self.url, self.good_data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(User.objects.all().count(), 1)

        user = User.objects.get(
            first_name=self.good_data["f_name"],
            last_name=self.good_data["l_name"],
            username=self.good_data["email"],
            email=self.good_data["email"],
        )

        delegate = Delegate.objects.get(
            user=user,
            pronouns=self.good_data["pronouns"],
            year=self.good_data["year"],
            school_id=self.school.pk,
        )

    def test_email_already_exists(self):
        User.objects.create(username=self.good_data["email"], email=self.good_data["email"])

        response = self.client.post(
            self.url, self.good_data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(User.objects.all().count(), 1)

    def test_bad_password(self):
        data = self.good_data.copy()
        data["password"] = "pass"

        response = self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(User.objects.all().count(), 0)

    def test_invalid_email(self):
        data = self.good_data.copy()
        data["email"] = "email"

        response = self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(User.objects.all().count(), 0)

    def test_create_new_school(self):
        data = self.good_data.copy()
        del data["school_id"]
        data["other_school_name"] = "some other school"

        response = self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(User.objects.all().count(), 1)
        self.assertTrue(NewSchool.objects.filter(name="some other school").exists())


class DelegatesPOST(TestCase):
    def setUp(self):
        self.client = Client()

        self.school = School.objects.create(name="School")

        location_1 = Location.objects.create(
            building="Building", room_num="ABC", session=1, capacity=10
        )
        location_2 = Location.objects.create(
            building="Building", room_num="12", session=2, capacity=10
        )
        location_3 = Location.objects.create(
            building="Another building", room_num="ABC", session=3, capacity=10
        )

        self.workshop_1 = Workshop.objects.create(
            title="title 1", description="description 1", location=location_1, session=1
        )
        self.workshop_2 = Workshop.objects.create(
            title="title 2", description="description 2", location=location_2, session=2
        )
        self.workshop_3 = Workshop.objects.create(
            title="title 3", description="description 3", location=location_3, session=3
        )

        # Create user and delegate profile to register
        self.user = User.objects.create_user(
            username="email@email.com", email="email@email.com", password="password123"
        )
        self.delegate = Delegate.objects.create(
            user=self.user,
            pronouns="she/her",
            year="Junior",
            school=self.school,
            payment_status=Delegate.PaymentStatus.PAID,
            ticket_type=Delegate.TicketType.BUNDLE,
        )

        self.good_data = {
            "email": "email@email.com",
            "workshop_1_id": self.workshop_1.pk,
            "workshop_2_id": self.workshop_2.pk,
            "workshop_3_id": self.workshop_3.pk,
        }

        self.url = reverse("registration:delegates")
        self.client.force_login(self.user)

    def test_register_workshops_success(self):
        response = self.client.post(
            self.url, self.good_data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_1.pk, delegate_id=self.delegate.pk
            ).exists()
        )
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_2.pk, delegate_id=self.delegate.pk
            ).exists()
        )
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_3.pk, delegate_id=self.delegate.pk
            ).exists()
        )

    def test_logged_out_request_rejected(self):
        """Knowing a paid delegate's email must not register or log in as them"""
        self.client.logout()

        response = self.client.post(
            self.url, self.good_data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 403)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(Registration.objects.exists())

    def test_email_in_body_cannot_target_another_delegate(self):
        other_user = User.objects.create_user(
            username="other@email.com", email="other@email.com", password="password123"
        )
        other_delegate = Delegate.objects.create(
            user=other_user,
            school=self.school,
            payment_status=Delegate.PaymentStatus.PAID,
            ticket_type=Delegate.TicketType.BUNDLE,
        )
        data = self.good_data.copy()
        data["email"] = other_user.email

        response = self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            int(self.client.session["_auth_user_id"]), self.user.pk
        )
        self.assertFalse(Registration.objects.filter(delegate=other_delegate).exists())
        self.assertEqual(Registration.objects.filter(delegate=self.delegate).count(), 3)

    def test_non_delegate_rejected(self):
        self.client.force_login(User.objects.create(username="not-a-delegate"))

        response = self.client.post(
            self.url, self.good_data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 403)

    def test_registration_closed_rejected(self):
        RegistrationFlag.objects.create(label="registration-closed", value=True)

        response = self.client.post(
            self.url, self.good_data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Registration.objects.exists())

    def test_registration_closed_flag_off_allows_registration(self):
        RegistrationFlag.objects.create(label="registration-closed", value=False)

        response = self.client.post(
            self.url, self.good_data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 200)

    def test_registering_twice_takes_one_seat(self):
        # The last seat, so the second press also must not see itself as "full"
        self.workshop_1.location.capacity = 1
        self.workshop_1.location.save()

        for _ in range(2):
            response = self.client.post(
                self.url, self.good_data, content_type="application/json"
            )
            self.assertEqual(response.status_code, 200)

        self.assertEqual(Registration.objects.filter(delegate=self.delegate).count(), 3)

    def test_registering_again_replaces_picks(self):
        location = Location.objects.create(
            building="Building", room_num="99", session=1, capacity=10
        )
        new_pick = Workshop.objects.create(
            title="new", description="description", location=location, session=1
        )
        self.client.post(self.url, self.good_data, content_type="application/json")

        data = self.good_data.copy()
        data["workshop_1_id"] = new_pick.pk
        self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(
            set(
                Registration.objects.filter(delegate=self.delegate).values_list(
                    "workshop_id", flat=True
                )
            ),
            {new_pick.pk, self.workshop_2.pk, self.workshop_3.pk},
        )

    def test_registering_without_session_3(self):
        data = self.good_data.copy()
        del data["workshop_3_id"]

        response = self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Registration.objects.filter(delegate=self.delegate).count(), 2)

    def test_leaving_out_session_3_keeps_existing_pick(self):
        self.client.post(self.url, self.good_data, content_type="application/json")

        data = self.good_data.copy()
        data["workshop_3_id"] = -1
        response = self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Registration.objects.filter(delegate=self.delegate).count(), 3)

    def test_failed_change_keeps_existing_picks(self):
        location = Location.objects.create(
            building="Building", room_num="98", session=1, capacity=0
        )
        full = Workshop.objects.create(
            title="full", description="description", location=location, session=1
        )
        self.client.post(self.url, self.good_data, content_type="application/json")

        data = self.good_data.copy()
        data["workshop_1_id"] = full.pk
        response = self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(response.status_code, 409)
        self.assertTrue(
            Registration.objects.filter(
                delegate=self.delegate, workshop=self.workshop_1
            ).exists()
        )

    def test_email_failure_still_reports_success(self):
        with patch(
            "registration.delegate.views.send_mail", side_effect=OSError("smtp down")
        ), self.assertLogs("registration.delegate.views", level="ERROR"):
            response = self.client.post(
                self.url, self.good_data, content_type="application/json"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Registration.objects.filter(delegate=self.delegate).count(), 3)

    def test_database_rejects_duplicate_registration(self):
        Registration.objects.create(delegate=self.delegate, workshop=self.workshop_1)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Registration.objects.create(
                delegate=self.delegate, workshop=self.workshop_1
            )

    def test_full_workshops(self):
        # set capacity of location to 1, and register someone else first
        location = Location.objects.create(
            building="new building", room_num="123", capacity=1, session=1
        )
        workshop = Workshop.objects.create(
            title="new workshop title",
            description="description",
            location=location,
            session=1,
        )
        other_user = User.objects.create(username="user123", email="email123@email.com")
        other_delegate = Delegate.objects.create(
            user=other_user, year="Senior", school=self.school
        )
        Registration.objects.create(workshop=workshop, delegate=other_delegate)

        data = self.good_data.copy()
        data["workshop_1_id"] = workshop.pk

        response = self.client.post(self.url, data, content_type="application/json")
        self.assertEqual(response.status_code, 409)

    def test_workshop_without_room_rejected(self):
        workshop = Workshop.objects.create(
            title="no room yet", description="description", session=1
        )
        data = self.good_data.copy()
        data["workshop_1_id"] = workshop.pk

        response = self.client.post(self.url, data, content_type="application/json")

        self.assertEqual(response.status_code, 409)
        self.assertFalse(Registration.objects.filter(workshop=workshop).exists())

    def test_same_session_workshops(self):
        data = self.good_data.copy()
        data["workshop_2_id"] = self.workshop_1.pk  # Both workshop 1 and 2 in session 1

        response = self.client.post(self.url, data, content_type="application/json")
        self.assertEqual(response.status_code, 400)

    def test_unpaid_delegate_rejected(self):
        self.delegate.payment_status = Delegate.PaymentStatus.UNPAID
        self.delegate.save()

        response = self.client.post(self.url, self.good_data, content_type="application/json")
        self.assertEqual(response.status_code, 402)
        self.assertFalse(
            Registration.objects.filter(delegate_id=self.delegate.pk).exists()
        )

    def test_variety_show_only_ticket_rejected(self):
        self.delegate.ticket_type = Delegate.TicketType.VARIETY_SHOW
        self.delegate.save()

        response = self.client.post(self.url, self.good_data, content_type="application/json")
        self.assertEqual(response.status_code, 402)
        self.assertFalse(
            Registration.objects.filter(delegate_id=self.delegate.pk).exists()
        )


class DelegateMePUT(TestCase):
    def setUp(self):
        self.client = Client()

        self.school = School.objects.create(name="School")

        location_1 = Location.objects.create(
            building="Building", room_num="ABC", session=1, capacity=10
        )
        location_2 = Location.objects.create(
            building="Building", room_num="12", session=2, capacity=10
        )
        location_3 = Location.objects.create(
            building="Another building", room_num="ABC", session=3, capacity=10
        )

        self.workshop_1 = Workshop.objects.create(
            title="title 1", description="description 1", location=location_1, session=1
        )
        self.workshop_2 = Workshop.objects.create(
            title="title 2", description="description 2", location=location_2, session=2
        )
        self.workshop_3 = Workshop.objects.create(
            title="title 3", description="description 3", location=location_3, session=3
        )

        # Create unpaid delegate
        self.unpaid_user = User.objects.create_user(
            username="unpaid@email.com", email="unpaid@email.com", password="password123"
        )
        self.unpaid_delegate = Delegate.objects.create(
            user=self.unpaid_user,
            pronouns="she/her",
            year="Junior",
            school=self.school,
            payment_status=Delegate.PaymentStatus.UNPAID,
            ticket_type=Delegate.TicketType.WORKSHOP,
        )

        # Create paid delegate with BUNDLE ticket
        self.paid_bundle_user = User.objects.create_user(
            username="paid_bundle@email.com", email="paid_bundle@email.com", password="password123"
        )
        self.paid_bundle_delegate = Delegate.objects.create(
            user=self.paid_bundle_user,
            pronouns="she/her",
            year="Junior",
            school=self.school,
            payment_status=Delegate.PaymentStatus.PAID,
            ticket_type=Delegate.TicketType.BUNDLE,
        )

        # Create paid delegate with VARIETY_SHOW ticket
        self.paid_variety_user = User.objects.create_user(
            username="paid_variety@email.com", email="paid_variety@email.com", password="password123"
        )
        self.paid_variety_delegate = Delegate.objects.create(
            user=self.paid_variety_user,
            pronouns="she/her",
            year="Junior",
            school=self.school,
            payment_status=Delegate.PaymentStatus.PAID,
            ticket_type=Delegate.TicketType.VARIETY_SHOW,
        )

        self.url = reverse("registration:delegates_me")

    def test_unpaid_delegate_rejected_when_submitting_workshops(self):
        """Unpaid delegate submitting workshop IDs should get 402 and no registrations created"""
        self.client.login(username="unpaid@email.com", password="password123")

        data = {
            "f_name": "First",
            "l_name": "Last",
            "email": "unpaid@email.com",
            "password": "password123",
            "pronouns": "she/her",
            "year": "Junior",
            "workshop_1_id": self.workshop_1.pk,
            "workshop_2_id": self.workshop_2.pk,
            "workshop_3_id": self.workshop_3.pk,
        }

        response = self.client.put(
            self.url, data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 402)
        self.assertFalse(
            Registration.objects.filter(delegate_id=self.unpaid_delegate.pk).exists()
        )

    def test_paid_variety_show_ticket_rejected_when_submitting_workshops(self):
        """Paid delegate with VARIETY_SHOW ticket submitting workshop IDs should get 402"""
        self.client.login(username="paid_variety@email.com", password="password123")

        data = {
            "f_name": "First",
            "l_name": "Last",
            "email": "paid_variety@email.com",
            "password": "password123",
            "pronouns": "she/her",
            "year": "Junior",
            "workshop_1_id": self.workshop_1.pk,
            "workshop_2_id": self.workshop_2.pk,
            "workshop_3_id": self.workshop_3.pk,
        }

        response = self.client.put(
            self.url, data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 402)
        self.assertFalse(
            Registration.objects.filter(delegate_id=self.paid_variety_delegate.pk).exists()
        )

    def test_paid_workshop_ticket_succeeds_when_submitting_workshops(self):
        """Paid delegate with WORKSHOP ticket submitting workshop IDs should succeed (regression)"""
        # Change the paid_bundle delegate to WORKSHOP type for this test
        paid_workshop_user = User.objects.create_user(
            username="paid_workshop@email.com", email="paid_workshop@email.com", password="password123"
        )
        paid_workshop_delegate = Delegate.objects.create(
            user=paid_workshop_user,
            pronouns="she/her",
            year="Junior",
            school=self.school,
            payment_status=Delegate.PaymentStatus.PAID,
            ticket_type=Delegate.TicketType.WORKSHOP,
        )

        self.client.login(username="paid_workshop@email.com", password="password123")

        data = {
            "f_name": "First",
            "l_name": "Last",
            "email": "paid_workshop@email.com",
            "password": "password123",
            "pronouns": "she/her",
            "year": "Junior",
            "workshop_1_id": self.workshop_1.pk,
            "workshop_2_id": self.workshop_2.pk,
            "workshop_3_id": self.workshop_3.pk,
        }

        response = self.client.put(
            self.url, data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_1.pk, delegate_id=paid_workshop_delegate.pk
            ).exists()
        )
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_2.pk, delegate_id=paid_workshop_delegate.pk
            ).exists()
        )
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_3.pk, delegate_id=paid_workshop_delegate.pk
            ).exists()
        )

    def test_paid_bundle_ticket_succeeds_when_submitting_workshops(self):
        """Paid delegate with BUNDLE ticket submitting workshop IDs should succeed (regression)"""
        self.client.login(username="paid_bundle@email.com", password="password123")

        data = {
            "f_name": "First",
            "l_name": "Last",
            "email": "paid_bundle@email.com",
            "password": "password123",
            "pronouns": "she/her",
            "year": "Junior",
            "workshop_1_id": self.workshop_1.pk,
            "workshop_2_id": self.workshop_2.pk,
            "workshop_3_id": self.workshop_3.pk,
        }

        response = self.client.put(
            self.url, data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_1.pk, delegate_id=self.paid_bundle_delegate.pk
            ).exists()
        )
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_2.pk, delegate_id=self.paid_bundle_delegate.pk
            ).exists()
        )
        self.assertTrue(
            Registration.objects.filter(
                workshop_id=self.workshop_3.pk, delegate_id=self.paid_bundle_delegate.pk
            ).exists()
        )

    def test_unpaid_delegate_succeeds_when_updating_only_non_workshop_fields(self):
        """Unpaid delegate updating only pronouns/school (no workshop IDs) should succeed"""
        self.client.login(username="unpaid@email.com", password="password123")

        data = {
            "f_name": "FirstUpdated",
            "l_name": "LastUpdated",
            "email": "unpaid@email.com",
            "password": "password123",
            "pronouns": "they/them",
            "year": "Senior",
        }

        response = self.client.put(
            self.url, data, content_type="application/json"
        )

        self.assertEqual(response.status_code, 200)
        # Verify the update happened
        self.unpaid_user.refresh_from_db()
        self.unpaid_delegate.refresh_from_db()
        self.assertEqual(self.unpaid_user.first_name, "FirstUpdated")
        self.assertEqual(self.unpaid_user.last_name, "LastUpdated")
        self.assertEqual(self.unpaid_delegate.pronouns, "they/them")
        self.assertEqual(self.unpaid_delegate.year, "Senior")
        # Ensure no workshops were registered
        self.assertFalse(
            Registration.objects.filter(delegate_id=self.unpaid_delegate.pk).exists()
        )


class DelegatesGET(TestCase):
    def setUp(self):
        pass

    def test_rejects_no_user(self):
        pass

    def test_rejects_non_delegate(self):
        pass

    def test_returns_delegate(self):
        pass


class DelegateLoginPOST(TestCase):
    def setUp(self):
        pass

    def test_rejects_invalid_creds(self):
        pass

    def test_rejects_non_delegate(self):
        pass

    def test_logs_in(self):
        pass


class UsersRequestPasswordResetPOST(TestCase):
    def setUp(self):
        pass

    def test_no_obj_created_if_no_user(self):
        pass

    def test_reject_no_email(self):
        pass

    def test_creates_reset_obj(self):
        pass


class UsersResetPasswordPOST(TestCase):
    def setUp(self):
        pass

    def test_reject_missing_email(self):
        pass

    def test_reject_missing_token(self):
        pass

    def test_reject_invalid_toke(self):
        pass

    def test_resets_password(self):
        pass


class UsersLogoutPOST(TestCase):
    def setUp(self):
        pass

    def test_logout(self):
        pass


class DelegatePicks(TestCase):
    def setUp(self):
        self.client = Client()
        self.url = reverse("registration:delegates_picks")
        self.workshops = {
            session: [
                Workshop.objects.create(
                    title=f"s{session} {letter}",
                    description="",
                    session=session,
                    location=Location.objects.create(
                        building="B", room_num=letter, session=session, capacity=1
                    ),
                )
                for letter in "ab"
            ]
            for session in (1, 2, 3)
        }
        self.delegate = self.make_delegate("a@a.com")
        self.client.login(username="a@a.com", password="password123")

    def make_delegate(self, email, **kwargs):
        user = User.objects.create_user(username=email, email=email, password="password123")
        return Delegate.objects.create(user=user, **kwargs)

    def body(self, first=0, second=0, third=0):
        body = {
            "workshop_1_id": self.workshops[1][first].pk,
            "workshop_2_id": self.workshops[2][second].pk,
        }
        if third is not None:
            body["workshop_3_id"] = self.workshops[3][third].pk
        return body

    def put(self, body):
        return self.client.put(self.url, body, content_type="application/json")

    def saved(self, delegate=None):
        return set(
            WorkshopPick.objects.filter(delegate=delegate or self.delegate).values_list(
                "workshop__title", flat=True
            )
        )

    def fill(self, workshop):
        other = self.make_delegate(f"full{workshop.pk}@a.com")
        Registration.objects.create(delegate=other, workshop=workshop)

    def test_unpaid_delegate_saves_and_reads_back(self):
        self.assertEqual(self.put(self.body()).status_code, 200)
        self.assertEqual(self.saved(), {"s1 a", "s2 a", "s3 a"})
        self.assertFalse(Registration.objects.exists())

        # A fresh session, as after closing the tab or switching device
        client = Client()
        client.login(username="a@a.com", password="password123")
        picks = client.get(self.url).json()["picks"]
        self.assertEqual([p["session"] for p in picks], [1, 2, 3])
        self.assertEqual([p["title"] for p in picks], ["s1 a", "s2 a", "s3 a"])
        self.assertEqual([p["problem"] for p in picks], [None, None, None])

    def test_saving_again_replaces(self):
        self.put(self.body())
        self.assertEqual(self.put(self.body(first=1, third=None)).status_code, 200)
        self.assertEqual(self.saved(), {"s1 b", "s2 a"})

    def test_requires_login(self):
        self.client.logout()
        self.assertEqual(self.put(self.body()).status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_only_touches_own_picks(self):
        other = self.make_delegate("b@b.com")
        WorkshopPick.objects.create(delegate=other, workshop=self.workshops[1][1])
        self.put({**self.body(), "email": "b@b.com"})
        self.assertEqual(self.saved(other), {"s1 b"})
        titles = [p["title"] for p in self.client.get(self.url).json()["picks"]]
        self.assertEqual(titles, ["s1 a", "s2 a", "s3 a"])

    def test_rejected_when_closed(self):
        RegistrationFlag.objects.update_or_create(
            label="registration-closed", defaults={"value": True}
        )
        self.assertEqual(self.put(self.body()).status_code, 403)
        self.assertEqual(self.saved(), set())

    def test_failed_save_keeps_earlier_picks(self):
        self.put(self.body())
        self.fill(self.workshops[1][1])
        response = self.put(self.body(first=1))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["message"], "s1 b is full")
        self.assertEqual(self.saved(), {"s1 a", "s2 a", "s3 a"})

    def test_bad_input(self):
        good = self.body()
        cases = [
            ({"workshop_1_id": good["workshop_1_id"]}, 400),
            ({**good, "workshop_2_id": -1}, 400),
            ({**good, "workshop_1_id": "abc"}, 400),
            ({**good, "workshop_1_id": good["workshop_2_id"]}, 400),
            ({**good, "workshop_1_id": 99999}, 404),
            ([1, 2], 400),
        ]
        for body, status in cases:
            with self.subTest(body=body):
                self.assertEqual(self.put(body).status_code, status)
        self.assertEqual(self.saved(), set())

    def test_workshop_without_room_rejected(self):
        Workshop.objects.filter(pk=self.workshops[1][0].pk).update(location=None)
        self.assertEqual(self.put(self.body()).status_code, 409)

    def test_reports_pick_that_filled_up_later(self):
        self.put(self.body())
        self.fill(self.workshops[2][0])
        picks = self.client.get(self.url).json()["picks"]
        self.assertEqual([p["problem"] for p in picks], [None, "s2 a is full", None])

    def expire(self, minutes_ago, delegate=None):
        WorkshopPick.objects.filter(delegate=delegate or self.delegate).update(
            held_until=timezone.now() - timedelta(minutes=minutes_ago)
        )

    def as_other(self):
        self.other = self.make_delegate("b@b.com")
        self.client.login(username="b@b.com", password="password123")

    def test_saving_holds_the_last_seat(self):
        self.put(self.body())
        self.as_other()
        response = self.put(self.body())
        self.assertEqual(response.status_code, 409)
        self.assertIn("held by people checking out", response.json()["message"])
        self.assertEqual(self.saved(self.other), set())
        self.assertEqual(self.put(self.body(1, 1, 1)).status_code, 200)

    def test_hold_length_and_renewal(self):
        self.assertAlmostEqual(
            self.put(self.body()).json()["hold_seconds_left"], 15 * 60, delta=5
        )
        self.expire(-2)
        self.assertAlmostEqual(
            self.client.get(self.url).json()["hold_seconds_left"], 120, delta=5
        )
        self.assertAlmostEqual(
            self.put(self.body()).json()["hold_seconds_left"], 15 * 60, delta=5
        )

    def test_hold_survives_the_grace_period_only(self):
        self.put(self.body())
        self.as_other()
        self.expire(4)
        self.assertEqual(self.put(self.body()).status_code, 409)
        self.expire(6)
        self.assertEqual(self.put(self.body()).status_code, 200)

    def test_expired_hold_keeps_picks(self):
        self.put(self.body())
        self.expire(6)
        data = self.client.get(self.url).json()
        self.assertEqual(data["hold_seconds_left"], 0)
        self.assertEqual([p["problem"] for p in data["picks"]], [None, None, None])
        self.assertEqual(len(data["picks"]), 3)

    def test_changing_picks_frees_the_old_seat(self):
        self.put(self.body())
        self.put(self.body(1, 1, 1))
        self.as_other()
        self.assertEqual(self.put(self.body()).status_code, 200)

    def test_register_respects_other_peoples_holds_but_not_your_own(self):
        self.put(self.body())
        paid = {
            "payment_status": Delegate.PaymentStatus.PAID,
            "ticket_type": Delegate.TicketType.BUNDLE,
        }
        url = reverse("registration:delegates")
        self.as_other()
        Delegate.objects.update(**paid)
        response = self.client.post(url, self.body(), content_type="application/json")
        self.assertEqual(response.status_code, 409)
        self.client.login(username="a@a.com", password="password123")
        response = self.client.post(url, self.body(), content_type="application/json")
        self.assertEqual(response.status_code, 200)

    def test_public_workshop_reports_held_seats(self):
        self.put(self.body())
        url = reverse("registration:workshop_id", args=[self.workshops[1][0].pk])
        data = self.client.get(url).json()
        self.assertEqual((data["registrations"], data["seats_held"]), (0, 1))
        self.expire(6)
        self.assertEqual(self.client.get(url).json()["seats_held"], 0)

    def test_admin_edit_respects_holds(self):
        self.put(self.body())
        other = self.make_delegate("b@b.com")
        self.assertIn("1 held", registration_problems(other, [self.workshops[1][0]])[0])
        self.assertEqual(registration_problems(self.delegate, [self.workshops[1][0]]), [])

    def test_registering_clears_picks_and_blocks_new_ones(self):
        self.put(self.body())
        Delegate.objects.filter(pk=self.delegate.pk).update(
            payment_status=Delegate.PaymentStatus.PAID,
            ticket_type=Delegate.TicketType.BUNDLE,
        )
        response = self.client.post(
            reverse("registration:delegates"), self.body(), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Registration.objects.filter(delegate=self.delegate).count(), 3)
        self.assertEqual(self.saved(), set())
        self.assertEqual(self.put(self.body()).status_code, 409)

    def test_failed_registration_keeps_picks(self):
        self.put(self.body())
        Delegate.objects.filter(pk=self.delegate.pk).update(
            payment_status=Delegate.PaymentStatus.PAID,
            ticket_type=Delegate.TicketType.BUNDLE,
        )
        self.fill(self.workshops[1][0])
        response = self.client.post(
            reverse("registration:delegates"), self.body(), content_type="application/json"
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.saved(), {"s1 a", "s2 a", "s3 a"})

    def test_admin_lists_paid_delegates_picks(self):
        self.put(self.body())
        User.objects.create_superuser("root", "root@a.com", "password123")
        self.client.login(username="root", password="password123")
        url = reverse("admin:registration_workshoppick_changelist")
        self.assertContains(self.client.get(url), "s1 a")
        self.assertNotContains(
            self.client.get(url, {"delegate__payment_status__exact": "paid"}), "s1 a - session"
        )


@skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
class SeatHoldRace(TransactionTestCase):
    def test_many_people_saving_for_the_last_seats(self):
        workshops = [
            Workshop.objects.create(
                title=f"s{s}",
                description="",
                session=s,
                location=Location.objects.create(
                    building="B", room_num="1", session=s, capacity=2
                ),
            )
            for s in (1, 2, 3)
        ]
        clients = []
        for i in range(6):
            user = User.objects.create_user(username=f"{i}@a.com", email=f"{i}@a.com")
            Delegate.objects.create(user=user)
            clients.append(Client())
            clients[-1].force_login(user)
        body = {f"workshop_{w.session}_id": w.pk for w in workshops}
        barrier = threading.Barrier(len(clients))
        statuses = []

        def save(client):
            try:
                barrier.wait()
                statuses.append(
                    client.put(
                        reverse("registration:delegates_picks"),
                        body,
                        content_type="application/json",
                    ).status_code
                )
            finally:
                connection.close()

        threads = [threading.Thread(target=save, args=(c,)) for c in clients]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(statuses), [200, 200, 409, 409, 409, 409])
        self.assertEqual([w.seats_held() for w in workshops], [2, 2, 2])
