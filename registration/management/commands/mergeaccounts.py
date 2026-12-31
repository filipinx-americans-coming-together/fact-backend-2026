from collections import defaultdict

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.db import transaction

from registration.accounts import account_rank, normalize_email
from registration.models import Delegate, Registration, UIUCPromoCode, WorkshopPick


def has_history(user):
    """Why this account can't simply be deleted, or None if it's empty."""
    if user.is_staff or user.is_superuser or user.groups.exists():
        return "has admin access"
    if hasattr(user, "facilitator"):
        return "is a facilitator"
    delegate = user.delegate
    if Registration.objects.filter(delegate=delegate).exists():
        return "has workshops"
    if (
        delegate.payment_status != Delegate.PaymentStatus.UNPAID
        or delegate.eventbrite_order_id
    ):
        return "has a payment"
    if (
        delegate.uiuc_targeted_id
        or UIUCPromoCode.objects.filter(delegate=delegate).exists()
    ):
        return "is linked to a UIUC login"
    return None


class Command(BaseCommand):
    help = (
        "Merge delegate accounts whose emails differ only in letter case, and "
        "store all delegate emails in lowercase. Only reports unless given "
        "--apply. Deletes an account only if it's empty; anything else is "
        "listed for a person to decide."
    )

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the changes.")
        parser.add_argument(
            "--show-emails",
            action="store_true",
            help="Print emails, not just account IDs. Don't share that output.",
        )

    def handle(self, *args, apply=False, show_emails=False, **options):
        with transaction.atomic():
            merged, skipped, lowered = self.merge(show_emails)
            if not apply:
                transaction.set_rollback(True)

        self.stdout.write("")
        self.stdout.write(f"Merged: {merged} emails")
        self.stdout.write(f"Needs a person: {skipped} emails")
        self.stdout.write(f"Changed to lowercase: {lowered} accounts")
        if not apply:
            self.stdout.write("Report only: nothing was saved. Add --apply to save.")

    def merge(self, show_emails):
        by_email = defaultdict(list)
        users = User.objects.select_for_update(of=("self",)).filter(delegate__isnull=False)
        for user in users.exclude(email=""):
            by_email[normalize_email(user.email)].append(user)

        merged = skipped = lowered = 0
        for email, accounts in sorted(by_email.items(), key=lambda item: item[1][0].pk):
            keep, *others = sorted(accounts, key=account_rank)
            label = f"account {keep.pk}" + (f" ({email})" if show_emails else "")

            if others:
                blocked = [(u, has_history(u)) for u in others if has_history(u)]
                if blocked:
                    skipped += 1
                    reasons = ", ".join(f"account {u.pk} {why}" for u, why in blocked)
                    self.stdout.write(f"NEEDS A PERSON: would keep {label}, but {reasons}")
                    continue
                for other in others:
                    self.absorb(keep, other)
                merged += 1
                ids = ", ".join(str(u.pk) for u in others)
                self.stdout.write(f"Keep {label}, remove empty {ids}")
                for other in others:
                    other.delete()

            # Someone whose username isn't their email keeps it.
            username = email if keep.username.lower() == email else keep.username
            if (keep.email, keep.username) != (email, username):
                if User.objects.filter(username=username).exclude(pk=keep.pk).exists():
                    skipped += 1
                    self.stdout.write(f"NEEDS A PERSON: {label}'s username is taken in lowercase")
                    continue
                keep.email, keep.username = email, username
                keep.save(update_fields=["email", "username"])
                lowered += 1
        return merged, skipped, lowered

    def absorb(self, keep, other):
        """Saved picks are the only thing an empty account can still hold."""
        if (
            not Registration.objects.filter(delegate=keep.delegate).exists()
            and not WorkshopPick.objects.filter(delegate=keep.delegate).exists()
        ):
            WorkshopPick.objects.filter(delegate=other.delegate).update(delegate=keep.delegate)
