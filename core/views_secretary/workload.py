import csv
import io
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model

from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse

from core.forms import FacultyWorkloadUploadForm
from core.models import AcademicCourse, AcademicSubject, CourseOffering, EvaluationPeriod
from core.view_helpers.periods import (
    period_filter_options as _period_filter_options,
    select_period_from_list as _select_period_from_list,
    sort_periods as _sort_periods,
)
from core.view_helpers.roles import is_secretary_role as _is_secretary_role


User = get_user_model()


def _admin_actor_college(*args, **kwargs):
    from core.views import _admin_actor_college as helper

    return helper(*args, **kwargs)


def _admin_template_for_request(*args, **kwargs):
    from core.views import _admin_template_for_request as helper

    return helper(*args, **kwargs)


def _filter_offerings_to_period_term(*args, **kwargs):
    from core.views import _filter_offerings_to_period_term as helper

    return helper(*args, **kwargs)


def _person_display_name(*args, **kwargs):
    from core.views import _person_display_name as helper

    return helper(*args, **kwargs)


def _admin_workload_teachers_qs(admin_user):
    actor_college = _admin_actor_college(admin_user)
    if actor_college is None:
        return User.objects.none()

    teaching_ids = CourseOffering.objects.filter(
        course__department__college=actor_college,
    ).values_list("teacher_id", flat=True)
    return (
        User.objects.filter(
            Q(role_assignments__role__role_name__in=("teacher", "supervisor"))
            & (Q(userprofile__college=actor_college) | Q(id__in=teaching_ids))
        )
        .select_related("userprofile", "userprofile__college", "userprofile__department", "userprofile__course")
        .distinct()
        .order_by("last_name", "first_name", "username")
    )


def _normalize_workload_header(value):
    return re.sub(r"[^a-z0-9]+", "_", (value or "").strip().lower()).strip("_")


def _workload_cell(row, *names):
    for name in names:
        value = (row.get(name) or "").strip()
        if value:
            return value
    return ""


def _parse_faculty_workload_csv(file_obj):
    raw = file_obj.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return [], ["CSV file is empty or missing a header row."]

    normalized_fields = [_normalize_workload_header(field) for field in reader.fieldnames]
    required = {"subject_code", "course", "year_level", "section"}
    missing = sorted(required - set(normalized_fields))
    if missing:
        return [], [f"Missing required column(s): {', '.join(missing)}."]

    rows = []
    errors = []
    for line_number, raw_row in enumerate(reader, start=2):
        row = {
            _normalize_workload_header(key): (value or "").strip()
            for key, value in raw_row.items()
            if key is not None
        }
        if not any(row.values()):
            continue
        subject_code = _workload_cell(row, "subject_code", "subject")
        course_value = _workload_cell(row, "course", "program", "course_program")
        year_level = _workload_cell(row, "year_level", "year")
        section = _workload_cell(row, "section", "class_section").upper()
        if not subject_code:
            errors.append(f"Line {line_number}: subject_code is required.")
        if not course_value:
            errors.append(f"Line {line_number}: course is required.")
        if not year_level:
            errors.append(f"Line {line_number}: year_level is required.")
        if not section:
            errors.append(f"Line {line_number}: section is required.")
        if year_level and year_level not in {"1", "2", "3", "4"}:
            errors.append(f"Line {line_number}: year_level must be 1, 2, 3, or 4.")
        if len(section) > 50:
            errors.append(f"Line {line_number}: section must be 50 characters or fewer.")
        rows.append(
            {
                "line_number": line_number,
                "subject_code": subject_code,
                "course": course_value,
                "year_level": year_level,
                "section": section,
            }
        )

    if not rows:
        errors.append("CSV file has no workload rows.")
    return rows, errors


def _resolve_workload_course(course_value, actor_college):
    course_value = (course_value or "").strip()
    qs = AcademicCourse.objects.select_related("department__college").filter(
        department__college=actor_college,
    )
    return qs.filter(Q(name__iexact=course_value) | Q(code__iexact=course_value))


