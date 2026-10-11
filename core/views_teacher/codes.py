import csv
import io
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.forms import StudentEnrollmentUploadForm
from core.models import (
    AcademicCourse,
    CourseOffering,
    StudentEnrollment,
    UserProfile,
    primary_role_for_user,
    user_has_role,
)
from core.student_accounts import generate_bisu_email, parse_ismis_name, provision_student_account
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


STUDENT_IMPORT_PREVIEW_SESSION_KEY = "teacher_student_import_preview"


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
    existing_emails = {
        (email or "").strip().lower()
        for email in User.objects.exclude(email="").values_list("email", flat=True)
    }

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
                if not user_has_role(student, "student") and primary_role_for_user(student) != "student":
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
                    existing_emails=existing_emails,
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
        email_errors = []

        with transaction.atomic():
            for row in preview.get("rows", []):
                if row.get("status") == "error":
                    skipped += 1
                    continue
                result = provision_student_account(
                    row.get("student_id"),
                    row.get("first_name"),
                    row.get("last_name"),
                    offering,
                    preferred_email=row.get("email"),
                    request=request,
                )
                student = result["user"]
                if result.get("created"):
                    created_accounts += 1
                if result.get("email_error"):
                    email_errors.append(f"{student.email}: {result['email_error']}")

                _enrollment, enrollment_created = StudentEnrollment.objects.get_or_create(
                    student=student,
                    offering=offering,
                    period=period,
                )
                if enrollment_created:
                    created_enrollments += 1
                else:
                    already_enrolled += 1

        request.session.pop(STUDENT_IMPORT_PREVIEW_SESSION_KEY, None)
        messages.success(
            request,
            (
                f"Import complete: {created_accounts} account(s) created, "
                f"{created_enrollments} enrollment(s) added."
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
