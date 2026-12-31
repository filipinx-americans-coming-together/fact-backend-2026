import json
import logging

import environ

from django.http import HttpResponse, JsonResponse
from django.core import serializers as django_serializers
from django.contrib.auth.models import User
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.contrib.auth import authenticate, login, logout
from django.core.mail import send_mail
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.utils import timezone
from django.contrib.auth.password_validation import validate_password
from django.db import transaction

from fact_admin.models import RegistrationFlag
from registration import serializers
from registration.accounts import (
    authenticate_delegate,
    change_email,
    email_in_use,
    find_user_by_email,
    normalize_email,
)
from registration.models import (
    Delegate,
    FacilitatorRegistration,
    Location,
    NewSchool,
    PasswordReset,
    Registration,
    School,
    Workshop,
    WorkshopPick,
)


env = environ.Env()
environ.Env.read_env()

logger = logging.getLogger(__name__)


def _seat_problem(workshop, delegate=None):
    """
    Why `workshop` can't take one more person, or None if it can. Pass
    `delegate` to leave out a seat they already have or are holding. Only a
    guarantee while the caller has the workshop row locked.
    """
    # A workshop has no room until one is assigned in admin, and capacity
    # lives on the room.
    if workshop.location is None:
        return f"{workshop.title} isn't open for registration yet"

    registrations = Registration.objects.filter(workshop=workshop)
    if delegate is not None:
        registrations = registrations.exclude(delegate=delegate)
    taken = (
        registrations.count()
        + FacilitatorRegistration.objects.filter(workshop=workshop).count()
    )
    if taken >= workshop.location.capacity:
        return f"{workshop.title} is full"
    if taken + workshop.seats_held(delegate) >= workshop.location.capacity:
        return f"The last seats in {workshop.title} are held by people checking out right now"

    return None


def _lock_and_register_workshops(delegate, requested_ids, replace_existing):
    """
    Capacity-checks and writes `delegate`'s registrations for `requested_ids`
    under row locks (sorted by pk, consistent lock order across concurrent
    callers to avoid deadlocks) so two requests racing for the last seat
    can't both pass the check before either writes — see IT Bugs FACT 2024
    #6 ("why are we over capacity"). Shared by delegate_me, delegates, and
    fact_admin's day-of registration endpoint so there's exactly one place
    this logic can go wrong.

    The delegate's own registrations and seat holds are left out of the
    capacity count (re-picking a session you already hold isn't "taking
    someone else's seat").

    replace_existing=True replaces their current registrations with
    `requested_ids` atomically — used whenever the delegate might already have picks,
    including a repeated press of Register.
    replace_existing=False just creates registrations for `requested_ids`
    with no cleanup — only for a delegate who can't have any
    registrations yet (a day-of account created in the same request).

    Returns None on success, or a JsonResponse describing the first
    failure (unknown workshop, duplicate session, or a full workshop).
    Caller must not write to Registration for this delegate outside this
    function while relying on its capacity guarantee.
    """
    with transaction.atomic():
        # Lock the delegate first, so two submissions from the same person
        # (a double click, two tabs) run one after the other.
        Delegate.objects.select_for_update().get(pk=delegate.pk)

        workshops_by_id = {
            w.pk: w
            for w in Workshop.objects.select_for_update()
            .filter(pk__in=requested_ids)
            .order_by("pk")
        }

        if len(workshops_by_id) != len(set(requested_ids)):
            return JsonResponse(
                {"message": "Requested workshop not found"}, status=404
            )

        sessions = []
        for workshop_id in requested_ids:
            workshop = workshops_by_id[workshop_id]

            if workshop.session in sessions:
                return JsonResponse(
                    {
                        "message": "Can not register for multiple workshops in a single session"
                    },
                    status=400,
                )
            sessions.append(workshop.session)

            problem = _seat_problem(workshop, delegate)
            if problem:
                return JsonResponse({"message": problem}, status=409)

        if replace_existing:
            Registration.objects.filter(delegate=delegate).delete()

        for workshop_id in requested_ids:
            Registration.objects.create(
                delegate=delegate, workshop=workshops_by_id[workshop_id]
            )

        # They're registered now, so the saved picks have done their job.
        WorkshopPick.objects.filter(delegate=delegate).delete()

    return None


