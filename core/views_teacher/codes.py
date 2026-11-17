import csv
import io
import logging
import time
from functools import wraps
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model

from django.db import connection, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.forms import StudentEnrollmentUploadForm
from core.models import (
    AcademicCourse,
    CourseOffering,
    Role,
    StudentEnrollment,
    UserProfile,
)
from core.student_accounts import (
    generate_bisu_email,
    parse_ismis_name,
    provision_student_account,
    send_student_account_emails,
)
from core.view_helpers.periods import period_filter_options as _period_filter_options
from core.view_helpers.periods import select_period_from_list as _select_period_from_list
from core.view_helpers.roles import access_required
from core.views import (
    _can_access_teacher_panel,
    _csv_row_value,
    _filter_offerings_to_period_term,
    _redirect_to_next_or_default,
    _student_import_period_for_request,
    _teacher_available_periods,
    _teacher_code_overview,
)


User = get_user_model()


STUDENT_IMPORT_PREVIEW_SESSION_KEY = "teacher_student_import_preview"
logger = logging.getLogger(__name__)


class _StudentImportQueryCounter:
    """Count executed SQL without retaining SQL text or parameters."""

    def __init__(self):
        self.count = 0

    def __call__(self, execute, sql, params, many, context):
        self.count += 1
        return execute(sql, params, many, context)


def _student_import_collision_lookup_sets(rows):
    """Load existing usernames/emails relevant to this import in one query."""
    lookup = Q()
    has_lookup = False
    for row in rows:
        if row.get("status") != "new":
            continue

        student_id = (row.get("student_id") or "").strip()
        if student_id:
            lookup |= Q(username__iexact=student_id)
            has_lookup = True

        preferred_email = (row.get("email") or "").strip()
        if preferred_email:
            lookup |= Q(email__iexact=preferred_email)
            has_lookup = True

    if not has_lookup:
        return set(), set()

    existing_emails = set()
    existing_usernames = set()
    for email, username in User.objects.filter(lookup).values_list("email", "username"):
        if email:
            existing_emails.add(email.lower())
        if username:
            existing_usernames.add(username.lower())
    return existing_emails, existing_usernames


def _measure_student_import_confirmation(view_func):
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        enabled = getattr(settings, "STUDENT_IMPORT_PERFORMANCE_LOGGING", False)
        is_confirmation = (
            request.method == "POST"
            and (request.POST.get("action") or "preview_students").strip() == "confirm_students"
        )
        if not enabled or not is_confirmation:
            return view_func(request, *args, **kwargs)

        metrics = {
            "provision_seconds": 0.0,
            "enrollment_seconds": 0.0,
            "transaction_seconds": 0.0,
            "password_hash_seconds": 0.0,
            "new_accounts": 0,
            "existing_accounts": 0,
            "created_enrollments": 0,
            "emails_queued": 0,
            "emails_attempted": 0,
            "emails_sent": None,
            "smtp_connection_seconds": None,
            "email_send_seconds": 0.0,
            "individual_email_seconds": [],
        }
        request._student_import_performance_metrics = metrics
        query_counter = _StudentImportQueryCounter()
        started = time.perf_counter()
        failed = False
        try:
            # This wraps the full view body, including offering/period reads and
            # transaction queries, but stores no SQL or parameter values.
            with connection.execute_wrapper(query_counter):
                response = view_func(request, *args, **kwargs)
            return response
        except Exception:
            failed = True
            raise
        finally:
            total_seconds = time.perf_counter() - started
            individual_ms = ",".join(
                str(round(seconds * 1000, 1))
                for seconds in metrics["individual_email_seconds"]
            ) or "none"
            smtp_connect_ms = metrics["smtp_connection_seconds"]
            smtp_connect_ms = "n/a" if smtp_connect_ms is None else round(smtp_connect_ms * 1000, 1)
            sent_count = metrics["emails_sent"]
            sent_count = "unknown" if sent_count is None else sent_count
            logger.warning(
                "student_import_performance total_ms=%.1f db_provision_ms=%.1f "
                "enrollment_ms=%.1f transaction_ms=%.1f password_hash_ms=%.1f smtp_connect_ms=%s "
                "email_send_ms=%.1f individual_email_ms=%s sql_queries=%d "
                "new_accounts=%d existing_accounts=%d enrollments_created=%d "
                "emails_attempted=%d emails_queued=%d emails_sent=%s failed=%s",
                total_seconds * 1000,
                metrics["provision_seconds"] * 1000,
                metrics["enrollment_seconds"] * 1000,
                metrics["transaction_seconds"] * 1000,
                metrics["password_hash_seconds"] * 1000,
                smtp_connect_ms,
                metrics["email_send_seconds"] * 1000,
                individual_ms,
                query_counter.count,
                metrics["new_accounts"],
                metrics["existing_accounts"],
                metrics["created_enrollments"],
                metrics["emails_attempted"],
                metrics["emails_queued"],
                sent_count,
                failed,
            )

    return wrapped


