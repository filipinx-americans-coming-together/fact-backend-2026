import json
import re
from io import StringIO

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse

from one_time_verification.models import PendingVerification
from fact_admin.models import AdminPasswordReset
from registration.models import (
    Delegate,
    Facilitator,
    Location,
    Registration,
    Workshop,
    WorkshopPick,
)

PASSWORD = "Xk9$mVq2pL7zW"


def make(email, password=PASSWORD, username=None, **delegate):
    user = User.objects.create_user(username=username or email, email=email, password=password)
    Delegate.objects.create(user=user, **delegate)
    return user


class Base(TestCase):
    def setUp(self):
        self.client = Client()

    def send(self, name, data, method="post"):
        return getattr(self.client, method)(
            reverse(name), json.dumps(data), content_type="application/json"
        )

    def log_in(self, email, password=PASSWORD):
        return self.send("registration:delegates_login", {"email": email, "password": password})

    def session_user(self):
        return int(self.client.session["_auth_user_id"])


class DelegateAccounts(Base):
    def sign_up(self, email):
        return self.send(
            "registration:delegates_create",
            {"f_name": "A", "l_name": "B", "email": email, "password": PASSWORD,
             "pronouns": "", "year": "", "other_school_name": "X"},
        )

    def test_signup_stores_lowercase_and_blocks_twins(self):
        self.assertEqual(self.sign_up(" Name@X.com ").status_code, 200)
        user = User.objects.get()
        self.assertEqual((user.email, user.username), ("name@x.com", "name@x.com"))
        self.assertEqual(self.sign_up("NAME@x.com").status_code, 409)
        self.assertEqual(User.objects.count(), 1)

    def test_signup_blocked_by_older_mixed_case_account(self):
        make("Name@x.com")
        self.assertEqual(self.sign_up("name@x.com").status_code, 409)

    def test_bad_emails(self):
        for email in (None, "", 5, "nope"):
            with self.subTest(email=email):
                self.assertEqual(self.sign_up(email).status_code, 400)

    def test_login_any_case(self):
        for stored in ("name@x.com", "Other@X.com"):
            user = make(stored)
            for typed in (stored, stored.lower(), stored.upper(), f" {stored} "):
                with self.subTest(stored=stored, typed=typed):
                    self.assertEqual(self.log_in(typed).status_code, 200)
                    self.assertEqual(self.session_user(), user.pk)

    def test_login_still_checks_the_password(self):
        make("name@x.com")
        self.assertEqual(self.log_in("Name@x.com", "wrong").status_code, 400)
        self.assertEqual(self.log_in("nobody@x.com").status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_refuses_inactive_and_non_delegate_accounts(self):
        user = make("name@x.com")
        User.objects.filter(pk=user.pk).update(is_active=False)
        User.objects.create_user("staff@x.com", "staff@x.com", PASSWORD)
        self.assertEqual(self.log_in("name@x.com").status_code, 400)
        self.assertEqual(self.log_in("staff@x.com").status_code, 400)

    def test_twins_with_different_passwords_both_log_in(self):
        first = make("Name@x.com", "first-Pass-1!")
        second = make("name@x.com", "second-Pass-2!")
        self.log_in("name@x.com", "first-Pass-1!")
        self.assertEqual(self.session_user(), first.pk)
        self.log_in("Name@x.com", "second-Pass-2!")
        self.assertEqual(self.session_user(), second.pk)

    def test_twins_with_one_password_log_in_to_the_paid_account(self):
        paid = make("Name@x.com", payment_status="paid", ticket_type="bundle")
        make("name@x.com")
        self.log_in("name@x.com")
        self.assertEqual(self.session_user(), paid.pk)

    def test_changing_email_changes_the_login(self):
        user = make("old@x.com")
        make("Taken@x.com")
        self.log_in("old@x.com")
        self.assertEqual(
            self.send("registration:delegates_me", {"email": "taken@x.com"}, "put").status_code, 400
        )
        response = self.send("registration:delegates_me", {"email": "New@x.com"}, "put")
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertEqual((user.email, user.username), ("new@x.com", "new@x.com"))
        self.client.logout()
        self.assertEqual(self.log_in("NEW@x.com").status_code, 200)
        # The old address is free for someone else
        self.client.logout()
        self.assertEqual(self.sign_up("old@x.com").status_code, 200)

    def test_account_whose_email_changed_before_this_fix(self):
        user = make("new@x.com", username="old@x.com")
        for typed in ("New@x.com", "Old@x.com"):
            self.log_in(typed)
            self.assertEqual(self.session_user(), user.pk)
        self.assertEqual(self.sign_up("old@x.com").status_code, 409)

    def test_password_reset_any_case_even_with_twins(self):
        make("name@x.com")
        paid = make("Name@x.com", payment_status="paid", ticket_type="bundle")
        self.send("registration:request_password_reset", {"email": "NAME@X.COM"})
        self.assertEqual(mail.outbox[0].to, ["Name@x.com"])
        token = re.search(r"/([^/\s]+)\n", mail.outbox[0].body).group(1)
        response = self.send(
            "registration:reset_password", {"token": token, "password": "brand-New-9!"}
        )
        self.assertEqual(response.status_code, 200)
        paid.refresh_from_db()
        self.assertTrue(paid.check_password("brand-New-9!"))

    def test_password_reset_unknown_email_looks_the_same(self):
        make("name@x.com")
        known = self.send("registration:request_password_reset", {"email": "name@x.com"})
        unknown = self.send("registration:request_password_reset", {"email": "no@x.com"})
        self.assertEqual(known.json(), unknown.json())
        self.assertEqual(len(mail.outbox), 1)


class OtherLogins(Base):
    def test_admin_login_any_case_beside_a_delegate_twin(self):
        admin = User.objects.create_user("Boss@x.com", "Boss@x.com", PASSWORD)
        admin.groups.add(Group.objects.get_or_create(name="FACTAdmin")[0])
        make("boss@x.com", "other-Pass-1!")
        for typed in ("Boss@x.com", "BOSS@x.com"):
            response = self.send(
                "fact_admin:login_admin", {"username": typed, "password": PASSWORD}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.session_user(), admin.pk)

    def test_admin_reset_targets_the_admin_not_the_delegate_twin(self):
        admin = User.objects.create_user("boss1234", "Boss@x.com", PASSWORD)
        admin.groups.add(Group.objects.get_or_create(name="FACTAdmin")[0])
        twin = make("boss@x.com", "other-Pass-1!", payment_status="paid")
        self.client.force_login(admin)
        response = self.send("fact_admin:reset_admin_password", {"email": "boss@X.com"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mail.outbox[0].to, ["Boss@x.com"])
        token = AdminPasswordReset.objects.get().token
        self.send(
            "fact_admin:reset_admin_password_confirm", {"token": token, "password": "brand-New-9!"}
        )
        admin.refresh_from_db()
        twin.refresh_from_db()
        self.assertTrue(admin.check_password("brand-New-9!"))
        self.assertTrue(twin.check_password("other-Pass-1!"))

    def test_facilitator_login_any_case(self):
        user = User.objects.create_user("dept1234", password=PASSWORD)
        Facilitator.objects.create(user=user, department_name="D", image_url="http://x.com/i", bio="")
        response = self.send(
            "registration:facilitators_login", {"username": "Dept1234", "password": PASSWORD}
        )
        self.assertEqual(response.status_code, 200)

    def test_verification_code_any_case(self):
        self.send(
            "verifications:request", {"email": "Name@x.com", "email_subject": "s"}
        )
        code = PendingVerification.objects.get().code
        response = self.send(
            "verifications:verify", {"email": "name@X.com", "code": code}
        )
        self.assertEqual(response.status_code, 200)


class MergeAccounts(Base):
    def run_command(self, *args):
        out = StringIO()
        call_command("mergeaccounts", *args, stdout=out)
        return out.getvalue()

    def workshop(self):
        return Workshop.objects.create(
            title="W", description="", session=1,
            location=Location.objects.create(room_num="1", building="B", capacity=9, session=1),
        )

    def test_report_saves_nothing_and_hides_emails(self):
        make("Name@x.com", payment_status="paid")
        make("name@x.com")
        out = self.run_command()
        self.assertIn("Merged: 1", out)
        self.assertIn("nothing was saved", out)
        self.assertNotIn("@", out)
        self.assertEqual(User.objects.count(), 2)
        self.assertIn("name@x.com", self.run_command("--show-emails"))

    def test_keeps_the_account_that_matters(self):
        paid = make("Name@x.com", payment_status="paid", ticket_type="bundle")
        Registration.objects.create(delegate=paid.delegate, workshop=self.workshop())
        make("name@x.com")
        self.run_command("--apply")
        kept = User.objects.get()
        self.assertEqual((kept.pk, kept.email, kept.username), (paid.pk, "name@x.com", "name@x.com"))
        self.assertEqual(Registration.objects.count(), 1)
        self.assertEqual(self.log_in("Name@x.com").status_code, 200)

    def test_moves_saved_picks(self):
        paid = make("Name@x.com", payment_status="paid")
        empty = make("name@x.com")
        WorkshopPick.objects.create(delegate=empty.delegate, workshop=self.workshop())
        self.run_command("--apply")
        self.assertEqual(WorkshopPick.objects.get().delegate, paid.delegate)

    def test_never_deletes_history(self):
        cases = {
            "a": {"payment_status": "paid", "eventbrite_order_id": "1"},
            "b": {"payment_status": "refunded"},
            "c": {"uiuc_targeted_id": "t"},
        }
        for name, extra in cases.items():
            keeper = make(f"{name}@x.com", payment_status="paid")
            Registration.objects.create(delegate=keeper.delegate, workshop=self.workshop())
            make(f"{name.upper()}@x.com", **extra)
        admin = make("D@x.com")
        admin.groups.add(Group.objects.get_or_create(name="FACTAdmin")[0])
        make("d@x.com", payment_status="paid")
        out = self.run_command("--apply")
        self.assertIn("Needs a person: 4", out)
        self.assertEqual(User.objects.count(), 8)
        self.assertTrue(User.objects.filter(email="A@x.com").exists())

    def test_lowercases_singles_and_is_repeatable(self):
        make("Solo@x.com")
        make("Mail@x.com", username="shib_ABC")
        self.assertIn("lowercase: 2", self.run_command("--apply"))
        self.assertEqual(
            set(User.objects.values_list("email", "username")),
            {("solo@x.com", "solo@x.com"), ("mail@x.com", "shib_ABC")},
        )
        self.assertIn("lowercase: 0", self.run_command("--apply"))
