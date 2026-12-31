import json
import re
import secrets
import string
import unicodedata
from django.http import HttpResponse, JsonResponse
from django.core import serializers as django_serializers
from django.contrib.auth.models import User
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.contrib.auth import login, authenticate
from django.db import transaction
from django.utils import timezone
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.contrib.auth.password_validation import validate_password

from registration import serializers
from registration.accounts import (
    authenticate_username,
    change_email,
    email_in_use,
    normalize_email,
)
from registration.permissions import admin_required_response
from registration.models import (
    AccountSetUp,
    Facilitator,
    FacilitatorContact,
    FacilitatorRegistration,
    FacilitatorWorkshop,
    Workshop,
    Registration
)


def facilitators(request):
    """
    GET: List all facilitators
    POST: Create new facilitator account (admin only; facilitators themselves
        use the emailed set-up link)
    PUT: Update current facilitator profile
    DELETE: Delete current facilitator account
    Required fields for POST:
        - f_name, l_name: First and last name
        - email: Email (used as username)
        - password: Account password
        - workshops: List of workshop IDs
    Required fields for PUT:
        - f_name, l_name, email, password (for auth)
        - workshops: List of workshop IDs
    Returns 403 if not authenticated, 400 for invalid data, 409 for conflicts
    """
    user = request.user
    if request.method == "GET":
        data = django_serializers.serialize("json", Facilitator.objects.all())
        return HttpResponse(data, content_type="application/json")

    elif request.method == "PUT":
        if not user.is_authenticated or not hasattr(user, "facilitator"):
            return JsonResponse({"message": "No facilitator logged in"}, status=403)

        data = json.loads(request.body)

        f_name = data.get("f_name")
        l_name = data.get("l_name")
        email = data.get("email")
        password = data.get("password")
        new_password = data.get("new_password")
        workshops = data.get("workshops", [])
        fa_name = data.get("fa_name")
        fa_contact = data.get("fa_contact")

        # update user data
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

        # update facilitator data
        facilitator = user.facilitator

        if fa_name and len(fa_name) > 0:
            facilitator.fa_name = fa_name

        if fa_contact and len(fa_contact) > 0:
            facilitator.fa_contact = fa_contact

        facilitator.save()

        # update facilitator workshops (different from delegate workshops)
        if workshops:
            FacilitatorWorkshop.objects.filter(facilitator=facilitator).delete()
            for workshop_id in workshops:
                workshop = Workshop.objects.get(pk=workshop_id)
                FacilitatorWorkshop.objects.create(
                    facilitator=facilitator, workshop=workshop
                )

        user.save()

        return HttpResponse(
            serializers.serialize_facilitator(facilitator),
            content_type="application/json",
        )

    elif request.method == "POST":
        denied = admin_required_response(request)
        if denied:
            return denied

        data = json.loads(request.body)

        f_name = data.get("f_name")
        l_name = data.get("l_name")
        email = data.get("email")
        password = data.get("password")
        workshops = data.get("workshops", [])

        # validate data
        if not f_name or len(f_name) < 1:
            return JsonResponse(
                {"message": "First name must be at least one character"}, status=400
            )

        if not l_name or len(l_name) < 1:
            return JsonResponse(
                {"message": "Last name must be at least one character"}, status=400
            )

        email = normalize_email(email)
        try:
            validate_email(email)
        except ValidationError:
            return JsonResponse({"message": "Invalid email"}, status=400)

        if email_in_use(email):
            return JsonResponse({"message": "Email already in use"}, status=400)

        try:
            validate_password(password)
        except ValidationError:
            return JsonResponse(
                {"message": "Password is not strong enough"}, status=400
            )

        # set user data
        user = User(username=email, email=email, first_name=f_name, last_name=l_name)
        user.set_password(password)
        user.save()

        # set facilitator data
        facilitator = Facilitator(user=user)
        facilitator.save()

        # set facilitator workshops
        for workshop_id in workshops:
            workshop = Workshop.objects.get(pk=workshop_id)
            FacilitatorWorkshop.objects.create(
                facilitator=facilitator, workshop=workshop
            )

        return HttpResponse(
            serializers.serialize_facilitator(facilitator),
            content_type="application/json",
        )

    elif request.method == "DELETE":
        if not user.is_authenticated or not hasattr(user, "facilitator"):
            return JsonResponse({"message": "No facilitator logged in"}, status=403)

        user.delete()

        return JsonResponse({"message": "success"})

    else:
        return JsonResponse({"message": "method not allowed"}, status=405)