def _resolve_workload_subject(subject_code, course):
    return AcademicSubject.objects.select_related("course", "curriculum").filter(
        subject_code__iexact=(subject_code or "").strip(),
        course=course,
    )


def _import_faculty_workload_for_period(file_obj, selected_teacher, period, actor_college):
    parsed_rows, import_errors = _parse_faculty_workload_csv(file_obj)
    validated_rows = []
    preview_rows = []
    seen_keys = set()

    for row in parsed_rows:
        course_matches = _resolve_workload_course(row["course"], actor_college)
        course_count = course_matches.count()
        if course_count != 1:
            if course_count == 0:
                import_errors.append(
                    f"Line {row['line_number']}: course/program '{row['course']}' was not found in {actor_college.name}."
                )
            else:
                import_errors.append(
                    f"Line {row['line_number']}: course/program '{row['course']}' matched more than one course."
                )
            continue
        course = course_matches.first()

        subject_matches = _resolve_workload_subject(row["subject_code"], course)
        subject_count = subject_matches.count()
        if subject_count != 1:
            if subject_count == 0:
                import_errors.append(
                    f"Line {row['line_number']}: subject code '{row['subject_code']}' was not found under {course.name}."
                )
            else:
                import_errors.append(
                    f"Line {row['line_number']}: subject code '{row['subject_code']}' matched more than one subject under {course.name}."
                )
            continue
        subject = subject_matches.first()

        key = (
            subject.id,
            course.id,
            selected_teacher.id,
            row["year_level"],
            row["section"],
            period.academic_year,
            period.semester,
        )
        if key in seen_keys:
            import_errors.append(
                f"Line {row['line_number']}: duplicate row for {row['subject_code']}, {course.name}, Year {row['year_level']}, Section {row['section']}."
            )
            continue
        seen_keys.add(key)
        validated_rows.append({**row, "course_obj": course, "subject_obj": subject})
        preview_rows.append(
            {
                "subject": f"{subject.subject_code} - {subject.subject_title}",
                "course": str(course),
                "year_level": row["year_level"],
                "section": row["section"],
            }
        )

    if import_errors:
        return 0, 0, import_errors, preview_rows

    created_count = 0
    updated_count = 0
    with transaction.atomic():
        for row in validated_rows:
            offering, created = CourseOffering.objects.get_or_create(
                subject=row["subject_obj"],
                course=row["course_obj"],
                teacher=selected_teacher,
                year_level=row["year_level"],
                section=row["section"],
                academic_year_ref=period.academic_year_ref,
                semester_ref=period.semester_ref,
            )
            if created:
                created_count += 1

    return created_count, updated_count, [], preview_rows


def _admin_workload_rows_for_teacher(selected_teacher, period, actor_college):
    if not selected_teacher or not period:
        return CourseOffering.objects.none()
    return (
        _filter_offerings_to_period_term(
            CourseOffering.objects.select_related(
                "subject",
                "course",
                "course__department",
                "course__department__college",
                "academic_year_ref",
                "semester_ref",
            ).filter(teacher=selected_teacher),
            period,
        )
        .filter(course__department__college=actor_college)
        .order_by("course__name", "year_level", "section", "subject__subject_code")
    )


