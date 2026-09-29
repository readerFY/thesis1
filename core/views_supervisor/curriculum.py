from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.forms import AcademicCurriculumForm, SubjectCatalogForm
from core.models import (
    AcademicCourse,
    AcademicCurriculum,
    AcademicSubject,
    CourseOffering,
    EvaluationPeriod,
    EvaluationPeriodCurriculum,
    UserProfile,
)
from core.view_helpers.pagination import paginate as _paginate
from core.view_helpers.periods import semester_sort_value as _semester_sort_value
from core.view_helpers.periods import sort_periods as _sort_periods
from core.view_helpers.roles import role_of, role_required


def _form_error_summary(*args, **kwargs):
    from core.views import _form_error_summary as helper

    return helper(*args, **kwargs)


def _supervisor_type(*args, **kwargs):
    from core.views import _supervisor_type as helper

    return helper(*args, **kwargs)


def _year_level_sort_value(*args, **kwargs):
    from core.views import _year_level_sort_value as helper

    return helper(*args, **kwargs)


def _chairperson_curriculum_scope(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "chairperson":
        return None
    return profile.course


def _chairperson_curriculum_redirect_url(curriculum_id=None):
    url = reverse("supervisor_curriculum")
    if curriculum_id:
        return f"{url}?curriculum={curriculum_id}"
    return url


def _chairperson_curriculum_assignment_redirect_url(request_data=None):
    request_data = request_data or {}
    query_items = []
    for key in ("period", "year_level", "q"):
        value = (request_data.get(key) or "").strip()
        if value:
            query_items.append((key, value))
    url = reverse("supervisor_curriculum_assignment")
    if query_items:
        return f"{url}?{urlencode(query_items)}"
    return url


@login_required
@role_required("supervisor")
def supervisor_curriculum(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")

    q = (request.GET.get("q") or "").strip()
    curricula_qs = (
        AcademicCurriculum.objects.filter(course=course_scope)
        .select_related("course", "course__department", "course__department__college")
        .annotate(
            subjects_count=Count("subjects", distinct=True),
            offerings_count=Count("subjects__offerings", distinct=True),
        )
    )
    if q:
        curricula_qs = curricula_qs.filter(
            Q(curriculum_name__icontains=q)
            | Q(subjects__subject_code__icontains=q)
            | Q(subjects__subject_title__icontains=q)
            | Q(subjects__year_level__icontains=q)
            | Q(subjects__semester__icontains=q)
        )
    curricula = list(curricula_qs.order_by("curriculum_name").distinct())
    selected_curriculum_id = (request.GET.get("curriculum") or "").strip()
    selected_curriculum = None
    if selected_curriculum_id.isdigit():
        selected_curriculum = next(
            (curriculum for curriculum in curricula if curriculum.id == int(selected_curriculum_id)),
            None,
        )

    rows = []
    term_groups = []
    pagination = {}
    if selected_curriculum:
        subject_rows = list(
            AcademicSubject.objects.filter(curriculum=selected_curriculum)
            .select_related("curriculum", "course")
            .annotate(offerings_count=Count("offerings", distinct=True))
            .order_by("year_level", "semester", "subject_code", "subject_title")
        )
        rows = subject_rows
        grouped_rows = {}
        for row in rows:
            year_label = (row.year_level or "").strip() or "Unspecified Year"
            semester_label = (row.semester or "").strip() or "Unspecified Semester"
            key = (year_label, semester_label)
            group = grouped_rows.setdefault(
                key,
                {
                    "year_label": year_label,
                    "semester_label": semester_label,
                    "rows": [],
                },
            )
            group["rows"].append(row)
        term_groups = [
            grouped_rows[key]
            for key in sorted(
                grouped_rows.keys(),
                key=lambda item: (_year_level_sort_value(item[0]), _semester_sort_value(item[1])),
            )
        ]
    else:
        pagination = _paginate(request, curricula)
        curricula = pagination["rows"]

    back_to_list_url = reverse("supervisor_curriculum")
    if q:
        back_to_list_url = f"{back_to_list_url}?{urlencode({'q': q})}"

    all_curricula = (
        AcademicCurriculum.objects.filter(course=course_scope)
        .select_related("course")
        .annotate(subjects_count=Count("subjects", distinct=True))
        .order_by("curriculum_name")
    )

    return render(
        request,
        "supervisor/curriculum.html",
        {
            "active": "curriculum",
            "course_scope": course_scope,
            "curricula": curricula,
            "selected_curriculum": selected_curriculum,
            "rows": rows,
            "term_groups": term_groups,
            "q": q,
            "curriculum_form": AcademicCurriculumForm(course_scope=course_scope),
            "subject_form": SubjectCatalogForm(
                course_scope=course_scope,
                initial={"curriculum": selected_curriculum} if selected_curriculum else None,
            ),
            "all_curricula": all_curricula,
            "back_to_list_url": back_to_list_url,
            **pagination,
            "pagination_label": "subject" if selected_curriculum else "curriculum",
            "pagination_aria_label": "Chairperson curriculum subject pagination"
            if selected_curriculum
            else "Chairperson curriculum pagination",
        },
    )


@login_required
@role_required("supervisor")
def supervisor_curriculum_add(request):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    if request.method != "POST":
        return redirect("supervisor_curriculum")

    form = AcademicCurriculumForm(request.POST, course_scope=course_scope)
    if form.is_valid():
        curriculum = form.save(commit=False)
        curriculum.course = course_scope
        curriculum.save()
        messages.success(request, "Curriculum added.")
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))

    messages.error(request, "Unable to add curriculum: " + _form_error_summary(form))
    return redirect("supervisor_curriculum")