def me(request):
    """
    GET: Get current facilitator profile
    Returns 403 if not authenticated
    """
    user = request.user

    if request.method == "GET":
        if not user.is_authenticated or not hasattr(user, "facilitator"):
            return JsonResponse({"message": "No facilitator logged in"}, status=403)

        return HttpResponse(
            serializers.serialize_facilitator(user.facilitator),
            content_type="application/json",
        )
    else:
        return JsonResponse({"message": "Method not allowed"}, 405)


def facilitator_account_set_up(request):
    """
    POST: Complete facilitator account setup
    Required fields:
        - email: User email
        - password: Account password
        - token: Setup token
    Returns 400 for invalid data, 409 for invalid token
    """
    if request.method == "POST":
        data = json.loads(request.body)

        email = data.get("email")
        password = data.get("password")
        token = data.get("token")

        if not password or password == "":
            return JsonResponse({"message": "Must provide password"}, status=400)

        if not token or token == "":
            return JsonResponse({"message": "Must provide token"}, status=400)

        if not email or email == "":
            return JsonResponse({"message": "Must provide email"}, status=400)

        email = normalize_email(email)
        try:
            validate_email(email)
        except ValidationError:
            return JsonResponse({"message": "Invalid email"}, status=400)

        try:
            validate_password(password)
        except ValidationError:
            return JsonResponse(
                {"message": "Password is not strong enough"}, status=400
            )

        AccountSetUp.objects.filter(expiration__lt=timezone.now()).delete()

        try:
            with transaction.atomic():
                setup = AccountSetUp.objects.get(token=token)
                username = setup.username
                setup.delete()

                user = User.objects.get(username=username)
                user.set_password(password)
                user.email = email
                user.save()

                facilitator = Facilitator.objects.filter(user=user).first()
                if facilitator:
                    # Once set up, the sheet must never send another setup link:
                    # a setup link resets the password.
                    FacilitatorContact.objects.update_or_create(
                        facilitator=facilitator,
                        defaults={"setup_completed_at": timezone.now()},
                    )
        except (AccountSetUp.DoesNotExist, User.DoesNotExist):
            return JsonResponse({"message": "Invalid set up token"}, status=409)

        return JsonResponse({"message": "success"})
    else:
        return JsonResponse({"message": "method not allowed"}, status=405)


def login_facilitator(request):
    """
    POST: Authenticate facilitator
    Required fields:
        - email: User email
        - password: Account password
    Returns 400 for invalid credentials, 403 for non-facilitator accounts
    """
    user = request.user

    if request.method == "POST":
        data = json.loads(request.body)

        username = data.get("username")
        password = data.get("password")

        if username is None or len(username) == 0:
            return JsonResponse({"message": "Must provide username"}, status=400)

        if password is None or len(password) == 0:
            return JsonResponse({"message": "Must provide password"}, status=400)

        user = authenticate_username(request, username, password)

        if user is None:
            return JsonResponse({"message": "Invalid credentials"}, status=400)

        if not hasattr(user, "facilitator"):
            return JsonResponse(
                {"message": "No associated facilitator account"}, status=403
            )

        login(request, user)

        return HttpResponse(
            serializers.serialize_facilitator(user.facilitator),
            content_type="application/json",
        )
    else:
        return JsonResponse({"message": "Method not allowed"}, status=405)


