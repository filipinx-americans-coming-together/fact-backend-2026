import threading
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from fact_admin.models import RegistrationFlag
from registration.models import Delegate, Location, Registration, Workshop, WorkshopPick


class Setup:
    def setUp(self):
        cache.clear()  # verify-payment's rate limit outlives each test
        self.url = reverse("registration:verify_payment")
        self.workshops = [
            Workshop.objects.create(
                title=f"s{session}",
                description="",
                session=session,
                location=Location.objects.create(
                    building="B", room_num="1", session=session, capacity=1
                ),
            )
            for session in (1, 2, 3)
        ]
        self.delegate = self.make_delegate("a@a.com")

    def make_delegate(self, email):
        user = User.objects.create_user(username=email, email=email, password="password123")
        return Delegate.objects.create(user=user)

    def save_picks(self, delegate, count=3):
        for workshop in self.workshops[:count]:
            WorkshopPick.objects.create(delegate=delegate, workshop=workshop)

    def pay(self, email="a@a.com", order="MOCK_ORDER_bundle_none"):
        client = Client()
        client.login(username=email, password="password123")
        return client.post(self.url, {"order_id": order}, content_type="application/json")

    def titles(self, delegate=None):
        return sorted(
            Registration.objects.filter(delegate=delegate or self.delegate).values_list(
                "workshop__title", flat=True
            )
        )

    def assertPaid(self):
        self.delegate.refresh_from_db()
        self.assertEqual(self.delegate.payment_status, Delegate.PaymentStatus.PAID)


@override_settings(EVENTBRITE_MOCK_MODE=True)
class AutoRegister(Setup, TestCase):
    def test_paying_registers_saved_picks(self):
        self.save_picks(self.delegate)
        response = self.pay()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["registered"])
        self.assertIsNone(response.json()["registration_problem"])
        self.assertPaid()
        self.assertEqual(self.titles(), ["s1", "s2", "s3"])
        self.assertFalse(WorkshopPick.objects.exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["a@a.com"])
        self.assertIn("Session 1: s1\nSession 2: s2\nSession 3: s3", mail.outbox[0].body)

    def test_session_3_is_optional(self):
        self.save_picks(self.delegate, count=2)
        self.assertTrue(self.pay().json()["registered"])
        self.assertEqual(self.titles(), ["s1", "s2"])

    def test_verifying_twice_registers_and_emails_once(self):
        self.save_picks(self.delegate)
        self.pay()
        self.assertTrue(self.pay().json()["registered"])
        self.assertEqual(self.titles(), ["s1", "s2", "s3"])
        self.assertEqual(len(mail.outbox), 1)

    def test_full_workshop_keeps_payment_and_picks_and_registers_nothing(self):
        self.save_picks(self.delegate)
        other = self.make_delegate("b@b.com")
        taken = Registration.objects.create(delegate=other, workshop=self.workshops[1])
        response = self.pay()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["registered"])
        self.assertEqual(response.json()["registration_problem"], "s2 is full")
        self.assertPaid()
        self.assertEqual(self.titles(), [])
        self.assertEqual(WorkshopPick.objects.count(), 3)
        self.assertEqual(len(mail.outbox), 0)

        # A seat opens up; the same order finishes the job
        taken.delete()
        self.assertTrue(self.pay().json()["registered"])
        self.assertEqual(self.titles(), ["s1", "s2", "s3"])

    def test_no_picks_or_incomplete_picks(self):
        self.save_picks(self.delegate, count=1)
        response = self.pay()
        self.assertEqual(
            (response.json()["registered"], response.json()["registration_problem"]), (False, None)
        )
        self.assertPaid()
        self.assertEqual(self.titles(), [])

    def test_variety_show_ticket_does_not_register(self):
        self.save_picks(self.delegate)
        response = self.pay(order="MOCK_ORDER_variety_show_none")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["registered"])
        self.assertEqual(self.titles(), [])

    def test_rejected_order_does_not_register(self):
        self.save_picks(self.delegate)
        response = self.pay(order="MOCK_ORDER_PENDING_bundle_none")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.titles(), [])

    def test_unexpected_error_never_loses_the_payment(self):
        self.save_picks(self.delegate)
        with patch(
            "registration.delegate.views._lock_and_register_workshops", side_effect=RuntimeError
        ):
            response = self.pay()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["registered"])
        self.assertTrue(response.json()["registration_problem"])
        self.assertPaid()
        self.assertEqual(WorkshopPick.objects.count(), 3)

    def test_failed_email_still_registers(self):
        self.save_picks(self.delegate)
        with patch("registration.delegate.views.send_mail", side_effect=OSError):
            self.assertTrue(self.pay().json()["registered"])
        self.assertEqual(self.titles(), ["s1", "s2", "s3"])

    def test_paying_as_registration_closes_still_registers(self):
        self.save_picks(self.delegate)
        RegistrationFlag.objects.update_or_create(
            label="registration-closed", defaults={"value": True}
        )
        self.assertTrue(self.pay().json()["registered"])


@skipUnless(connection.vendor == "postgresql", "SQLite has no row locks")
@override_settings(EVENTBRITE_MOCK_MODE=True)
class AutoRegisterRaces(Setup, TransactionTestCase):
    def pay_together(self, *calls):
        results = []
        barrier = threading.Barrier(len(calls))

        def run(args):
            try:
                barrier.wait()
                results.append(self.pay(*args).json())
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(c,)) for c in calls]
        [t.start() for t in threads]
        [t.join() for t in threads]
        return results

    def test_same_payment_verified_twice_at_once(self):
        self.save_picks(self.delegate)
        results = self.pay_together(("a@a.com",), ("a@a.com",))
        self.assertEqual([r["registered"] for r in results], [True, True])
        self.assertEqual(self.titles(), ["s1", "s2", "s3"])
        self.assertEqual(len(mail.outbox), 1)

    def test_two_people_paying_for_the_last_seat(self):
        other = self.make_delegate("b@b.com")
        self.save_picks(self.delegate)
        self.save_picks(other)
        results = self.pay_together(
            ("a@a.com", "MOCK_ORDER_bundle_none"), ("b@b.com", "MOCK_ORDER_workshop_none")
        )
        self.assertEqual(sorted(r["registered"] for r in results), [False, True])
        self.assertEqual(sorted([len(self.titles()), len(self.titles(other))]), [0, 3])
