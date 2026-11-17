import re
import secrets
import string
import time
import logging
import threading
from urllib.parse import urljoin, urlparse

import httpx

from django.conf import settings
from django.contrib.auth import get_user_model

from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage, send_mail
from django.core.mail.backends.filebased import EmailBackend as FileEmailBackend
from django.core.validators import validate_email
from django.core.mail.backends.smtp import EmailBackend as SMTPEmailBackend

from .models import AllowedEmail, UserProfile, assign_user_role
from .student_email_tasks import queue_student_account_email


User = get_user_model()


BISU_EMAIL_DOMAIN = "bisu.edu.ph"
logger = logging.getLogger(__name__)
_EMAILJS_RATE_LOCK = threading.Lock()
_EMAILJS_LAST_REQUEST_AT = 0.0


def _student_account_login_url(request=None):
    configured_base_url = getattr(settings, "SYSTEM_BASE_URL", "").strip().rstrip("/")
    if configured_base_url:
        parsed = urlparse(configured_base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("SYSTEM_BASE_URL must be an absolute HTTP or HTTPS URL.")
        return urljoin(configured_base_url + "/", "accounts/login/")
    if request is not None:
        return request.build_absolute_uri("/accounts/login/")
    return "/accounts/login/"


def _local_student_email_connection():
    return FileEmailBackend(
        file_path=getattr(settings, "EMAIL_FILE_PATH", ""),
        fail_silently=False,
    )


def _emailjs_configuration():
    required = (
        getattr(settings, "EMAILJS_SERVICE_ID", "").strip(),
        getattr(settings, "EMAILJS_TEMPLATE_ID", "").strip(),
        getattr(settings, "EMAILJS_PUBLIC_KEY", "").strip(),
        getattr(settings, "EMAILJS_PRIVATE_KEY", "").strip(),
    )
    if not all(required):
        raise ValueError("EmailJS settings are incomplete; account email was not sent.")
    return required


def _send_emailjs_account_email(full_name, username, student_email, temporary_password, login_url):
    global _EMAILJS_LAST_REQUEST_AT

    service_id, template_id, public_key, private_key = _emailjs_configuration()
    try:
        validate_email(student_email)
    except ValidationError as exc:
        raise ValueError("The registered email address is invalid; no email was sent.") from exc
    login_parts = urlparse(login_url)
    if login_parts.scheme not in {"http", "https"} or not login_parts.netloc:
        raise ValueError("SYSTEM_BASE_URL must provide an absolute login URL for EmailJS emails.")

    payload = {
        "service_id": service_id,
        "template_id": template_id,
        "user_id": public_key,
        "accessToken": private_key,
        "template_params": {
            "subject": "BISU TES account details",
            "student_name": full_name or username,
            "login_url": login_url,
            "username": username,
            "student_email": student_email,
            "temporary_password": temporary_password,
            "to_email": student_email,
            # Retained for templates created during the demo-only integration.
            "demo_notice": "",
        },
    }
    # EmailJS permits one request per second. Serialize the two local worker threads.
    with _EMAILJS_RATE_LOCK:
        delay = 1.05 - (time.monotonic() - _EMAILJS_LAST_REQUEST_AT)
        if delay > 0:
            time.sleep(delay)
        try:
            response = httpx.post(
                "https://api.emailjs.com/api/v1.0/email/send",
                json=payload,
                headers={
                    "User-Agent": "BISU-Teacher-Evaluation-System/1.0",
                },
                timeout=15,
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # Keep the useful provider rejection reason in the server log, while
            # ensuring an echoed request value cannot expose account details.
            try:
                response_body = exc.response.text.strip()
            except Exception:
                response_body = ""
            for sensitive_value in (
                private_key,
                public_key,
                temporary_password,
                student_email,
                username,
                full_name,
            ):
                if sensitive_value:
                    response_body = response_body.replace(sensitive_value, "[redacted]")
            response_body = re.sub(
                r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}",
                "[email]",
                response_body,
                flags=re.IGNORECASE,
            )
            response_body = " ".join(response_body.split())
            diagnostic_headers = {
                name: exc.response.headers[name]
                for name in ("server", "cf-ray", "cf-cache-status", "content-type")
                if name in exc.response.headers
            }
            logger.warning(
                "EmailJS rejected account email: status=%s headers=%s response=%s",
                exc.response.status_code,
                diagnostic_headers,
                response_body[:300] or "<empty>",
            )
            raise RuntimeError("EmailJS could not send the account email; check service configuration.") from exc
        except httpx.RequestError as exc:
            raise RuntimeError("EmailJS could not send the account email; check service configuration.") from exc
        finally:
            _EMAILJS_LAST_REQUEST_AT = time.monotonic()


def _deliver_student_account_email(full_name, username, student_email,
                                   temporary_password, login_url):
    mode = getattr(settings, "EMAIL_DELIVERY_MODE", "file").strip().lower()
    if mode not in {"file", "emailjs"}:
        raise ValueError("EMAIL_DELIVERY_MODE must be 'file' or 'emailjs'.")

    if mode == "emailjs":
        _send_emailjs_account_email(
            full_name, username, student_email, temporary_password, login_url
        )
        return

    subject = "BISU TES account details"
    message = (
        f"Hello {full_name or username},\n\n"
        "Your BISU Teacher Evaluation System student account has been created.\n\n"
        f"Login: {login_url}\n"
        f"Username: {username}\n"
        f"Email: {student_email}\n"
        f"Temporary password: {temporary_password}\n\n"
        "Please change your password after logging in.\n"
    )
    send_mail(
        subject,
        message,
        getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@localhost"),
        [student_email],
        fail_silently=False,
        connection=_local_student_email_connection(),
    )


def normalize_email_name_part(value):
    normalized = re.sub(r"[^a-z0-9]+", ".", (value or "").strip().lower())
    return normalized.strip(".")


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


def unique_username_from_student_id(student_id, existing_usernames=None):
    base = (student_id or "").strip()
    if not base:
        base = "student"
    existing = (
        {username.lower() for username in existing_usernames}
        if existing_usernames is not None
        else None
    )
    candidate = base
    if existing is not None and candidate.lower() not in existing:
        return candidate
    suffix = 2
    while User.objects.filter(username__iexact=candidate).exists():
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def send_student_account_email(user, temporary_password, request=None):
    _deliver_student_account_email(
        user.get_full_name(),
        user.username,
        user.email,
        temporary_password,
        _student_account_login_url(request),
    )


def send_user_account_email(user, temporary_password, request=None):
    """Send generic login credentials for a newly created non-student account."""
    login_url = _student_account_login_url(request)
    delivery_mode = getattr(settings, "EMAIL_DELIVERY_MODE", "file").strip().lower()
    if delivery_mode == "emailjs":
        _send_emailjs_account_email(
            user.get_full_name(),
            user.username,
            user.email,
            temporary_password,
            login_url,
        )
        return
    if delivery_mode != "file":
        raise ValueError("EMAIL_DELIVERY_MODE must be 'file' or 'emailjs'.")

    message = (
        f"Hello {user.get_full_name() or user.username},\n\n"
        "Your BISU Teacher Evaluation System account has been created.\n\n"
        f"Login: {login_url}\n"
        f"Username: {user.username}\n"
        f"Email: {user.email}\n"
        f"Temporary password: {temporary_password}\n\n"
        "Please change your password after logging in.\n"
    )
    send_mail(
        "BISU TES account details",
        message,
        getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@localhost"),
        [user.email],
        fail_silently=False,
        connection=_local_student_email_connection(),
    )


def send_student_account_emails(accounts, request=None, performance_metrics=None):
    """Send a batch over one mail connection and return recipient-specific errors."""
    accounts = list(accounts)
    if not accounts:
        return []

    delivery_mode = getattr(settings, "EMAIL_DELIVERY_MODE", "file").strip().lower()
    if delivery_mode not in {"file", "emailjs"}:
        return [
            (user.email, "Account email was not sent because the delivery mode is invalid.")
            for user, _temporary_password in accounts
        ]
    if delivery_mode == "emailjs":
        errors = []
        for user, temporary_password in accounts:
            recipient = user.email
            if performance_metrics is not None:
                performance_metrics["emails_attempted"] += 1
            try:
                send_student_account_email(user, temporary_password, request=request)
                if performance_metrics is not None:
                    performance_metrics["emails_sent"] = (
                        (performance_metrics["emails_sent"] or 0) + 1
                    )
            except Exception:
                errors.append((recipient, "Account email delivery failed."))
        return errors

    try:
        login_url = _student_account_login_url(request)
    except Exception:
        return [
            (user.email, "Account email was not sent because the login URL configuration is invalid.")
            for user, _temporary_password in accounts
        ]
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@localhost")
    messages = []
    recipients = []
    for user, temporary_password in accounts:
        recipients.append(user.email)
        body = (
            f"Hello {user.get_full_name() or user.username},\n\n"
            "Your BISU Teacher Evaluation System student account has been created.\n\n"
            f"Login: {login_url}\n"
            f"Username: {user.username}\n"
            f"Email: {user.email}\n"
            f"Temporary password: {temporary_password}\n\n"
            "Please change your password after logging in.\n"
        )
        messages.append(EmailMessage(
            "BISU TES account details",
            body,
            from_email,
            [user.email],
        ))

    connection = _local_student_email_connection()
    for message in messages:
        message.connection = connection

    original_open = None
    original_send = None
    if performance_metrics is not None and isinstance(connection, SMTPEmailBackend):
        original_open = connection.open
        original_send = connection._send

        def timed_open(*args, **kwargs):
            started = time.perf_counter()
            try:
                return original_open(*args, **kwargs)
            finally:
                elapsed = time.perf_counter() - started
                current = performance_metrics["smtp_connection_seconds"] or 0.0
                performance_metrics["smtp_connection_seconds"] = current + elapsed

        def timed_send(message):
            started = time.perf_counter()
            try:
                return original_send(message)
            finally:
                performance_metrics["individual_email_seconds"].append(
                    time.perf_counter() - started
                )

        connection.open = timed_open
        connection._send = timed_send

    send_started = time.perf_counter() if performance_metrics is not None else None
    if performance_metrics is not None:
        performance_metrics["emails_attempted"] += len(messages)
    send_error = None
    sent_count = None
    try:
        sent_count = connection.send_messages(messages)
    except Exception as exc:
        send_error = exc
    finally:
        if performance_metrics is not None:
            performance_metrics["email_send_seconds"] += time.perf_counter() - send_started
        if original_open is not None:
            connection.open = original_open
            connection._send = original_send

    if performance_metrics is not None and send_error is None:
        performance_metrics["emails_sent"] = (
            (performance_metrics["emails_sent"] or 0) + (sent_count or 0)
        )
    if send_error is not None:
        return [(email, str(send_error)) for email in recipients]

    if sent_count == len(messages):
        return []
    return [
        (email, "Mail server did not accept the message.")
        for email in recipients[sent_count:]
    ]


def provision_student_account(
    student_id,
    first_name,
    last_name,
    offering,
    preferred_email=None,
    request=None,
    send_email=True,
    performance_metrics=None,
    existing_emails=None,
    existing_usernames=None,
    reserved_import_emails=None,
    student_role=None,
):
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
    email_exists = (
        email.lower() in existing_emails
        if existing_emails is not None
        else User.objects.filter(email__iexact=email).exists()
    )
    if email_exists:
        reserved_emails = set(reserved_import_emails or ())
        reserved_emails.add(email)
        email = generate_bisu_email(
            first_name,
            last_name,
            reserved_emails=reserved_emails,
        )

    username = unique_username_from_student_id(
        student_id,
        existing_usernames=existing_usernames,
    )
    if existing_emails is not None:
        existing_emails.add(email.lower())
    if reserved_import_emails is not None:
        reserved_import_emails.add(email.lower())
    if existing_usernames is not None:
        existing_usernames.add(username.lower())

    temporary_password = make_temporary_password()
    user = User(
        username=username,
        email=email,
        first_name=(first_name or "").strip(),
        last_name=(last_name or "").strip(),
    )
    password_hash_started = time.perf_counter() if performance_metrics is not None else None
    user.set_password(temporary_password)
    if performance_metrics is not None:
        performance_metrics["password_hash_seconds"] += time.perf_counter() - password_hash_started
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
    assign_user_role(user, "student", role=student_role)
    AllowedEmail.objects.update_or_create(
        email__iexact=email,
        defaults={
            "email": email,
            "allowed_type": "student",
            "is_registered": True,
        },
    )

    email_queued = False
    email_error = ""
    if not send_email:
        pass
    elif getattr(settings, "STUDENT_ACCOUNT_EMAIL_ASYNC", False):
        queue_student_account_email(user, temporary_password, request=request)
        email_queued = True
    else:
        try:
            send_student_account_email(user, temporary_password, request=request)
        except Exception as exc:
            email_error = str(exc)

    return {
        "user": user,
        "profile": profile,
        "created": True,
        "temporary_password": temporary_password,
        "email_queued": email_queued,
        "email_error": email_error,
    }