@login_required
@role_required("supervisor")
def supervisor_curriculum_edit(request, pk):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    curriculum = get_object_or_404(AcademicCurriculum, pk=pk, course=course_scope)
    if request.method != "POST":
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))

    form = AcademicCurriculumForm(request.POST, instance=curriculum, course_scope=course_scope)
    if form.is_valid():
        curriculum = form.save(commit=False)
        curriculum.course = course_scope
        curriculum.save()
        messages.success(request, "Curriculum updated.")
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))

    messages.error(request, "Unable to update curriculum: " + _form_error_summary(form))
    return redirect(_chairperson_curriculum_redirect_url(curriculum.id))


@login_required
@role_required("supervisor")
def supervisor_curriculum_delete(request, pk):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    curriculum = get_object_or_404(AcademicCurriculum, pk=pk, course=course_scope)
    if request.method != "POST":
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))

    if curriculum.subjects.exists():
        messages.error(request, "Cannot delete this curriculum because it still has subjects.")
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))
    curriculum.delete()
    messages.success(request, "Curriculum deleted.")
    return redirect("supervisor_curriculum")


@login_required
@role_required("supervisor")
def supervisor_curriculum_subject_add(request):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    if request.method != "POST":
        return redirect("supervisor_curriculum")

    form = SubjectCatalogForm(request.POST, course_scope=course_scope)
    if form.is_valid():
        subject = form.save(commit=False)
        subject.course = subject.curriculum.course
        subject.save()
        messages.success(request, "Curriculum subject added.")
        return redirect(_chairperson_curriculum_redirect_url(subject.curriculum_id))

    curriculum_id = (request.POST.get("curriculum") or "").strip()
    messages.error(request, "Unable to add subject: " + _form_error_summary(form))
    return redirect(_chairperson_curriculum_redirect_url(curriculum_id if curriculum_id.isdigit() else None))


@login_required
@role_required("supervisor")
def supervisor_curriculum_subject_edit(request, pk):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    subject = get_object_or_404(AcademicSubject.objects.select_related("curriculum"), pk=pk, curriculum__course=course_scope)
    if request.method != "POST":
        return redirect(_chairperson_curriculum_redirect_url(subject.curriculum_id))

    form = SubjectCatalogForm(request.POST, instance=subject, course_scope=course_scope)
    if form.is_valid():
        subject = form.save(commit=False)
        subject.course = subject.curriculum.course
        subject.save()
        messages.success(request, "Curriculum subject updated.")
        return redirect(_chairperson_curriculum_redirect_url(subject.curriculum_id))

    messages.error(request, "Unable to update subject: " + _form_error_summary(form))
    return redirect(_chairperson_curriculum_redirect_url(subject.curriculum_id))


