from urllib.parse import parse_qs, urlencode, urlparse

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model

from django.db import IntegrityError
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.forms import CourseOfferingForm, FacultyWorkloadUploadForm
from core.models import (
    AcademicCourse,
    AcademicCurriculum,
    AcademicSubject,
    CourseOffering,
    EvaluationCode,
    EvaluationPeriod,
    EvaluationPeriodCurriculum,
    Feedback,
    StudentEnrollment,
)
from core.view_helpers.periods import semester_sort_value as _semester_sort_value
from core.view_helpers.periods import sort_periods as _sort_periods
from core.view_helpers.roles import is_secretary_role as _is_secretary_role
from core.views_secretary.workload import (
    _admin_workload_rows_for_teacher,
    _admin_workload_teachers_qs,
    _import_faculty_workload_for_period,
)


User = get_user_model()


def _academic_year_sort_value(*args, **kwargs):
    from core.views import _academic_year_sort_value as helper

    return helper(*args, **kwargs)


def _admin_actor_college(*args, **kwargs):
    from core.views import _admin_actor_college as helper

    return helper(*args, **kwargs)


def _admin_template_for_request(*args, **kwargs):
    from core.views import _admin_template_for_request as helper

    return helper(*args, **kwargs)


def _filter_offerings_to_period_term(*args, **kwargs):
    from core.views import _filter_offerings_to_period_term as helper

    return helper(*args, **kwargs)


def _offering_belongs_to_college(*args, **kwargs):
    from core.views import _offering_belongs_to_college as helper

    return helper(*args, **kwargs)


def _person_display_name(*args, **kwargs):
    from core.views import _person_display_name as helper

    return helper(*args, **kwargs)


def _redirect_to_next_or_default(*args, **kwargs):
    from core.views import _redirect_to_next_or_default as helper

    return helper(*args, **kwargs)


def _subject_semester_q(*args, **kwargs):
    from core.views import _subject_semester_q as helper

    return helper(*args, **kwargs)


def _teacher_assignment_option_label(*args, **kwargs):
    from core.views import _teacher_assignment_option_label as helper

    return helper(*args, **kwargs)


def _year_level_sort_value(*args, **kwargs):
    from core.views import _year_level_sort_value as helper

    return helper(*args, **kwargs)