def _student_import_redirect_url(period, preview_offering_id=None):
    query = {}
    if period:
        query["period"] = period.id
    if preview_offering_id:
        query["preview_import"] = preview_offering_id
    return f"{reverse('teacher_codes')}?{urlencode(query)}" if query else reverse("teacher_codes")


def _build_student_import_preview(reader, offering, period):
    fieldnames = {
        (str(fieldname).strip().lower() if fieldname is not None else "")
        for fieldname in (reader.fieldnames or [])
    }
    accepted_student_id_columns = {"student_id", "student no", "student_no", "student_number"}
    accepted_name_columns = {"name", "student_name", "full_name", "student"}
    missing = []
    if not fieldnames.intersection(accepted_student_id_columns):
        missing.append("student_id")
    if not fieldnames.intersection(accepted_name_columns):
        missing.append("name")
    if missing:
        return [], [f"CSV must include column(s): {', '.join(missing)}."]

    parsed_rows = []
    rows = []
    errors = []
    seen_student_ids = set()
    reserved_emails = set()

    for row_index, raw_row in enumerate(reader, start=2):
        row = {
            (str(key).strip().lower() if key is not None else ""): (
                str(value).strip() if value is not None else ""
            )
            for key, value in raw_row.items()
        }
        student_id = _csv_row_value(row, "student_id", "student no", "student_no", "student_number")
        raw_name = _csv_row_value(row, "name", "student_name", "full_name", "student")
        first_name, last_name, name_error = parse_ismis_name(raw_name)
        parsed_rows.append({
            "line": row_index,
            "student_id": student_id,
            "student_id_key": student_id.lower(),
            "name": raw_name,
            "first_name": first_name,
            "last_name": last_name,
            "email": "",
            "status": "error",
            "status_label": "",
            "error": "",
            "name_error": name_error,
        })

    student_ids = {
        row["student_id"]
        for row in parsed_rows
        if row["student_id"]
    }
    profiles_by_student_id = {
        (profile.student_id or "").strip().lower(): profile
        for profile in UserProfile.objects.filter(student_id__in=student_ids)
        .select_related("user")
        .prefetch_related("user__role_assignments__role")
    }
    existing_students = [
        profile.user
        for profile in profiles_by_student_id.values()
        if getattr(profile, "user", None)
    ]
    enrolled_student_ids = set()
    if existing_students:
        enrolled_student_ids = set(
            StudentEnrollment.objects.filter(
                student__in=existing_students,
                offering=offering,
                period=period,
            ).values_list("student_id", flat=True)
        )
    for preview in parsed_rows:
        name_error = preview.pop("name_error")

        if not preview["student_id"]:
            preview["error"] = "Missing student ID."
        elif preview["student_id_key"] in seen_student_ids:
            preview["error"] = "Duplicate student ID in this CSV."
        elif name_error:
            preview["error"] = name_error
        else:
            seen_student_ids.add(preview["student_id_key"])
            profile = profiles_by_student_id.get(preview["student_id_key"])
            if profile:
                student = profile.user
                preview["email"] = student.email or ""
                role_names = {
                    assignment.role.role_name
                    for assignment in student.role_assignments.all()
                }
                if role_names and "student" not in role_names:
                    preview["error"] = "Student ID belongs to a non-student account."
                elif student.id in enrolled_student_ids:
                    preview["status"] = "already_enrolled"
                    preview["status_label"] = "Already enrolled"
                else:
                    preview["status"] = "existing"
                    preview["status_label"] = "Existing account will be enrolled"
            else:
                generated_email = generate_bisu_email(
                    preview["first_name"],
                    preview["last_name"],
                    reserved_emails=reserved_emails,
                )
                if not generated_email:
                    preview["error"] = "Could not generate BISU email from this name."
                else:
                    preview["email"] = generated_email
                    reserved_emails.add(generated_email.lower())
                    preview["status"] = "new"
                    preview["status_label"] = "New account will be created"

        if preview["status"] == "error":
            preview["status_label"] = "Error"
            errors.append(f"Line {preview['line']}: {preview['error']}")
        preview.pop("student_id_key", None)
        rows.append(preview)

    return rows, errors


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_codes(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    available_periods = _teacher_available_periods(request.user)
    selected_period, selected_year, selected_semester = _select_period_from_list(available_periods, request)
    year_options, semester_options = _period_filter_options(available_periods)

    filter_offerings_qs = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=request.user),
        selected_period,
    )
    filter_course_ids = list(
        filter_offerings_qs.exclude(course__isnull=True)
        .values_list("course_id", flat=True)
        .distinct()
    )
    course_filter_options = AcademicCourse.objects.filter(id__in=filter_course_ids).order_by("name", "code")
    assigned_year_levels = list(
        filter_offerings_qs.exclude(year_level="")
        .order_by("year_level")
        .values_list("year_level", flat=True)
        .distinct()
    )
    year_level_filter_options = ["1", "2", "3", "4"]
    for year_level in assigned_year_levels:
        if year_level not in year_level_filter_options:
            year_level_filter_options.append(year_level)
    selected_course_id = (request.GET.get("course") or "").strip()
    selected_year_level = (request.GET.get("year_level") or "").strip()
    if selected_course_id and selected_course_id not in {str(course.id) for course in course_filter_options}:
        selected_course_id = ""
    if selected_year_level and selected_year_level not in year_level_filter_options:
        selected_year_level = ""

    context = _teacher_code_overview(
        request.user,
        period=selected_period,
        course_id=selected_course_id,
        year_level=selected_year_level,
    )
    context["selected_academic_year"] = selected_year
    context["selected_semester"] = selected_semester
    context["period_year_options"] = year_options
    context["period_semester_options"] = semester_options
    context["period_options"] = available_periods
    context["selected_period_id"] = str(selected_period.id) if selected_period else ""
    context["can_upload_students"] = bool(selected_period and selected_period.is_open)
    context["course_filter_options"] = course_filter_options
    context["year_level_filter_options"] = year_level_filter_options
    context["selected_course_id"] = selected_course_id
    context["selected_year_level"] = selected_year_level
    preview = request.session.get(STUDENT_IMPORT_PREVIEW_SESSION_KEY) or {}
    preview_offering_id = str(preview.get("offering_id") or "")
    if (
        preview
        and selected_period
        and str(preview.get("period_id") or "") == str(selected_period.id)
        and request.GET.get("preview_import") == preview_offering_id
        and CourseOffering.objects.filter(id=preview_offering_id, teacher=request.user).exists()
    ):
        context["student_import_preview"] = preview
    context["active"] = "codes"
    return render(request, "teacher/teacher_codes.html", context)