@login_required
def faculty_workload(request, teacher_id=None):
    if not _is_secretary_role(request.user):
        return redirect("home")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("admin_dashboard")

    period_options = _sort_periods(EvaluationPeriod.objects.select_related("academic_year_ref", "semester_ref").all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    teachers = list(_admin_workload_teachers_qs(request.user))
    teacher_lookup = {teacher.id: teacher for teacher in teachers}
    selected_teacher = teacher_lookup.get(teacher_id) if teacher_id else None

    if teacher_id and selected_teacher is None:
        messages.error(request, "This faculty member is outside your admin workload scope.")
        return redirect("faculty_workload")

    form = FacultyWorkloadUploadForm(request.POST or None, request.FILES or None)
    import_errors = []
    preview_rows = []

    if request.method == "POST":
        if not selected_teacher:
            messages.error(request, "Select a faculty member before uploading a workload file.")
            return redirect("faculty_workload")
        if not period:
            messages.error(request, "Select an evaluation period before uploading a workload file.")
            return redirect("faculty_workload_detail", teacher_id=selected_teacher.id)
        if form.is_valid():
            parsed_rows, import_errors = _parse_faculty_workload_csv(form.cleaned_data["file"])
            validated_rows = []
            seen_keys = set()
            for row in parsed_rows:
                course_matches = _resolve_workload_course(row["course"], actor_college)
                course_count = course_matches.count()
                if course_count != 1:
                    if course_count == 0:
                        import_errors.append(
                            f"Line {row['line_number']}: course/program '{row['course']}' was not found in {actor_college.name}."
                        )
                    else:
                        import_errors.append(
                            f"Line {row['line_number']}: course/program '{row['course']}' matched more than one course."
                        )
                    continue
                course = course_matches.first()

                subject_matches = _resolve_workload_subject(row["subject_code"], course)
                subject_count = subject_matches.count()
                if subject_count != 1:
                    if subject_count == 0:
                        import_errors.append(
                            f"Line {row['line_number']}: subject code '{row['subject_code']}' was not found under {course.name}."
                        )
                    else:
                        import_errors.append(
                            f"Line {row['line_number']}: subject code '{row['subject_code']}' matched more than one subject under {course.name}."
                        )
                    continue
                subject = subject_matches.first()

                key = (
                    subject.id,
                    course.id,
                    selected_teacher.id,
                    row["year_level"],
                    row["section"],
                    period.academic_year,
                    period.semester,
                )
                if key in seen_keys:
                    import_errors.append(
                        f"Line {row['line_number']}: duplicate row for {row['subject_code']}, {course.name}, Year {row['year_level']}, Section {row['section']}."
                    )
                    continue
                seen_keys.add(key)
                validated_rows.append(
                    {
                        **row,
                        "course_obj": course,
                        "subject_obj": subject,
                    }
                )
                preview_rows.append(
                    {
                        "subject": f"{subject.subject_code} - {subject.subject_title}",
                        "course": str(course),
                        "year_level": row["year_level"],
                        "section": row["section"],
                    }
                )

            if import_errors:
                messages.error(request, "Workload upload was not completed. Please fix the listed row error(s).")
            else:
                created_count = 0
                updated_count = 0
                with transaction.atomic():
                    for row in validated_rows:
                        offering, created = CourseOffering.objects.get_or_create(
                            subject=row["subject_obj"],
                            course=row["course_obj"],
                            teacher=selected_teacher,
                            year_level=row["year_level"],
                            section=row["section"],
                            academic_year_ref=period.academic_year_ref,
                            semester_ref=period.semester_ref,
                        )
                        if created:
                            created_count += 1
                if created_count == 0 and updated_count == 0:
                    messages.warning(
                        request,
                        f"No new workload was uploaded for {_person_display_name(selected_teacher)}. The uploaded assignments already exist for this period.",
                    )
                else:
                    messages.success(
                        request,
                        f"Workload uploaded for {_person_display_name(selected_teacher)}: {created_count} added, {updated_count} updated.",
                    )
                return redirect(f"{reverse('faculty_workload_detail', args=[selected_teacher.id])}?period={period.id}")
        else:
            import_errors = [
                str(error)
                for field_errors in form.errors.values()
                for error in field_errors
            ]

    workload_qs = CourseOffering.objects.none()
    if selected_teacher and period:
        workload_qs = (
            _filter_offerings_to_period_term(
                CourseOffering.objects.select_related(
                    "subject",
                    "course",
                    "course__department",
                    "course__department__college",
                    "academic_year_ref",
                    "semester_ref",
                ).filter(teacher=selected_teacher),
                period,
            )
            .filter(course__department__college=actor_college)
            .order_by("course__name", "year_level", "section", "subject__subject_code")
        )

    return render(
        request,
        _admin_template_for_request(request, "faculty_workload.html"),
        {
            "active": "workload",
            "actor_college": actor_college,
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "teachers": teachers,
            "selected_teacher": selected_teacher,
            "workload_rows": list(workload_qs),
            "form": form,
            "import_errors": import_errors,
            "preview_rows": preview_rows,
        },
    )
