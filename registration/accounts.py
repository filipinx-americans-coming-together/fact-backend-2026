"""
Finding and naming accounts by email, ignoring letter case. Name@x.com and
name@x.com are the same person, and phones capitalize the first letter, so
never compare User.email or User.username to typed input directly.
"""

from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.db.models import Q

from registration.models import Delegate


def normalize_email(email):
    """What we store. None and other non-text come back as "" (invalid)."""
    return email.strip().lower() if isinstance(email, str) else ""


def email_in_use(email, exclude=None):
    """
    Whether another account already uses this email, including as the
    username it logs in with.
    """
    email = normalize_email(email)
    users = User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email))
    if exclude is not None:
        users = users.exclude(pk=exclude.pk)
    return users.exists()


def account_rank(user):
    """Sort key: the account most worth keeping sorts first."""
    delegate = getattr(user, "delegate", None)
    return (
        delegate is None,
        delegate is None or not delegate.registration_set.exists(),
        delegate is None or delegate.payment_status != Delegate.PaymentStatus.PAID,
        -(user.last_login.timestamp() if user.last_login else 0),
        -user.pk,
    )


def find_user_by_email(email, users=None):
    """
    The account for this email, or None. Old data can hold several that
    differ only in case; this picks the one with registrations, then the
    paid one. Send mail to the returned user's own email, never to the typed
    one: the database's idea of "same letters" is looser than a mail server's.
    """
    email = normalize_email(email)
    if not email:
        return None
    users = User.objects.all() if users is None else users
    return min(users.filter(email__iexact=email), key=account_rank, default=None)


def authenticate_delegate(request, email, password):
    """
    Log in with the account's current email, or the one it was created with.
    Tries each account that matches, so twins with different passwords both
    still work until they're merged.
    """
    typed = normalize_email(email)
    matches = User.objects.filter(
        Q(email__iexact=typed) | Q(username__iexact=typed), delegate__isnull=False
    )
    ordered = sorted(
        matches, key=lambda u: (u.email.lower() != typed, *account_rank(u))
    )
    for user in ordered:
        if authenticate(request, username=user.username, password=password):
            return user
    if not ordered:
        # Same work as a wrong password, so timing doesn't reveal accounts.
        authenticate(request, username=typed, password=password)
    return None


def authenticate_username(request, username, password):
    """Facilitator and admin login: usernames, ignoring case."""
    username = username.strip()
    names = list(
        User.objects.filter(username__iexact=username).values_list("username", flat=True)
    )
    names.sort(key=lambda name: name != username)
    for name in names or [username]:
        user = authenticate(request, username=name, password=password)
        if user:
            return user
    return None


def change_email(user, email):
    """
    Sets the email without saving. An account that logs in with its email
    gets the new one as its username too, or the new email wouldn't work.
    """
    email = normalize_email(email)
    if user.email and user.username.lower() == user.email.lower():
        user.username = email
    user.email = email