@login_required
@role_required("supervisor")
def supervisor_curriculum_subject_delete(request, pk):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    subject = get_object_or_404(AcademicSubject.objects.select_related("curriculum"), pk=pk, curriculum__course=course_scope)
    curriculum_id = subject.curriculum_id
    if request.method != "POST":
        return redirect(_chairperson_curriculum_redirect_url(curriculum_id))

    if CourseOffering.objects.filter(subject=subject).exists():
        messages.error(request, "Cannot delete this subject because it is already used in course offerings.")
        return redirect(_chairperson_curriculum_redirect_url(curriculum_id))
    subject.delete()
    messages.success(request, "Curriculum subject deleted.")
    return redirect(_chairperson_curriculum_redirect_url(curriculum_id))


@login_required
@role_required("supervisor")
def supervisor_curriculum_assignment(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum assignment.")
        return redirect("supervisor_dashboard")

    period_options = _sort_periods(
        EvaluationPeriod.objects.select_related("academic_year_ref", "semester_ref").all()
    )
    request_data = request.POST if request.method == "POST" else request.GET
    selected_period_id = (request_data.get("period") or "").strip()
    if not selected_period_id.isdigit():
        selected_period_id = ""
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

    course = (
        AcademicCourse.objects.select_related("department", "department__college")
        .filter(id=course_scope.id)
        .first()
    )
    curricula = list(AcademicCurriculum.objects.filter(course=course).order_by("curriculum_name"))
    valid_curricula = {str(curriculum.id): curriculum for curriculum in curricula}

    if request.method == "POST":
        if not selected_period:
            messages.error(request, "Select an evaluation period before saving curriculum assignments.")
            return redirect("supervisor_curriculum_assignment")

        year_choices_to_save = [
            (year_level, label)
            for year_level, label in EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES
            if not year_level_filter or year_level == year_level_filter
        ]
        saved_count = 0
        removed_count = 0
        with transaction.atomic():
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
                    return redirect(_chairperson_curriculum_assignment_redirect_url(request_data))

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
        return redirect(_chairperson_curriculum_assignment_redirect_url(request_data))

    mappings = list(
        EvaluationPeriodCurriculum.objects.select_related("curriculum").filter(
            period=selected_period,
            course=course,
        )
        if selected_period
        else []
    )
    mappings_by_year = {}
    for mapping in mappings:
        mappings_by_year.setdefault(mapping.year_level, []).append(mapping)

    assignment_rows = []
    if curricula:
        for year_level, year_label in EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES:
            if year_level_filter and year_level != year_level_filter:
                continue
            if q and q.lower() not in f"{course.code or ''} {course.name} {year_label}".lower():
                continue
            row_mappings = mappings_by_year.get(year_level, [])
            curriculum_ids = {mapping.curriculum_id for mapping in row_mappings if mapping.is_active}
            selected_curriculum_id = str(next(iter(curriculum_ids))) if len(curriculum_ids) == 1 else ""
            assignment_rows.append(
                {
                    "course": course,
                    "year_level": year_level,
                    "year_label": year_label,
                    "curricula": curricula,
                    "field_name": f"curriculum_{course.id}_{year_level}",
                    "selected_curriculum_id": selected_curriculum_id,
                }
            )

    return render(
        request,
        "supervisor/curriculum_assignment.html",
        {
            "active": "curriculum_assignment",
            "period_options": period_options,
            "selected_period": selected_period,
            "selected_period_id": selected_period_id,
            "course_scope": course,
            "year_level_options": EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES,
            "year_level_filter": year_level_filter,
            "q": q,
            "assignment_rows": assignment_rows,
        },
    )