@login_required
def course_offering_list(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("admin_dashboard")
    q = ((request.POST.get("q") if request.method == "POST" else request.GET.get("q")) or "").strip()
    selected_course_id = (
        (request.POST.get("course_filter") if request.method == "POST" else request.GET.get("course")) or ""
    ).strip()
    period_options = _sort_periods(EvaluationPeriod.objects.select_related("academic_year_ref", "semester_ref").all())
    selected_period_id = (
        (request.POST.get("period") if request.method == "POST" else request.GET.get("period")) or ""
    ).strip()
    open_period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
    selected_period = None
    if selected_period_id.isdigit():
        selected_period = EvaluationPeriod.objects.filter(id=int(selected_period_id)).first()
    if not selected_period:
        selected_period = open_period or (period_options[0] if period_options else None)
    academic_year_filter = (getattr(selected_period, "academic_year", "") or "").strip()
    semester_filter = (getattr(selected_period, "semester", "") or "").strip()

    offerings_scope = CourseOffering.objects.select_related(
        "course",
        "course__department",
        "course__department__college",
    )
    if actor_college:
        offerings_scope = offerings_scope.filter(course__department__college=actor_college)

    course_options = list(
        AcademicCourse.objects.select_related("department", "department__college")
        .filter(department__college=actor_college)
        .order_by("name", "code")
    )
    selected_course = None
    if selected_course_id.isdigit():
        selected_course = next((course for course in course_options if course.id == int(selected_course_id)), None)
    if not selected_course and course_options:
        selected_course = course_options[0]
        selected_course_id = str(selected_course.id)
    elif not selected_course:
        selected_course_id = ""

    workload_teachers = list(_admin_workload_teachers_qs(request.user))
    for teacher in workload_teachers:
        teacher.assignment_option_label = _teacher_assignment_option_label(teacher)
    workload_teacher_lookup = {teacher.id: teacher for teacher in workload_teachers}
    selected_workload_teacher_id = (
        (request.POST.get("workload_teacher") if request.method == "POST" else request.GET.get("workload_teacher")) or ""
    ).strip()
    selected_workload_teacher = None
    if selected_workload_teacher_id.isdigit():
        selected_workload_teacher = workload_teacher_lookup.get(int(selected_workload_teacher_id))

    faculty_matches = []
    if q:
        q_lower = q.lower()
        faculty_matches = [
            teacher
            for teacher in workload_teachers
            if q_lower
            in " ".join(
                [
                    teacher.get_full_name(),
                    teacher.username,
                    teacher.email,
                    getattr(getattr(teacher, "userprofile", None), "faculty_id", "") or "",
                    getattr(getattr(getattr(teacher, "userprofile", None), "course", None), "name", "") or "",
                ]
            ).lower()
        ]
        if selected_workload_teacher is None and len(faculty_matches) == 1:
            selected_workload_teacher = faculty_matches[0]

    workload_upload_form = FacultyWorkloadUploadForm()
    import_errors = []

    if request.method == "POST" and request.POST.get("workload_upload") == "1":
        workload_upload_form = FacultyWorkloadUploadForm(request.POST, request.FILES)
        if selected_workload_teacher is None:
            messages.error(request, "Select a faculty member before uploading a workload file.")
        elif not selected_period:
            messages.error(request, "Select an evaluation period before uploading a workload file.")
        elif not selected_period.is_open:
            messages.error(request, "Workload upload is unavailable because this evaluation period is closed.")
        elif workload_upload_form.is_valid():
            created_count, updated_count, import_errors, _preview_rows = _import_faculty_workload_for_period(
                workload_upload_form.cleaned_data["file"],
                selected_workload_teacher,
                selected_period,
                actor_college,
            )
            if import_errors:
                messages.error(request, "Workload upload was not completed. Please fix the listed row error(s).")
            else:
                if created_count == 0 and updated_count == 0:
                    messages.warning(
                        request,
                        f"No new workload was uploaded for {_person_display_name(selected_workload_teacher)}. The uploaded assignments already exist for this period.",
                    )
                else:
                    messages.success(
                        request,
                        f"Workload uploaded for {_person_display_name(selected_workload_teacher)}: {created_count} added, {updated_count} updated.",
                    )
                redirect_params = {
                    "period": selected_period.id,
                    "q": q or selected_workload_teacher.get_full_name() or selected_workload_teacher.username,
                    "workload_teacher": selected_workload_teacher.id,
                }
                if selected_course_id:
                    redirect_params["course"] = selected_course_id
                return redirect(f"{reverse('course_offering_list')}?{urlencode(redirect_params)}")
        else:
            import_errors = [
                str(error)
                for field_errors in workload_upload_form.errors.values()
                for error in field_errors
            ]

    academic_year_options = sorted(
        {
            (period.academic_year or "").strip()
            for period in period_options
            if (period.academic_year or "").strip()
        },
        key=_academic_year_sort_value,
        reverse=True,
    )

    mapped_curriculum_ids = set()
    mapped_year_levels_by_curriculum = {}
    if selected_period:
        mapping_qs = EvaluationPeriodCurriculum.objects.filter(
            period=selected_period,
            is_active=True,
            course__department__college=actor_college,
        ).select_related("curriculum", "course")
        if selected_course:
            mapping_qs = mapping_qs.filter(course=selected_course)
        for mapping in mapping_qs:
            mapped_curriculum_ids.add(mapping.curriculum_id)
            mapped_year_levels_by_curriculum.setdefault(mapping.curriculum_id, set()).add(mapping.year_level)

    rows = []
    term_groups = []
    if selected_period and mapped_curriculum_ids:
        subjects_qs = AcademicSubject.objects.select_related(
            "curriculum",
            "course",
            "course__department",
            "course__department__college",
        )
        mapped_subject_filter = Q()
        for curriculum_id, year_levels in mapped_year_levels_by_curriculum.items():
            if year_levels:
                mapped_subject_filter |= Q(curriculum_id=curriculum_id, year_level__in=year_levels)
        subjects_qs = subjects_qs.filter(mapped_subject_filter) if mapped_subject_filter else subjects_qs.none()
        if semester_filter:
            subjects_qs = subjects_qs.filter(_subject_semester_q(semester_filter))
        all_subject_rows = list(subjects_qs.order_by("year_level", "semester", "subject_code", "subject_title"))
        rows = all_subject_rows

        offerings_qs = (
            CourseOffering.objects.select_related(
                "teacher",
                "subject",
                "subject__curriculum",
                "course",
                "course__department",
                "course__department__college",
            )
            .filter(subject_id__in=[row.id for row in rows])
            .order_by(
                "subject__year_level",
                "subject__semester",
                "subject__subject_code",
                "section",
                "id",
            )
        )
        if academic_year_filter:
            offerings_qs = offerings_qs.filter(academic_year_ref__ay_name=academic_year_filter)
        if semester_filter:
            offerings_qs = offerings_qs.filter(semester_ref__semester_name=semester_filter)
        offerings = list(offerings_qs)

        if selected_period and offerings:
            codes = (
                EvaluationCode.objects.filter(
                    offering_id__in=[item.id for item in offerings],
                    period=selected_period,
                )
                .order_by("-is_active", "-created_at", "-id")
            )
            code_by_offering = {}
            for code in codes:
                code_by_offering.setdefault(code.offering_id, code)
            for item in offerings:
                item.current_period_code = code_by_offering.get(item.id)
        else:
            for item in offerings:
                item.current_period_code = None

        offerings_by_subject = {}
        for offering in offerings:
            offerings_by_subject.setdefault(offering.subject_id, []).append(offering)

        grouped_rows = {}
        for row in rows:
            semester_normalized = (row.semester or "").strip().lower()
            if semester_normalized in {"1", "1st", "first", "first semester"}:
                row.offering_semester = "1st"
            elif semester_normalized in {"2", "2nd", "second", "second semester"}:
                row.offering_semester = "2nd"
            else:
                row.offering_semester = ""
            row.has_assignable_semester = bool(row.offering_semester)
            row.offering_rows = offerings_by_subject.get(row.id, [])

            year_label = (row.year_level or "").strip() or "Unspecified Year"
            semester_label = (row.semester or "").strip() or "Unspecified Semester"
            key = (year_label, semester_label)
            group = grouped_rows.setdefault(
                key,
                {
                    "year_label": year_label,
                    "semester_label": semester_label,
                    "rows": [],
                    "assignments_count": 0,
                    "sections": set(),
                },
            )
            group["rows"].append(row)
            group["assignments_count"] += len(row.offering_rows)
            for offering in row.offering_rows:
                offering.teacher.assignment_option_label = _teacher_assignment_option_label(offering.teacher)
                section_value = (offering.section or "").strip()
                if section_value:
                    group["sections"].add(section_value)

        semester_label_for_empty_groups = (semester_filter or "").strip()
        if semester_label_for_empty_groups.lower() in {"1st", "first", "first semester"}:
            semester_label_for_empty_groups = "1"
        elif semester_label_for_empty_groups.lower() in {"2nd", "second", "second semester"}:
            semester_label_for_empty_groups = "2"
        if semester_label_for_empty_groups:
            for year_level in ("1", "2", "3", "4"):
                grouped_rows.setdefault(
                    (year_level, semester_label_for_empty_groups),
                    {
                        "year_label": year_level,
                        "semester_label": semester_label_for_empty_groups,
                        "rows": [],
                        "assignments_count": 0,
                        "sections": set(),
                    },
                )

        term_groups = [
            grouped_rows[key]
            for key in sorted(
                grouped_rows.keys(),
                key=lambda item: (_year_level_sort_value(item[0]), _semester_sort_value(item[1])),
            )
        ]
        for group in term_groups:
            group["sections"] = sorted(group["sections"])

    teaching_user_ids = offerings_scope.values_list("teacher_id", flat=True)
    teacher_qs = User.objects.select_related("userprofile", "userprofile__college").filter(
        Q(role_assignments__role__role_name__in=("teacher", "supervisor")) | Q(id__in=teaching_user_ids)
    )
    teachers = list(teacher_qs.distinct())
    for teacher in teachers:
        teacher.assignment_option_label = _teacher_assignment_option_label(teacher)
    teachers.sort(
        key=lambda teacher: (
            0
            if actor_college
            and getattr(getattr(teacher, "userprofile", None), "college_id", None) == actor_college.id
            else 1,
            (getattr(getattr(getattr(teacher, "userprofile", None), "college", None), "name", "") or "").lower(),
            (teacher.last_name or "").lower(),
            (teacher.first_name or "").lower(),
            (teacher.username or "").lower(),
        )
    )

    return render(
        request,
        _admin_template_for_request(request, "course_offering_list.html"),
        {
            "active": "offerings",
            "q": q,
            "rows": rows,
            "term_groups": term_groups,
            "teachers": teachers,
            "course_options": course_options,
            "selected_course": selected_course,
            "selected_course_id": selected_course_id,
            "period_options": period_options,
            "selected_period": selected_period,
            "selected_period_id": str(selected_period.id) if selected_period else "",
            "can_manage_course_offerings": bool(selected_period and selected_period.is_open),
            "academic_year_filter": academic_year_filter,
            "academic_year_options": academic_year_options,
            "semester_filter": semester_filter,
            "open_period": open_period,
            "section_choices": CourseOfferingForm.SECTION_CHOICES,
            "workload_upload_form": workload_upload_form,
            "workload_teachers": workload_teachers,
            "faculty_matches": faculty_matches,
            "selected_workload_teacher": selected_workload_teacher,
            "workload_rows": list(_admin_workload_rows_for_teacher(selected_workload_teacher, selected_period, actor_college)),
            "import_errors": import_errors,
        },
    )


def _code_period_from_request(request):
    period_id = (
        (request.POST.get("period") or "").strip()
        or (request.POST.get("period_id") or "").strip()
        or (request.GET.get("period") or "").strip()
    )
    if not period_id:
        next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
        if next_url:
            period_values = parse_qs(urlparse(next_url).query).get("period") or []
            period_id = (period_values[0] if period_values else "").strip()
    if period_id.isdigit():
        return EvaluationPeriod.objects.filter(id=int(period_id)).first()
    return None


def _offering_matches_period(offering, period):
    if not offering or not period:
        return False
    return _filter_offerings_to_period_term(CourseOffering.objects.filter(pk=offering.pk), period).exists()


def _ensure_period_code_for_offering(offering, period, created_by):
    """
    Ensure the offering has an ACTIVE code in the selected evaluation period.

    Returns:
    - (code_obj, period_obj, status)
      status in {"created", "reactivated", "exists", "no_selected_period", "period_closed", "period_mismatch"}
    """
    if not period:
        return None, None, "no_selected_period"
    if not period.is_open:
        return None, period, "period_closed"
    if not _offering_matches_period(offering, period):
        return None, period, "period_mismatch"

    existing = (
        EvaluationCode.objects.filter(offering=offering, period=period)
        .order_by("-is_active", "-created_at", "-id")
        .first()
    )
    if existing:
        if not existing.is_active:
            existing.is_active = True
            existing.save(update_fields=["is_active"])
            return existing, period, "reactivated"
        return existing, period, "exists"

    try:
        created = EvaluationCode.objects.create(
            offering=offering,
            period=period,
            created_by=created_by,
            is_active=True,
        )
        return created, period, "created"
    except IntegrityError:
        # Safety fallback for race conditions on unique(offering, period).
        existing = (
            EvaluationCode.objects.filter(offering=offering, period=period)
            .order_by("-is_active", "-created_at", "-id")
            .first()
        )
        if existing:
            if not existing.is_active:
                existing.is_active = True
                existing.save(update_fields=["is_active"])
                return existing, period, "reactivated"
            return existing, period, "exists"
        raise


@login_required
def course_offering_generate_code(request, pk):
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

    def respond(level, message_text, status=200, code_value="", offering_id=None):
        # Keep code generation silent on success/info; only surface explicit errors.
        outgoing_message = message_text if level == "error" else ""
        if is_ajax:
            return JsonResponse(
                {
                    "ok": level != "error",
                    "level": level,
                    "message": outgoing_message,
                    "code_value": code_value or "",
                    "offering_id": offering_id,
                },
                status=status,
            )
        if level == "error":
            messages.error(request, message_text)
        return _redirect_to_next_or_default(request, "course_offering_list")

    if not _is_secretary_role(request.user):
        if is_ajax:
            return JsonResponse({"ok": False, "level": "error", "message": "Unauthorized."}, status=403)
        return redirect("home")

    offering = get_object_or_404(
        CourseOffering.objects.select_related("course", "course__department", "course__department__college"),
        pk=pk,
    )
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        return respond(
            "error",
            "Your admin account is not assigned to a college yet.",
            status=403,
        )
    if actor_college and not _offering_belongs_to_college(offering, actor_college):
        return respond("error", "You can only manage offerings under your assigned college.", status=403)

    selected_period = _code_period_from_request(request)
    code_obj, _period, status = _ensure_period_code_for_offering(
        offering=offering,
        period=selected_period,
        created_by=request.user,
    )
    if status == "no_selected_period":
        return respond("error", "Select an evaluation period before generating a code.", status=400)
    if status == "period_closed":
        return respond("error", "Cannot generate a code because the selected evaluation period is closed.", status=400)
    if status == "period_mismatch":
        return respond("error", "Cannot generate a code because this class does not belong to the selected period.", status=400)
    if status == "reactivated":
        return respond(
            "success",
            f"Existing code reactivated: {code_obj.code_value}",
            code_value=code_obj.code_value,
            offering_id=offering.id,
        )
    if status == "exists":
        return respond(
            "info",
            f"Code already exists for this class: {code_obj.code_value}",
            code_value=code_obj.code_value,
            offering_id=offering.id,
        )
    if status == "created":
        return respond(
            "success",
            f"Code generated: {code_obj.code_value}",
            code_value=code_obj.code_value,
            offering_id=offering.id,
        )
    return respond("error", "Unable to generate code.", status=500)


@login_required
def course_offering_add(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect("course_offering_list")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("course_offering_list")
    selected_period = _code_period_from_request(request)
    if selected_period and not selected_period.is_open:
        messages.error(request, "Course offerings can only be changed for the active evaluation period.")
        redirect_params = {"period": selected_period.id}
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        redirect_q = (request.POST.get("q") or "").strip()
        if redirect_q:
            redirect_params["q"] = redirect_q
        return redirect(f"{reverse('course_offering_list')}?{urlencode(redirect_params)}")
    form = CourseOfferingForm(request.POST, actor_college=actor_college)
    if form.is_valid():
        obj = form.save()
        messages.success(request, "Course offering added successfully.")
        _auto_code, _period, _auto_status = _ensure_period_code_for_offering(
            offering=obj,
            period=selected_period,
            created_by=request.user,
        )
        if _auto_status == "period_closed":
            messages.warning(request, "No code was generated because the selected evaluation period is closed.")
        elif _auto_status == "period_mismatch":
            messages.warning(request, "No code was generated because this class does not belong to the selected period.")
        elif _auto_status == "no_selected_period":
            messages.warning(request, "No code was generated because no evaluation period was selected.")
        redirect_params = {}
        redirect_period = (request.POST.get("period") or "").strip()
        if redirect_period.isdigit():
            redirect_params["period"] = redirect_period
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        redirect_q = (request.POST.get("q") or "").strip()
        if redirect_q:
            redirect_params["q"] = redirect_q
        redirect_url = reverse("course_offering_list")
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"
        return redirect(redirect_url)

    errors = []
    for field_errors in form.errors.values():
        errors.extend(field_errors)
    if errors:
        messages.error(request, "Unable to add course offering: " + " | ".join(str(err) for err in errors[:4]))
    else:
        messages.error(request, "Unable to add course offering. Please check the form values.")
    redirect_params = {}
    redirect_period = (request.POST.get("period") or "").strip()
    if redirect_period.isdigit():
        redirect_params["period"] = redirect_period
    redirect_course = (request.POST.get("course_filter") or "").strip()
    if redirect_course.isdigit():
        redirect_params["course"] = redirect_course
    redirect_q = (request.POST.get("q") or "").strip()
    if redirect_q:
        redirect_params["q"] = redirect_q
    redirect_url = reverse("course_offering_list")
    if redirect_params:
        redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"
    return redirect(redirect_url)


@login_required
def course_offering_edit(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("course_offering_list")
    obj = get_object_or_404(
        CourseOffering.objects.select_related("course", "course__department", "course__department__college"),
        pk=pk,
    )
    if actor_college and not _offering_belongs_to_college(obj, actor_college):
        messages.error(request, "You can only manage offerings under your assigned college.")
        return redirect("course_offering_list")
    selected_period = _code_period_from_request(request)
    if request.method == "POST" and selected_period and not selected_period.is_open:
        messages.error(request, "Course offerings can only be changed for the active evaluation period.")
        redirect_params = {"period": selected_period.id}
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        redirect_q = (request.POST.get("q") or "").strip()
        if redirect_q:
            redirect_params["q"] = redirect_q
        return redirect(f"{reverse('course_offering_list')}?{urlencode(redirect_params)}")

    form = CourseOfferingForm(request.POST or None, instance=obj, actor_college=actor_college)
    if request.method == "POST" and form.is_valid():
        updated_obj = form.save()
        messages.success(request, "Course offering updated successfully.")
        _auto_code, _period, _auto_status = _ensure_period_code_for_offering(
            offering=updated_obj,
            period=selected_period,
            created_by=request.user,
        )
        if _auto_status == "period_closed":
            messages.warning(request, "No code was generated because the selected evaluation period is closed.")
        elif _auto_status == "period_mismatch":
            messages.warning(request, "No code was generated because this class does not belong to the selected period.")
        elif _auto_status == "no_selected_period":
            messages.warning(request, "No code was generated because no evaluation period was selected.")
        redirect_params = {}
        redirect_period = (request.POST.get("period") or "").strip()
        if redirect_period.isdigit():
            redirect_params["period"] = redirect_period
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        redirect_q = (request.POST.get("q") or "").strip()
        if redirect_q:
            redirect_params["q"] = redirect_q
        redirect_url = reverse("course_offering_list")
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"
        return redirect(redirect_url)
    if request.method == "POST":
        errors = []
        for field_errors in form.errors.values():
            errors.extend(field_errors)
        if errors:
            messages.error(
                request,
                "Unable to update course offering: " + " | ".join(str(err) for err in errors[:4]),
            )
        else:
            messages.error(request, "Unable to update course offering. Please check the form values.")
        redirect_params = {}
        redirect_period = (request.POST.get("period") or "").strip()
        if redirect_period.isdigit():
            redirect_params["period"] = redirect_period
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        redirect_q = (request.POST.get("q") or "").strip()
        if redirect_q:
            redirect_params["q"] = redirect_q
        redirect_url = reverse("course_offering_list")
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"
        return redirect(redirect_url)

    subject_rows_qs = AcademicSubject.objects.select_related(
        "curriculum",
        "course",
        "course__department",
        "course__department__college",
    )
    curriculum_rows_qs = AcademicCurriculum.objects.select_related(
        "course",
        "course__department",
        "course__department__college",
    )
    if actor_college:
        subject_rows_qs = subject_rows_qs.filter(course__department__college=actor_college)
        curriculum_rows_qs = curriculum_rows_qs.filter(course__department__college=actor_college)
    subject_rows = subject_rows_qs.order_by(
        "course__department__college__name",
        "course__department__name",
        "course__name",
        "curriculum__curriculum_name",
        "subject_code",
        "subject_title",
    )
    curriculum_rows = curriculum_rows_qs.order_by(
        "course__department__college__name",
        "course__department__name",
        "course__name",
        "curriculum_name",
    )

    return render(
        request,
        _admin_template_for_request(request, "course_offering_form.html"),
        {
            "active": "offerings",
            "form": form,
            "form_title": "Edit Course Offering",
            "form_subtitle": "Update assigned instructor, course, subject details, academic year, and semester.",
            "offering": obj,
            "curriculum_rows": curriculum_rows,
            "subject_rows": subject_rows,
            "subject_catalog_enabled": subject_rows.exists(),
        },
    )


@login_required
def course_offering_delete(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("course_offering_list")
    obj = get_object_or_404(
        CourseOffering.objects.select_related("course", "course__department", "course__department__college"),
        pk=pk,
    )
    if actor_college and not _offering_belongs_to_college(obj, actor_college):
        messages.error(request, "You can only manage offerings under your assigned college.")
        return redirect("course_offering_list")

    feedback_count = Feedback.objects.filter(offering=obj).count()
    enrollment_count = StudentEnrollment.objects.filter(offering=obj).count()
    can_delete = feedback_count == 0 and enrollment_count == 0

    if request.method == "POST":
        redirect_q = (request.POST.get("q") or "").strip()
        redirect_params = {}
        redirect_period = (request.POST.get("period") or "").strip()
        if redirect_period.isdigit():
            redirect_params["period"] = redirect_period
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        if redirect_q:
            redirect_params["q"] = redirect_q
        redirect_url = reverse("course_offering_list")
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"

        selected_period = _code_period_from_request(request)
        if selected_period and not selected_period.is_open:
            messages.error(request, "Course offerings can only be changed for the active evaluation period.")
            return redirect(redirect_url)

        if not can_delete:
            messages.error(
                request,
                "Cannot delete this offering because it already has enrollment or evaluation records.",
            )
            return redirect(redirect_url)
        obj.delete()
        messages.success(request, "Course offering deleted successfully.")
        return redirect(redirect_url)

    return render(
        request,
        _admin_template_for_request(request, "course_offering_delete.html"),
        {
            "active": "offerings",
            "offering": obj,
            "cancel_url": reverse("course_offering_list"),
            "feedback_count": feedback_count,
            "enrollment_count": enrollment_count,
            "can_delete": can_delete,
        },
    )