def _send_confirmation_email(user):
    """
    Emails a delegate the workshops they're registered for. Never raises:
    they're already registered, so a failed email must not look like a
    failed registration.
    """
    registrations = (
        Registration.objects.filter(delegate=user.delegate)
        .select_related("workshop")
        .order_by("workshop__session")
    )
    registration_details = "".join(
        f"Session {r.workshop.session}: {r.workshop.title}\n" for r in registrations
    )
    subject = f"FACT 2026 Registration Confirmation - {user.first_name} {user.last_name}"
    body = f"Thank you for registering for FACT 2026!\n\nYou have registered for the following workshops\n\n{registration_details}\nTo update your personal information, change workshops, and view up to date conference information, visit fact.psauiuc.org/my-fact/dashboard.\nWant to connect with other delegates? Follow @factcommitments on Instagram to see who's committed to FACT!\nFill out https://forms.gle/kdNzP5bDyxdtPxSG8 to be posted!"

    try:
        send_mail(subject, body, env("EMAIL_HOST_USER"), [user.email])
    except Exception:
        logger.exception("Confirmation email to delegate %s failed", user.delegate.pk)


def register_saved_picks(delegate):
    """
    Registers a paid delegate for the workshops they saved before paying:
    every session or none. Call it after the payment has been committed. It
    never raises, because a full workshop or a bug here must not undo or hide
    a real payment; the picks stay saved so the delegate can finish by hand.

    Safe to call again for the same delegate. Doesn't check the
    registration-closed flag: picks can only be saved while registration is
    open, so someone who paid as it closed still gets their workshops.

    Returns (registered, problem). `problem` is a message for the delegate,
    or None when they're registered or simply have nothing to register.
    """
    try:
        with transaction.atomic():
            # Held across the reads and the write, so two verifications of
            # one payment can't both register and email the delegate.
            delegate = Delegate.objects.select_for_update().get(pk=delegate.pk)

            if Registration.objects.filter(delegate=delegate).exists():
                return True, None

            if delegate.payment_status != Delegate.PaymentStatus.PAID or (
                delegate.ticket_type
                not in (Delegate.TicketType.WORKSHOP, Delegate.TicketType.BUNDLE)
            ):
                return False, None

            picks = list(
                WorkshopPick.objects.filter(delegate=delegate).values_list(
                    "workshop_id", "workshop__session"
                )
            )
            # A deleted workshop takes its pick with it.
            if not {1, 2} <= {session for _, session in picks}:
                return False, None

            error = _lock_and_register_workshops(
                delegate, [workshop_id for workshop_id, _ in picks], replace_existing=True
            )
            if error:
                return False, json.loads(error.content)["message"]
    except Exception:
        logger.exception("Registering saved picks for delegate %s failed", delegate.pk)
        return False, "We couldn't save your workshops"

    _send_confirmation_email(delegate.user)
    return True, None