@login_required
@_measure_student_import_confirmation
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_import_students(request, offering_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    offering = get_object_or_404(
        CourseOffering.objects.select_related(
            "teacher",
            "course",
            "course__department",
            "course__department__college",
            "subject",
            "academic_year_ref",
            "semester_ref",
        ),
        id=offering_id,
        teacher=request.user,
    )
    period = _student_import_period_for_request(request, request.user)
    form = StudentEnrollmentUploadForm(request.POST or None, request.FILES or None)
    redirect_url = _student_import_redirect_url(period)

    if request.method != "POST":
        return redirect(redirect_url)

    if not period:
        messages.error(request, "Please select an evaluation period before importing students.")
        return redirect("teacher_codes")

    if not period.is_open:
        messages.error(request, "Student list uploads are only allowed for the active evaluation period.")
        return redirect(redirect_url)

    action = (request.POST.get("action") or "preview_students").strip()
    if action == "confirm_students":
        preview = request.session.get(STUDENT_IMPORT_PREVIEW_SESSION_KEY) or {}
        if (
            not preview
            or str(preview.get("offering_id") or "") != str(offering.id)
            or str(preview.get("period_id") or "") != str(period.id)
        ):
            messages.error(request, "Please preview a student list before confirming the import.")
            return redirect(redirect_url)

        created_accounts = 0
        created_enrollments = 0
        already_enrolled = 0
        skipped = 0
        queued_account_emails = 0
        email_errors = []
        account_emails_to_send = []
        async_account_email = getattr(settings, "STUDENT_ACCOUNT_EMAIL_ASYNC", False)
        performance_metrics = getattr(request, "_student_import_performance_metrics", None)

        transaction_started = time.perf_counter() if performance_metrics is not None else None
        with transaction.atomic():
            new_preview_rows = [
                row for row in preview.get("rows", [])
                if row.get("status") == "new"
            ]
            existing_emails, existing_usernames = _student_import_collision_lookup_sets(
                preview.get("rows", [])
            )
            student_role = None
            if new_preview_rows:
                student_role, _role_created = Role.objects.get_or_create(role_name="student")
            reserved_import_emails = set()
            for row in preview.get("rows", []):
                if row.get("status") == "error":
                    skipped += 1
                    continue
                provision_started = time.perf_counter() if performance_metrics is not None else None
                result = provision_student_account(
                    row.get("student_id"),
                    row.get("first_name"),
                    row.get("last_name"),
                    offering,
                    preferred_email=row.get("email"),
                    request=request,
                    send_email=async_account_email,
                    performance_metrics=performance_metrics,
                    existing_emails=existing_emails,
                    existing_usernames=existing_usernames,
                    reserved_import_emails=reserved_import_emails,
                    student_role=student_role,
                )
                if performance_metrics is not None:
                    performance_metrics["provision_seconds"] += time.perf_counter() - provision_started
                student = result["user"]
                if result.get("created"):
                    created_accounts += 1
                    if performance_metrics is not None:
                        performance_metrics["new_accounts"] += 1
                    if not async_account_email:
                        account_emails_to_send.append((student, result["temporary_password"]))
                elif performance_metrics is not None:
                    performance_metrics["existing_accounts"] += 1
                if result.get("email_queued"):
                    queued_account_emails += 1
                    if performance_metrics is not None:
                        performance_metrics["emails_queued"] += 1
                elif result.get("email_error"):
                    email_errors.append(f"{student.email}: {result['email_error']}")

                enrollment_started = time.perf_counter() if performance_metrics is not None else None
                _enrollment, enrollment_created = StudentEnrollment.objects.get_or_create(
                    student=student,
                    offering=offering,
                    period=period,
                )
                if performance_metrics is not None:
                    performance_metrics["enrollment_seconds"] += time.perf_counter() - enrollment_started
                if enrollment_created:
                    created_enrollments += 1
                    if performance_metrics is not None:
                        performance_metrics["created_enrollments"] += 1
                else:
                    already_enrolled += 1
        if performance_metrics is not None:
            performance_metrics["transaction_seconds"] += time.perf_counter() - transaction_started

        if account_emails_to_send:
            email_errors.extend(
                f"{email}: {error}"
                for email, error in send_student_account_emails(
                    account_emails_to_send,
                    request=request,
                    performance_metrics=performance_metrics,
                )
            )

        request.session.pop(STUDENT_IMPORT_PREVIEW_SESSION_KEY, None)
        messages.success(
            request,
            (
                f"Import complete: {created_accounts} account(s) created, "
                f"{created_enrollments} enrollment(s) added. "
                f"{queued_account_emails} account email(s) queued to send in the background."
            ),
        )
        if already_enrolled:
            messages.info(request, f"{already_enrolled} student(s) were already enrolled.")
        if skipped:
            messages.warning(request, f"{skipped} row(s) were skipped because of preview errors.")
        if email_errors:
            messages.warning(
                request,
                "Some account emails were not sent: "
                + " | ".join(email_errors[:3])
                + (" ..." if len(email_errors) > 3 else ""),
            )
        return redirect(redirect_url)

    if not form.is_valid():
        messages.error(request, "Please upload a valid CSV file.")
        return redirect(redirect_url)

    upload = form.cleaned_data["file"]
    data = upload.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(data))
    rows, errors = _build_student_import_preview(reader, offering, period)
    if not rows:
        messages.error(request, errors[0] if errors else "CSV file is empty.")
        return redirect(redirect_url)

    preview = {
        "offering_id": offering.id,
        "offering_code": offering.course_code,
        "offering_name": offering.course_name,
        "class_label": f"{offering.year_level or ''}{offering.section or ''}".strip() or "-",
        "period_id": period.id,
        "period_label": period.display_label,
        "rows": rows,
        "import_count": sum(1 for row in rows if row.get("status") != "error"),
        "error_count": sum(1 for row in rows if row.get("status") == "error"),
        "new_count": sum(1 for row in rows if row.get("status") == "new"),
        "existing_count": sum(1 for row in rows if row.get("status") == "existing"),
        "already_enrolled_count": sum(1 for row in rows if row.get("status") == "already_enrolled"),
    }
    request.session[STUDENT_IMPORT_PREVIEW_SESSION_KEY] = preview
    if errors:
        messages.warning(
            request,
            "Preview found issues: "
            + " | ".join(errors[:3])
            + (" ..." if len(errors) > 3 else ""),
        )
    return redirect(_student_import_redirect_url(period, offering.id))


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_generate_code(request, offering_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    messages.error(request, "Only admin/secretary can generate class codes.")
    return _redirect_to_next_or_default(request, "teacher_codes")


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_disable_code(request, code_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    messages.error(request, "Only admin/secretary can manage class codes.")
    return _redirect_to_next_or_default(request, "teacher_codes")
