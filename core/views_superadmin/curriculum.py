from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse

from ..models import (
    AcademicCollege,
    AcademicCourse,
    AcademicCurriculum,
    EvaluationPeriod,
    EvaluationPeriodCurriculum,
)
from ..view_helpers.periods import sort_periods as _sort_periods
from ..view_helpers.roles import role_of


@login_required
def curriculum_assignment_list(request):
    if role_of(request.user) != "superadmin":
        return redirect("home")

    period_options = _sort_periods(
        EvaluationPeriod.objects.select_related("academic_year_ref", "semester_ref").all()
    )
    request_data = request.POST if request.method == "POST" else request.GET
    selected_period_id = (request_data.get("period") or "").strip()
    if not selected_period_id.isdigit():
        selected_period_id = ""
    college_filter = (request_data.get("college") or "").strip()
    course_filter = (request_data.get("course") or "").strip()
    year_level_filter = (request_data.get("year_level") or "").strip()
    q = (request_data.get("q") or "").strip()

    selected_period = None
    if selected_period_id:
        selected_period = next(
            (period for period in period_options if period.id == int(selected_period_id)),
            None,
        )
    if not selected_period and period_options:
        selected_period = next((period for period in period_options if period.is_open), None) or period_options[0]
        selected_period_id = str(selected_period.id)

    college_options = list(AcademicCollege.objects.all().order_by("name"))
    course_options_qs = AcademicCourse.objects.select_related("department", "department__college").order_by(
        "department__college__name",
        "department__name",
        "name",
    )
    if college_filter.isdigit():
        course_options_qs = course_options_qs.filter(department__college_id=int(college_filter))
    course_options = list(course_options_qs)

    courses_qs = AcademicCourse.objects.select_related("department", "department__college").order_by(
            "department__college__name",
            "department__name",
            "name",
    )
    if college_filter.isdigit():
        courses_qs = courses_qs.filter(department__college_id=int(college_filter))
    if course_filter.isdigit():
        courses_qs = courses_qs.filter(id=int(course_filter))
    if q:
        courses_qs = courses_qs.filter(
            Q(code__icontains=q)
            | Q(name__icontains=q)
            | Q(department__name__icontains=q)
            | Q(department__college__name__icontains=q)
        )
    courses = list(courses_qs)
    curricula_by_course = {}
    curricula = list(
        AcademicCurriculum.objects.select_related("course").order_by(
            "course__department__college__name",
            "course__department__name",
            "course__name",
            "curriculum_name",
        )
    )
    for curriculum in curricula:
        curricula_by_course.setdefault(curriculum.course_id, []).append(curriculum)

    if request.method == "POST":
        if not selected_period:
            messages.error(request, "Select an evaluation period before saving curriculum assignments.")
            return redirect("curriculum_assignment_list")
        filter_query_items = [("period", selected_period.id)]
        if college_filter:
            filter_query_items.append(("college", college_filter))
        if course_filter:
            filter_query_items.append(("course", course_filter))
        if year_level_filter:
            filter_query_items.append(("year_level", year_level_filter))
        if q:
            filter_query_items.append(("q", q))
        filter_query = urlencode(filter_query_items)

        valid_curricula_by_course = {
            course.id: {str(curriculum.id): curriculum for curriculum in curricula_by_course.get(course.id, [])}
            for course in courses
        }
        year_choices_to_save = [
            (year_level, label)
            for year_level, label in EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES
            if not year_level_filter or year_level == year_level_filter
        ]
        saved_count = 0
        removed_count = 0
        with transaction.atomic():
            for course in courses:
                valid_curricula = valid_curricula_by_course.get(course.id, {})
                for year_level, _label in year_choices_to_save:
                    field_name = f"curriculum_{course.id}_{year_level}"
                    curriculum_id = (request.POST.get(field_name) or "").strip()
                    existing_qs = EvaluationPeriodCurriculum.objects.filter(
                        period=selected_period,
                        course=course,
                        year_level=year_level,
                    )

                    if not curriculum_id:
                        removed_count += existing_qs.count()
                        existing_qs.delete()
                        continue

                    curriculum = valid_curricula.get(curriculum_id)
                    if not curriculum:
                        messages.error(
                            request,
                            f"Select a valid curriculum for {course.name} Year {year_level}, or leave it blank.",
                        )
                        return redirect(f"{reverse('curriculum_assignment_list')}?{filter_query}")

                    EvaluationPeriodCurriculum.objects.update_or_create(
                        period=selected_period,
                        course=course,
                        year_level=year_level,
                        defaults={
                            "curriculum": curriculum,
                            "is_active": True,
                        },
                    )
                    saved_count += 1

        if saved_count or removed_count:
            messages.success(
                request,
                f"Curriculum assignments updated for {selected_period.display_label}. Saved: {saved_count}, removed: {removed_count}.",
            )
        else:
            messages.info(request, "No curriculum assignment changes were made.")
        return redirect(f"{reverse('curriculum_assignment_list')}?{filter_query}")

    mappings = list(
        EvaluationPeriodCurriculum.objects.select_related(
            "period",
            "period__academic_year_ref",
            "period__semester_ref",
            "course",
            "course__department",
            "course__department__college",
            "curriculum",
        )
        .filter(period=selected_period)
        if selected_period
        else []
    )
    mappings_by_course_year = {}
    for mapping in mappings:
        mappings_by_course_year.setdefault((mapping.course_id, mapping.year_level), []).append(mapping)

    assignment_rows = []
    for course in courses:
        course_curricula = curricula_by_course.get(course.id, [])
        if not course_curricula:
            continue
        for year_level, year_label in EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES:
            if year_level_filter and year_level != year_level_filter:
                continue
            row_mappings = mappings_by_course_year.get((course.id, year_level), [])
            curriculum_ids = {mapping.curriculum_id for mapping in row_mappings if mapping.is_active}
            selected_curriculum_id = str(next(iter(curriculum_ids))) if len(curriculum_ids) == 1 else ""
            assignment_rows.append(
                {
                    "course": course,
                    "year_level": year_level,
                    "year_label": year_label,
                    "curricula": course_curricula,
                    "field_name": f"curriculum_{course.id}_{year_level}",
                    "selected_curriculum_id": selected_curriculum_id,
                }
            )

    return render(
        request,
        "superadmin/curriculum_assignment_list.html",
        {
            "active": "curriculum_assignment",
            "period_options": period_options,
            "selected_period": selected_period,
            "selected_period_id": selected_period_id,
            "college_options": college_options,
            "course_options": course_options,
            "year_level_options": EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES,
            "college_filter": college_filter,
            "course_filter": course_filter,
            "year_level_filter": year_level_filter,
            "q": q,
            "courses": courses,
            "assignment_rows": assignment_rows,
        },
    )