def delegate_me(request):
    """
    GET: Get current delegate profile
    PUT: Update delegate profile and workshop registrations
    DELETE: Delete delegate account
    Required fields for PUT:
        - f_name, l_name, email, password (for auth)
        - pronouns, year, school_id/other_school_name
        - workshop_1_id, workshop_2_id, workshop_3_id (all required)
    Returns 403 if not authenticated, 400 for invalid data, 409 for conflicts
    """
    user = request.user

    if request.method == "GET":
        if not user.is_authenticated or not hasattr(user, "delegate"):
            return JsonResponse({"message": "No delegate logged in"}, status=403)

        return HttpResponse(
            serializers.serialize_user(user), content_type="application/json"
        )
    elif request.method == "PUT":
        if not user.is_authenticated or not hasattr(user, "delegate"):
            return JsonResponse({"message": "No delegate logged in"}, status=403)

        data = json.loads(request.body)

        f_name = data.get("f_name")
        l_name = data.get("l_name")
        email = data.get("email")
        password = data.get("password")
        new_password = data.get("new_password")
        pronouns = data.get("pronouns")
        year = data.get("year")
        school_id = data.get("school_id")
        other_school_name = data.get("other_school_name")

        workshop_1_id = data.get("workshop_1_id")
        workshop_2_id = data.get("workshop_2_id")
        workshop_3_id = data.get("workshop_3_id")

        workshop_ids = [workshop_1_id, workshop_2_id, workshop_3_id]

        # payment gate: only block if workshop IDs are actually being submitted
        if any(workshop_ids) and (
            user.delegate.payment_status != Delegate.PaymentStatus.PAID
            or user.delegate.ticket_type not in (
                Delegate.TicketType.WORKSHOP,
                Delegate.TicketType.BUNDLE,
            )
        ):
            return JsonResponse(
                {"message": "Payment required before workshop registration"}, status=402
            )

        # update data

        if f_name and len(f_name) > 0:
            user.first_name = f_name

        if l_name and len(l_name) > 0:
            user.last_name = l_name

        if email and len(email) > 0:
            email = normalize_email(email)
            try:
                validate_email(email)
            except ValidationError:
                return JsonResponse({"message": "Invalid email"}, status=400)

            if email_in_use(email, exclude=user):
                return JsonResponse({"message": "Email already in use"}, status=400)

            change_email(user, email)

        if new_password:
            if not authenticate(username=user.username, password=password):
                return JsonResponse(
                    {"message": "Old password does not match"}, status=409
                )

            try:
                validate_password(new_password)
                user.set_password(new_password)
            except ValidationError:
                return JsonResponse(
                    {"message": "Password is not strong enough"}, status=400
                )

        if pronouns and len(pronouns) > 0:
            user.delegate.pronouns = pronouns

        if year and len(year) > 0:
            user.delegate.year = year

        if school_id:
            # check if school id exists, if not check for other school
            # if there is an "other" school, create a new school object

            if school_id.isdigit() and School.objects.filter(pk=school_id).exists():
                user.delegate.school_id = school_id
            elif other_school_name and len(other_school_name) > 0:
                user.delegate.other_school = other_school_name

                NewSchool.objects.create(name=other_school_name)

        # workshops: only commit a change if all three sessions were
        # submitted (matches this endpoint's documented "all required").
        requested_ids = [int(w) for w in workshop_ids if w]
        if len(requested_ids) == 3:
            error = _lock_and_register_workshops(
                user.delegate, requested_ids, replace_existing=True
            )
            if error:
                return error

        user.save()
        user.delegate.save()

        return HttpResponse(
            serializers.serialize_user(user), content_type="application/json"
        )
    elif request.method == "DELETE":
        if not user.is_authenticated:
            return JsonResponse({"message": "No user logged in"}, status=403)

        data = serializers.serialize_user(user)

        user.delete()
        user.save()

        return HttpResponse(data, content_type="application/json")
    else:
        return JsonResponse({"message": "Method not allowed"}, status=405)


