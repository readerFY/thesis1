import csv
import io
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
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
    redirect_url = (
        f"{reverse('teacher_codes')}?{urlencode({'period': period.id})}"
        if period
        else reverse("teacher_codes")
    )

    if request.method != "POST":
        return redirect(redirect_url)

    if not period:
        messages.error(request, "Please select an evaluation period before importing students.")
        return redirect("teacher_codes")

    if not period.is_open:
        messages.error(request, "Student list uploads are only allowed for the active evaluation period.")
        return redirect(redirect_url)

    if not form.is_valid():
        messages.error(request, "Please upload a valid CSV file.")
        return redirect(redirect_url)

    upload = form.cleaned_data["file"]
    data = upload.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(data))

    created_enrollments = 0
    skipped = 0
    errors = []

    with transaction.atomic():
        fieldnames = {
            (str(fieldname).strip().lower() if fieldname is not None else "")
            for fieldname in (reader.fieldnames or [])
        }
        accepted_student_id_columns = {"student_id", "student no", "student_no", "student_number"}
        if not fieldnames.intersection(accepted_student_id_columns):
            messages.error(request, "CSV must include a student_id column.")
            return redirect(redirect_url)

        for row_index, raw_row in enumerate(reader, start=2):
            row = {
                (str(key).strip().lower() if key is not None else ""): (
                    str(value).strip() if value is not None else ""
                )
                for key, value in raw_row.items()
            }
            student_id = _csv_row_value(row, "student_id", "student no", "student_no", "student_number")

            if not student_id:
                skipped += 1
                errors.append(f"Line {row_index}: missing student_id.")
                continue

            profile = (
                UserProfile.objects.filter(student_id__iexact=student_id)
                .select_related("user")
                .first()
            )
            if not profile:
                skipped += 1
                errors.append(f"Line {row_index}: student_id '{student_id}' was not found.")
                continue

            student = profile.user
            if not user_has_role(student, "student") and primary_role_for_user(student) != "student":
                skipped += 1
                errors.append(f"Line {row_index}: student_id '{student_id}' is not a student account.")
                continue

            _enrollment, enrollment_created = StudentEnrollment.objects.get_or_create(
                student=student,
                offering=offering,
                period=period,
            )
            if enrollment_created:
                created_enrollments += 1

    if errors:
        messages.warning(
            request,
            "Some rows were skipped: "
            + " | ".join(errors[:3])
            + (" ..." if len(errors) > 3 else ""),
        )
    if created_enrollments:
        messages.success(request, f"Successfully added {created_enrollments} student(s).")
    elif not errors:
        messages.info(request, "No new students were added.")
    return redirect(redirect_url)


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