def create_facilitator_account(department_name):
    """
    Create a new facilitator account for a department.
    Args:
        department_name: Name of the department
    Returns:
        tuple: (username, token) for account setup
    """
    # create username (first 9 letters of provided name + 4 random numbers)
    normalized_string = unicodedata.normalize("NFKD", department_name)
    ascii_string = normalized_string.encode("ascii", "ignore").decode("ascii")
    cleaned_string = re.sub(r"[^a-zA-Z]", "", ascii_string)

    digits = string.digits

    username = cleaned_string[:9].lower()

    for i in range(4):
        username += secrets.choice(digits)

    user = User(username=username, first_name=department_name)
    alphabet = string.ascii_letters + string.digits
    password = "".join(secrets.choice(alphabet) for i in range(8))
    user.set_password(password)
    user.save()

    token_generator = PasswordResetTokenGenerator()
    token = token_generator.make_token(user)
    expiration = timezone.now() + timezone.timedelta(days=7)

    reset = AccountSetUp(
        username=username,
        token=token,
        expiration=expiration,
    )
    reset.save()

    return (user, token, expiration)


def register_facilitator(request):
    """
    PUT: Set which workshops one of the logged-in facilitator's people attends
    Required fields:
        - facilitator_name: One of the names on that facilitator's account
        - workshops: List of workshop IDs
    Returns 403 if not logged in as a facilitator or the name isn't theirs,
    400 for invalid data, 409 for a full workshop
    """
    if request.method == "PUT":
        user = request.user
        if not user.is_authenticated or not hasattr(user, "facilitator"):
            return JsonResponse({"message": "No facilitator logged in"}, status=403)

        data = json.loads(request.body)

        workshops = data.get("workshops")
        facilitator_name = data.get("facilitator_name")

        if not facilitator_name or facilitator_name == "":
            return JsonResponse(
                {"message": "Must provide facilitator name and workshop"}, status=400
            )

        # Registrations are stored by name alone, so without this one
        # facilitator could change another's workshops.
        names = {str(name).strip() for name in user.facilitator.facilitators}
        if str(facilitator_name).strip() not in names:
            return JsonResponse(
                {"message": "That name isn't on your facilitator account"}, status=403
            )

        requested_ids = sorted({int(workshop) for workshop in workshops if workshop})

        # capacity check + write happen together under row locks (sorted by
        # pk to keep lock order consistent across concurrent requests and
        # avoid deadlocks) so a facilitator and a delegate racing for the
        # last seat can't both pass the check before either writes — see
        # IT Bugs FACT 2024 #6 ("why are we over capacity").
        with transaction.atomic():
            workshops_by_id = {
                w.pk: w
                for w in Workshop.objects.select_for_update().filter(pk__in=requested_ids)
            }

            if len(workshops_by_id) != len(requested_ids):
                return JsonResponse({"message": "Workshop not found"}, status=404)

            sessions = set()
            for workshop_id in requested_ids:
                workshop_obj = workshops_by_id[workshop_id]

                if workshop_obj.session in sessions:
                    return JsonResponse(
                        {
                            "message": "Can not register for more than one workshop in a single session"
                        },
                        status=400,
                    )

                sessions.add(workshop_obj.session)

                # No room yet means no capacity to check against (checked
                # before the delete below, so a rejection keeps old picks).
                if workshop_obj.location is None:
                    return JsonResponse(
                        {"message": f"{workshop_obj.title} isn't open for registration yet"},
                        status=409,
                    )

            # clear workshops
            FacilitatorRegistration.objects.filter(
                facilitator_name=facilitator_name
            ).delete()

            registrations = []

            for workshop_id in requested_ids:
                workshop_obj = workshops_by_id[workshop_id]

                # workshop cap
                capacity = (
                    Registration.objects.filter(workshop_id=workshop_id).count()
                    + FacilitatorRegistration.objects.filter(
                        workshop_id=workshop_id
                    ).count()
                    + workshop_obj.seats_held()
                )

                if capacity >= workshop_obj.location.capacity:
                    # Returning alone would commit the delete above and lose
                    # the workshops they already had.
                    transaction.set_rollback(True)
                    return JsonResponse(
                        {"message": f"{workshop_obj.title} is full"}, status=409
                    )

                registration = FacilitatorRegistration(
                    facilitator_name=facilitator_name, workshop_id=workshop_id
                )
                registration.save()

                registrations.append(registration)

        data = django_serializers.serialize("json", registrations)
        return HttpResponse(data, content_type="application/json")
    else:
        return JsonResponse({"message": "method not allowed"}, status=405)