def delegates(request):
    """
    POST: Register the logged-in delegate for workshops
    Required fields:
        - workshop_1_id, workshop_2_id, workshop_3_id: Workshop selections
    Registers whoever is logged in; an email in the body is ignored, since
    anyone could send someone else's. Submitting again replaces the
    delegate's picks; leaving out session 3 keeps a session 3 pick they hold.
    Returns 400 for invalid data, 402 if unpaid, 403 if not logged in as a
    delegate or registration is closed, 409 for full workshop
    """
    if request.method == "POST":
        user = request.user

        if not user.is_authenticated or not hasattr(user, "delegate"):
            return JsonResponse({"message": "No delegate logged in"}, status=403)

        if RegistrationFlag.objects.filter(
            label="registration-closed", value=True
        ).exists():
            return JsonResponse({"message": "Registration is closed"}, status=403)

        data = json.loads(request.body)

        workshop_1_id = data.get("workshop_1_id")
        workshop_2_id = data.get("workshop_2_id")
        workshop_3_id = data.get("workshop_3_id")

        workshop_ids = [int(workshop_1_id), int(workshop_2_id)]
        # temporary allow delegates to not register for session 3
        if (workshop_3_id is not None and int(workshop_3_id) > -1):
            workshop_ids.append(int(workshop_3_id))
        

        # validate data
        # if None in workshop_ids:
        #     return JsonResponse(
        #         {"message": "Must register for all three sessions"}, status=400
        #     )

        delegate = user.delegate

        if delegate.payment_status != Delegate.PaymentStatus.PAID or delegate.ticket_type not in (
            Delegate.TicketType.WORKSHOP,
            Delegate.TicketType.BUNDLE,
        ):
            return JsonResponse(
                {"message": "Payment required before workshop registration"}, status=402
            )

        # Submitting without a session 3 pick must not drop one already held.
        if len(workshop_ids) == 2:
            workshop_ids += Registration.objects.filter(
                delegate=delegate, workshop__session=3
            ).values_list("workshop_id", flat=True)[:1]

        try:
            error = _lock_and_register_workshops(
                delegate, workshop_ids, replace_existing=True
            )
            if error:
                return error
        except Exception:
            return JsonResponse({"message": "Server error during registration"}, status=500)

        _send_confirmation_email(user)

        return HttpResponse(
            serializers.serialize_user(user), content_type="application/json"
        )
    else:
        return JsonResponse({"message": "Method not allowed"}, status=405)


def _serialize_picks(delegate):
    picks = list(
        WorkshopPick.objects.filter(delegate=delegate)
        .select_related("workshop__location")
        .order_by("workshop__session")
    )
    # Seconds rather than a time, so a wrong clock on the delegate's device
    # can't stretch or cut the countdown. 0 = saved but not held.
    ends = [pick.held_until for pick in picks]
    seconds = (
        (min(ends) - timezone.now()).total_seconds() if ends and all(ends) else 0
    )
    return {
        "hold_seconds_left": max(0, int(seconds)),
        "picks": [
            {
                "session": pick.workshop.session,
                "workshop_id": pick.workshop_id,
                "title": pick.workshop.title,
                # Set when the workshop filled up (or lost its room) after
                # the pick was saved, so the page can ask for a new pick
                # before taking payment.
                "problem": _seat_problem(pick.workshop, delegate),
            }
            for pick in picks
        ]
    }


def delegate_picks(request):
    """
    GET: The logged-in delegate's saved workshop picks
    PUT: Save picks before payment and hold those seats for
        SEAT_HOLD_MINUTES, replacing any saved earlier. Sending the same
        picks again restarts the hold.
    Required fields for PUT:
        - workshop_1_id, workshop_2_id
        - workshop_3_id (optional)
    Needs no payment: saving happens before checkout. All seats are held or
    none are, and a failed save leaves the earlier picks and hold alone.
    Returns 400 for invalid data, 403 if not logged in as a delegate or
    registration is closed, 404 for an unknown workshop, 409 if a workshop is
    full or the delegate is already registered
    """
    user = request.user

    if request.method not in ("GET", "PUT"):
        return JsonResponse({"message": "Method not allowed"}, status=405)

    if not user.is_authenticated or not hasattr(user, "delegate"):
        return JsonResponse({"message": "No delegate logged in"}, status=403)

    delegate = user.delegate

    if request.method == "GET":
        return JsonResponse(_serialize_picks(delegate))

    if RegistrationFlag.objects.filter(
        label="registration-closed", value=True
    ).exists():
        return JsonResponse({"message": "Registration is closed"}, status=403)

    try:
        data = json.loads(request.body)
        requested = {
            session: int(data[f"workshop_{session}_id"])
            for session in (1, 2, 3)
            if data.get(f"workshop_{session}_id") not in (None, "", -1, "-1")
        }
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"message": "Invalid workshop picks"}, status=400)

    if 1 not in requested or 2 not in requested:
        return JsonResponse(
            {"message": "Pick a workshop for Session 1 and Session 2"}, status=400
        )

    with transaction.atomic():
        # One save at a time per person, and never alongside their own
        # registration, which clears picks under the same lock.
        Delegate.objects.select_for_update().get(pk=delegate.pk)

        if Registration.objects.filter(delegate=delegate).exists():
            return JsonResponse(
                {"message": "You're already registered for workshops"}, status=409
            )

        workshops = {
            w.pk: w
            for w in Workshop.objects.select_for_update()
            .filter(pk__in=requested.values())
            .order_by("pk")
        }
        for session, workshop_id in requested.items():
            workshop = workshops.get(workshop_id)
            if workshop is None:
                return JsonResponse(
                    {"message": "Requested workshop not found"}, status=404
                )
            if workshop.session != session:
                return JsonResponse(
                    {"message": f"{workshop.title} is not a Session {session} workshop"},
                    status=400,
                )
            problem = _seat_problem(workshop, delegate)
            if problem:
                return JsonResponse({"message": problem}, status=409)

        held_until = WorkshopPick.new_hold()
        WorkshopPick.objects.filter(delegate=delegate).delete()
        WorkshopPick.objects.bulk_create(
            WorkshopPick(
                delegate=delegate, workshop=workshops[workshop_id], held_until=held_until
            )
            for workshop_id in requested.values()
        )

    return JsonResponse(_serialize_picks(delegate))


