import re
import secrets
import string

from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import send_mail

from .models import AllowedEmail, UserProfile, assign_user_role


BISU_EMAIL_DOMAIN = "bisu.edu.ph"


def normalize_email_name_part(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").strip().lower())


def drop_trailing_middle_initial(value):
    parts = (value or "").strip().split()
    if len(parts) <= 1:
        return (value or "").strip()
    last_token = parts[-1].strip()
    if len(normalize_email_name_part(last_token)) == 1:
        return " ".join(parts[:-1]).strip()
    return (value or "").strip()


def parse_ismis_name(value):
    raw_name = (value or "").strip()
    if not raw_name:
        return "", "", "Name is required."
    if "," not in raw_name:
        return "", "", "Name must use ISMIS format: Last Name, First Name."

    last_name, first_name = [part.strip() for part in raw_name.split(",", 1)]
    first_name = drop_trailing_middle_initial(first_name)
    if not first_name or not last_name:
        return "", "", "Name must include both last name and first name."
    return first_name, last_name, ""


def generate_bisu_email(first_name, last_name, reserved_emails=None, existing_emails=None):
    reserved = {email.lower() for email in (reserved_emails or set())}
    existing = {email.lower() for email in (existing_emails or set())}
    first = normalize_email_name_part(first_name)
    last = normalize_email_name_part(last_name)
    if not first or not last:
        return ""

    base = f"{first}.{last}"
    candidate = f"{base}@{BISU_EMAIL_DOMAIN}"
    suffix = 2
    while (
        candidate.lower() in reserved
        or candidate.lower() in existing
        or (existing_emails is None and User.objects.filter(email__iexact=candidate).exists())
    ):
        candidate = f"{base}{suffix}@{BISU_EMAIL_DOMAIN}"
        suffix += 1
    return candidate


def make_temporary_password(length=12):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def unique_username_from_student_id(student_id):
    base = (student_id or "").strip()
    if not base:
        base = "student"
    candidate = base
    suffix = 2
    while User.objects.filter(username__iexact=candidate).exists():
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def send_student_account_email(user, temporary_password, request=None):
    login_url = "/accounts/login/"
    if request is not None:
        login_url = request.build_absolute_uri(login_url)

    subject = "BISU TES account details"
    message = (
        f"Hello {user.get_full_name() or user.username},\n\n"
        "Your BISU Teacher Evaluation System student account has been created.\n\n"
        f"Login: {login_url}\n"
        f"Username: {user.username}\n"
        f"Email: {user.email}\n"
        f"Temporary password: {temporary_password}\n\n"
        "Please change your password after logging in.\n"
    )
    send_mail(
        subject,
        message,
        getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@localhost"),
        [user.email],
        fail_silently=False,
    )


def provision_student_account(student_id, first_name, last_name, offering, preferred_email=None, request=None):
    student_id = (student_id or "").strip()
    profile = UserProfile.objects.filter(student_id__iexact=student_id).select_related("user").first()
    if profile:
        if profile.user.email:
            AllowedEmail.objects.update_or_create(
                email__iexact=profile.user.email,
                defaults={
                    "email": profile.user.email,
                    "allowed_type": "student",
                    "is_registered": True,
                },
            )
        return {
            "user": profile.user,
            "created": False,
            "temporary_password": "",
            "email_error": "",
        }

    email = (preferred_email or "").strip().lower()
    if not email:
        email = generate_bisu_email(first_name, last_name)
    if User.objects.filter(email__iexact=email).exists():
        email = generate_bisu_email(first_name, last_name, reserved_emails={email})

    temporary_password = make_temporary_password()
    user = User(
        username=unique_username_from_student_id(student_id),
        email=email,
        first_name=(first_name or "").strip(),
        last_name=(last_name or "").strip(),
    )
    user.set_password(temporary_password)
    user.save()

    course = getattr(offering, "course", None)
    department = getattr(course, "department", None) if course else None
    college = getattr(department, "college", None) if department else None
    profile = UserProfile.objects.create(
        user=user,
        student_id=student_id,
        course=course,
        department=department,
        college=college,
    )
    assign_user_role(user, "student")
    AllowedEmail.objects.update_or_create(
        email__iexact=email,
        defaults={
            "email": email,
            "allowed_type": "student",
            "is_registered": True,
        },
    )

    email_error = ""
    try:
        send_student_account_email(user, temporary_password, request=request)
    except Exception as exc:
        email_error = str(exc)

    return {
        "user": user,
        "profile": profile,
        "created": True,
        "temporary_password": temporary_password,
        "email_error": email_error,
    }