def _create_delegate_account(f_name, l_name, email, password, pronouns, year, school_id, other_school_name):
    """
    Validates delegate account fields and creates the User + Delegate.

    Returns (user, None) on success, or (None, JsonResponse) on the first
    validation failure — no DB writes happen before all validation passes.
    Shared by create_delegate (account-first signup) and
    registration.payment.views.claim_order (purchase-first signup), so the
    two entry points can never validate an account differently.

    Caller is responsible for wrapping in transaction.atomic() if this needs
    to succeed/fail together with other writes (e.g. marking payment).
    """
    if not f_name or len(f_name) < 1:
        return None, JsonResponse(
            {"message": "First name must be at least one character"}, status=400
        )

    if not l_name or len(l_name) < 1:
        return None, JsonResponse(
            {"message": "Last name must be at least one character"}, status=400
        )

    email = normalize_email(email)
    try:
        validate_email(email)
    except ValidationError:
        return None, JsonResponse({"message": "Invalid email"}, status=400)

    if email_in_use(email):
        return None, JsonResponse({"message": "Email already in use"}, status=409)

    try:
        validate_password(password)
    except ValidationError:
        return None, JsonResponse({"message": "Password is too weak"}, status=400)

    user = User(username=email, email=email, first_name=f_name, last_name=l_name)
    user.set_password(password)
    user.save()

    delegate = Delegate(user=user, pronouns=pronouns, year=year)

    if school_id:
        if str(school_id).isdigit() and School.objects.filter(pk=school_id).exists():
            delegate.school_id = school_id
    elif other_school_name and len(other_school_name) > 0:
        delegate.other_school = other_school_name
        NewSchool.objects.create(name=other_school_name)

    delegate.save()

    return user, None


def create_delegate(request):
    """
    POST: Create new delegate account
    Required fields:
        - f_name, l_name: First and last name
        - email: Email (used as username)
        - password: Account password
        - pronouns: Preferred pronouns
        - year: Academic year
        - school_id or other_school_name: School affiliation
    Returns 400 for invalid data, 409 for duplicate email
    """
    if request.method == "POST":
        data = json.loads(request.body)

        try:
            with transaction.atomic():
                user, error = _create_delegate_account(
                    f_name=data.get("f_name"),
                    l_name=data.get("l_name"),
                    email=data.get("email"),
                    password=data.get("password"),
                    pronouns=data.get("pronouns"),
                    year=data.get("year"),
                    school_id=data.get("school_id"),
                    other_school_name=data.get("other_school_name"),
                )
                if error:
                    return error
        except Exception:
            return JsonResponse({"message": "Server error during registration"}, status=500)

        # login
        login(request, user)

        return HttpResponse(
            serializers.serialize_user(user), content_type="application/json"
        )
    else:
        return JsonResponse({"message": "Method not allowed"}, status=405)

def login_delegate(request):
    """
    POST: Authenticate delegate
    Required fields:
        - email: User email
        - password: Account password
    Returns 400 for invalid credentials, 403 for non-delegate accounts
    """
    if request.method == "POST":
        data = json.loads(request.body)

        email = data.get("email")
        password = data.get("password")

        if email is None or len(email) == 0:
            return JsonResponse({"message": "Must provide email"}, status=400)

        if password is None or len(password) == 0:
            return JsonResponse({"message": "Must provide password"}, status=400)

        user = authenticate_delegate(request, email, password)

        if user is None:
            return JsonResponse({"message": "Invalid credentials"}, status=400)

        # authenticate_delegate returns the plain user, so name the backend.
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")

        return HttpResponse(
            serializers.serialize_user(user), content_type="application/json"
        )
    else:
        return JsonResponse({"message": "Method not allowed"}, status=405)


def logout_user(request):
    """
    POST: Logout current user
    Returns 200 on success
    """
    if request.method == "POST":
        logout(request)

        return JsonResponse({"message": "Logout successful"})
    else:
        return JsonResponse({"message": "Method not allowed"}, status=405)


def request_password_reset(request):
    """
    POST: Request password reset token
    Required fields:
        - email: User email
    Returns 200 on success, 404 if email not found
    """
    if request.method == "POST":
        data = json.loads(request.body)

        email = data.get("email")

        if not email or email == "":
            return JsonResponse({"message": "Must provide email"}, status=400)

        # return "success" even if no connected user exists
        user = find_user_by_email(email)
        if user is None:
            return JsonResponse(
                {
                    "message": "If email is connected to account, reset password link has been sent"
                }
            )

        token_generator = PasswordResetTokenGenerator()
        token = token_generator.make_token(user)

        reset = PasswordReset(
            email=user.email,
            token=token,
            expiration=timezone.now() + timezone.timedelta(minutes=15),
        )
        reset.save()

        reset_url = f"{env('RESET_PASSWORD_URL')}/{token}"

        # send email
        subject = "FACT Account Password Reset"
        body = f"Hi {user.first_name}. You are receiving this email because you requested a password reset. Click on the link to create a new password\n\n{reset_url}\n\n If you didn't request a password reset, you can ignore this email. Your password will not be changed. This link will expire in 15 minutes."
        from_email = env("EMAIL_HOST_USER")
        to_email = [user.email]

        send_mail(subject, body, from_email, to_email)

        return JsonResponse(
            {
                "message": "If email is connected to account, reset password link has been sent"
            }
        )
    else:
        return JsonResponse({"message": "Method not allowed"}, status=405)


def reset_password(request):
    """
    POST: Reset password using token
    Required fields:
        - email: User email
        - token: Reset token
        - password: New password
    Returns 400 for invalid data, 404 for invalid token
    """
    if request.method == "POST":
        data = json.loads(request.body)

        password = data.get("password")
        token = data.get("token")

        if not password or password == "":
            return JsonResponse({"message": "Must provide password"}, status=400)

        if not token or token == "":
            return JsonResponse({"message": "Must provide token"}, status=400)

        PasswordReset.objects.filter(expiration__lt=timezone.now()).delete()

        try:
            reset = PasswordReset.objects.get(token=token)
            email = reset.email
            reset.delete()

            user = find_user_by_email(email)
            if user is None:
                raise User.DoesNotExist
            user.set_password(password)
            user.save()
        except (PasswordReset.DoesNotExist, User.DoesNotExist):
            return JsonResponse({"message": "Invalid reset token"}, status=409)

        return JsonResponse({"message": "success"})
    else:
        return JsonResponse({"message": "Method not allowed"}, status=405)
