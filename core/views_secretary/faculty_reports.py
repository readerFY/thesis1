from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.models import (
    AcademicCourse,
    EvaluationPeriod,
    EvaluationReportApproval,
    EvaluationReportRelease,
    FacultyDevelopmentPlan,
    Feedback,
)
from core.view_helpers.pagination import paginate as _paginate
from core.view_helpers.periods import (
    period_filter_options as _period_filter_options,
    select_period_from_list as _select_period_from_list,
    sort_periods as _sort_periods,
)
from core.view_helpers.roles import access_required
from core.view_helpers.roles import is_secretary_role as _is_secretary_role


def _admin_actor_college(*args, **kwargs):
    from core.views import _admin_actor_college as helper

    return helper(*args, **kwargs)


def _admin_template_for_request(*args, **kwargs):
    from core.views import _admin_template_for_request as helper

    return helper(*args, **kwargs)


def _build_faculty_report_rows(*args, **kwargs):
    from core.views import _build_faculty_report_rows as helper

    return helper(*args, **kwargs)


def _build_teacher_subject_rows(*args, **kwargs):
    from core.views import _build_teacher_subject_rows as helper

    return helper(*args, **kwargs)


def _course_names_by_id(*args, **kwargs):
    from core.views import _course_names_by_id as helper

    return helper(*args, **kwargs)


def _faculty_report_offerings_qs(*args, **kwargs):
    from core.views import _faculty_report_offerings_qs as helper

    return helper(*args, **kwargs)


def _faculty_report_teachers_qs(*args, **kwargs):
    from core.views import _faculty_report_teachers_qs as helper

    return helper(*args, **kwargs)


def _feedback_evaluation_course_id(*args, **kwargs):
    from core.views import _feedback_evaluation_course_id as helper

    return helper(*args, **kwargs)


def _pending_sentiment_filter(*args, **kwargs):
    from core.views import _pending_sentiment_filter as helper

    return helper(*args, **kwargs)


def _person_display_name(*args, **kwargs):
    from core.views import _person_display_name as helper

    return helper(*args, **kwargs)


def _release_evaluation_report(*args, **kwargs):
    from core.views import _release_evaluation_report as helper

    return helper(*args, **kwargs)


def _released_reports_for_teacher(*args, **kwargs):
    from core.views import _released_reports_for_teacher as helper

    return helper(*args, **kwargs)


def _sentiment_feedback_qs(*args, **kwargs):
    from core.views import _sentiment_feedback_qs as helper

    return helper(*args, **kwargs)


def _teacher_has_submitted_development_plan(*args, **kwargs):
    from core.views import _teacher_has_submitted_development_plan as helper

    return helper(*args, **kwargs)


def _teacher_has_supervisor_evaluation(*args, **kwargs):
    from core.views import _teacher_has_supervisor_evaluation as helper

    return helper(*args, **kwargs)


def _teacher_home_college_label(*args, **kwargs):
    from core.views import _teacher_home_college_label as helper

    return helper(*args, **kwargs)


def _teacher_requires_dean_approval(*args, **kwargs):
    from core.views import _teacher_requires_dean_approval as helper

    return helper(*args, **kwargs)


def _teacher_sentiment_analysis_complete(*args, **kwargs):
    from core.views import _teacher_sentiment_analysis_complete as helper

    return helper(*args, **kwargs)


def _teacher_supervisor_evaluation_status(*args, **kwargs):
    from core.views import _teacher_supervisor_evaluation_status as helper

    return helper(*args, **kwargs)


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_reports(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    q = (request.GET.get("q") or "").strip()
    course_filter = (request.GET.get("course") or "").strip()
    actor_college = _admin_actor_college(request.user)
    report_scope_label = (
        getattr(actor_college, "name", "") or "No college assigned"
    )
    course_options = list(
        AcademicCourse.objects.select_related("department", "department__college")
        .filter(department__college=actor_college)
        .order_by("name", "code")
    ) if actor_college else []
    course_options_by_id = {str(course.id): course for course in course_options}
    selected_course = course_options_by_id.get(course_filter) if course_filter else None
    if course_filter and selected_course is None:
        course_filter = ""
    rows = (
        _build_faculty_report_rows(
            period,
            faculty_query=q,
            actor_college=actor_college,
        )
        if actor_college
        else []
    )
    if selected_course:
        rows = [
            row
            for row in rows
            if getattr(getattr(row["teacher"], "userprofile", None), "course_id", None) == selected_course.id
        ]
    for row in rows:
        teacher = row["teacher"]
        first_name = (teacher.first_name or "").strip()
        last_name = (teacher.last_name or "").strip()
        username = (teacher.username or "").strip()
        if last_name and first_name:
            row["list_display_name"] = f"{last_name}, {first_name}"
        elif last_name:
            row["list_display_name"] = last_name
        elif first_name:
            row["list_display_name"] = first_name
        else:
            row["list_display_name"] = username
        profile = getattr(teacher, "userprofile", None)
        row["college_label"] = (
            getattr(getattr(profile, "college", None), "name", "") or "No college assigned"
        )
        row["department_label"] = (
            getattr(getattr(profile, "department", None), "name", "") or ""
        )
        row["course_label"] = (
            getattr(getattr(profile, "course", None), "name", "") or ""
        )

    rows = sorted(
        rows,
        key=lambda row: (
            (row["teacher"].last_name or "").strip().lower(),
            (row["teacher"].first_name or "").strip().lower(),
            (row["teacher"].username or "").strip().lower(),
        ),
    )
    teacher_lookup = {row["teacher"].id: row["teacher"] for row in rows}
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )

    selected_teacher = None
    teacher_id = (request.GET.get("teacher") or "").strip()
    if teacher_id.isdigit():
        selected_teacher = teacher_lookup.get(int(teacher_id))
    if not selected_teacher and rows:
        selected_teacher = rows[0]["teacher"]

    selected_teacher_release = None
    selected_teacher_releases = []
    selected_teacher_approval = None
    selected_teacher_requires_approval = False
    if selected_teacher:
        selected_teacher_releases = _released_reports_for_teacher(selected_teacher)
        selected_teacher_requires_approval = _teacher_requires_dean_approval(
            selected_teacher,
            period=period,
            teaching_user_ids=teaching_user_ids,
        )
        if period:
            for release in selected_teacher_releases:
                if release.period_id == period.id:
                    selected_teacher_release = release
                    break
            selected_teacher_approval = EvaluationReportApproval.objects.filter(
                teacher=selected_teacher,
                period=period,
            ).select_related("approved_by").first()

    if period and rows:
        row_teacher_ids = [row["teacher"].id for row in rows]
        required_course_ids_by_teacher = {teacher_id: set() for teacher_id in row_teacher_ids}
        for item in (
            _faculty_report_offerings_qs(period=period, actor_college=actor_college)
            .filter(teacher_id__in=row_teacher_ids)
            .exclude(course_id__isnull=True)
            .values("teacher_id", "course_id")
            .distinct()
        ):
            required_course_ids_by_teacher.setdefault(item["teacher_id"], set()).add(item["course_id"])
        submitted_sef_course_ids_by_teacher = {teacher_id: set() for teacher_id in row_teacher_ids}
        for feedback in (
            Feedback.objects.filter(
                period=period,
                teacher_id__in=row_teacher_ids,
                evaluator_role="supervisor",
                computed_rating__gt=0,
            )
            .select_related("evaluation_course", "offering__course", "student__userprofile")
        ):
            course_id = _feedback_evaluation_course_id(feedback)
            if course_id:
                submitted_sef_course_ids_by_teacher.setdefault(feedback.teacher_id, set()).add(course_id)
        development_plan_teacher_ids = set(
            FacultyDevelopmentPlan.objects.filter(
                period=period,
                teacher_id__in=row_teacher_ids,
                status="submitted",
            ).values_list("teacher_id", flat=True)
        )
        released_teacher_ids = set(
            EvaluationReportRelease.objects.filter(
                period=period,
                teacher_id__in=row_teacher_ids,
            ).values_list("teacher_id", flat=True)
        )
        approved_teacher_ids = set(
            EvaluationReportApproval.objects.filter(
                period=period,
                teacher_id__in=row_teacher_ids,
                status="approved",
            ).values_list("teacher_id", flat=True)
        )
        sentiment_stats_by_teacher = {
            row["teacher_id"]: row
            for row in (
                _sentiment_feedback_qs(period=period, actor_college=actor_college)
                .filter(teacher_id__in=row_teacher_ids)
                .values("teacher_id")
                .annotate(
                    total=Count("id"),
                    pending=Count("id", filter=_pending_sentiment_filter()),
                )
            )
        }
        for row in rows:
            sentiment_stats = sentiment_stats_by_teacher.get(row["teacher"].id, {})
            feedback_total = int(sentiment_stats.get("total") or 0)
            pending_sentiment = int(sentiment_stats.get("pending") or 0)
            row["approval_scope_label"] = _teacher_home_college_label(row["teacher"])
            row["is_report_released"] = row["teacher"].id in released_teacher_ids
            row["requires_approval"] = _teacher_requires_dean_approval(
                row["teacher"],
                period=period,
                teaching_user_ids=teaching_user_ids,
            )
            row["is_report_approved"] = row["teacher"].id in approved_teacher_ids
            row["is_sentiment_analyzed"] = bool(feedback_total and pending_sentiment == 0)
            required_sef_course_ids = required_course_ids_by_teacher.get(row["teacher"].id, set())
            submitted_sef_course_ids = submitted_sef_course_ids_by_teacher.get(row["teacher"].id, set())
            row["has_supervisor_evaluation"] = bool(
                required_sef_course_ids and not (required_sef_course_ids - submitted_sef_course_ids)
            )
            row["has_development_plan"] = row["teacher"].id in development_plan_teacher_ids
            row["pending_sentiment"] = pending_sentiment
            row["can_download_report"] = bool(
                row["is_sentiment_analyzed"]
                and row["has_supervisor_evaluation"]
                and row["has_development_plan"]
                and (not row["requires_approval"] or row["is_report_approved"])
            )
    else:
        for row in rows:
            row["approval_scope_label"] = _teacher_home_college_label(row["teacher"])
            row["is_report_released"] = False
            row["requires_approval"] = _teacher_requires_dean_approval(
                row["teacher"],
                period=period,
                teaching_user_ids=teaching_user_ids,
            )
            row["is_report_approved"] = False
            row["is_sentiment_analyzed"] = False
            row["has_supervisor_evaluation"] = False
            row["has_development_plan"] = False
            row["pending_sentiment"] = 0
            row["can_download_report"] = False

    selected_teacher_can_download_report = False
    if selected_teacher:
        selected_teacher_can_download_report = any(
            row["teacher"].id == selected_teacher.id and row.get("can_download_report")
            for row in rows
        )

    total_faculty_count = len(rows)
    print_ready_count = sum(1 for row in rows if row.get("can_download_report"))
    sent_count = sum(1 for row in rows if row.get("is_report_released"))
    pending_print_count = max(total_faculty_count - print_ready_count, 0)

    pagination = _paginate(request, rows)
    rows = pagination["rows"]
    for row in rows:
        row["subject_report_rows"] = []
    if period and rows:
        visible_teacher_ids = [row["teacher"].id for row in rows]
        subject_rows_by_teacher = {teacher_id: [] for teacher_id in visible_teacher_ids}
        offerings = (
            _faculty_report_offerings_qs(period=period, actor_college=actor_college)
            .filter(teacher_id__in=visible_teacher_ids)
            .select_related("subject", "semester_ref", "academic_year_ref", "course")
            .order_by("teacher_id", "subject__subject_code", "semester_ref__semester_name", "id")
        )
        for offering in offerings:
            subject_rows_by_teacher.setdefault(offering.teacher_id, []).append({"offering": offering})
        for row in rows:
            row["subject_report_rows"] = subject_rows_by_teacher.get(row["teacher"].id, [])

    subject_rows = (
        _build_teacher_subject_rows(selected_teacher, period, actor_college=actor_college)
        if selected_teacher
        else []
    )
    period_query_items = []
    if period:
        period_query_items.append(("period", str(period.id)))
    if selected_year:
        period_query_items.append(("academic_year", selected_year))
    if selected_semester:
        period_query_items.append(("semester", selected_semester))
    clear_query = urlencode(period_query_items)
    if course_filter:
        period_query_items.append(("course", course_filter))
    period_query = urlencode(period_query_items)

    return render(request, _admin_template_for_request(request, "faculty_reports.html"),
        {
            "active": "reports",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "period_query": period_query,
            "clear_query": clear_query,
            "report_scope_label": report_scope_label,
            "course_options": course_options,
            "course_filter": course_filter,
            "selected_course": selected_course,
            "total_faculty_count": total_faculty_count,
            "print_ready_count": print_ready_count,
            "sent_count": sent_count,
            "pending_print_count": pending_print_count,
            "rows": rows,
            **pagination,
            "pagination_label": "faculty",
            "pagination_aria_label": "Faculty report pagination",
            "q": q,
            "selected_teacher": selected_teacher,
            "subject_rows": subject_rows,
            "selected_teacher_release": selected_teacher_release,
            "selected_teacher_releases": selected_teacher_releases,
            "selected_teacher_approval": selected_teacher_approval,
            "selected_teacher_requires_approval": selected_teacher_requires_approval,
            "selected_teacher_can_download_report": selected_teacher_can_download_report,
        },
    )


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_report_detail(request, teacher_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before opening faculty reports.")
        return redirect("admin_faculty_reports")
    q = (request.GET.get("q") or "").strip()
    course_filter = (request.GET.get("course") or "").strip()

    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    teacher = _faculty_report_teachers_qs(period=period, actor_college=actor_college).filter(id=teacher_id).first()
    if not teacher:
        messages.error(request, "This faculty member is not available for the selected period.")
        return redirect("admin_faculty_reports")

    releases = _released_reports_for_teacher(teacher)
    selected_release = None
    if period:
        selected_release = next((release for release in releases if release.period_id == period.id), None)

    requires_approval = _teacher_requires_dean_approval(
        teacher,
        period=period,
        teaching_user_ids=teaching_user_ids,
    )
    approval = None
    if period:
        approval = (
            EvaluationReportApproval.objects.filter(teacher=teacher, period=period)
            .select_related("approved_by")
            .first()
        )
    is_report_approved = bool(approval and approval.status == "approved")
    is_sentiment_analyzed = bool(period and _teacher_sentiment_analysis_complete(
        teacher,
        period,
        actor_college=actor_college,
    ))
    can_download_report = bool(
        is_sentiment_analyzed
        and _teacher_has_supervisor_evaluation(teacher, period)
        and _teacher_has_submitted_development_plan(teacher, period)
        and (not requires_approval or is_report_approved)
    )
    subject_rows = _build_teacher_subject_rows(teacher, period, actor_college=actor_college) if period else []

    period_query_items = []
    if period:
        period_query_items.append(("period", str(period.id)))
    if selected_year:
        period_query_items.append(("academic_year", selected_year))
    if selected_semester:
        period_query_items.append(("semester", selected_semester))
    period_query = urlencode(period_query_items)
    back_query_items = list(period_query_items)
    if q:
        back_query_items.append(("q", q))
    if course_filter:
        back_query_items.append(("course", course_filter))
    back_query = urlencode(back_query_items)

    return render(
        request,
        _admin_template_for_request(request, "faculty_report_detail.html"),
        {
            "active": "reports",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "period_query": period_query,
            "back_query": back_query,
            "teacher": teacher,
            "teacher_name": _person_display_name(teacher),
            "subject_rows": subject_rows,
            "show_per_subject_reports": True,
            "release": selected_release,
            "approval": approval,
            "requires_approval": requires_approval,
            "is_report_approved": is_report_approved,
            "is_sentiment_analyzed": is_sentiment_analyzed,
            "can_download_report": can_download_report,
            "approval_scope_label": _teacher_home_college_label(teacher),
        },
    )


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_send_evaluation_report(request, teacher_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect("admin_faculty_reports")

    period_id = (request.POST.get("period_id") or "").strip()
    if not period_id.isdigit():
        messages.error(request, "Please select a valid evaluation period before sending the report.")
        return redirect("admin_faculty_reports")

    period = EvaluationPeriod.objects.filter(id=int(period_id)).first()
    if not period:
        messages.error(request, "Selected evaluation period was not found.")
        return redirect("admin_faculty_reports")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before sending faculty reports.")
        return redirect("admin_faculty_reports")
    teacher_qs = _faculty_report_teachers_qs(period=period, actor_college=actor_college)
    teacher = get_object_or_404(teacher_qs, id=teacher_id)
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )

    query_items = []
    q = (request.POST.get("q") or "").strip()
    if q:
        query_items.append(("q", q))
    course_filter = (request.POST.get("course") or "").strip()
    if course_filter:
        query_items.append(("course", course_filter))
    query_items.append(("teacher", str(teacher.id)))
    query_items.append(("period", str(period.id)))
    query = urlencode(query_items)

    if not _teacher_sentiment_analysis_complete(teacher, period, actor_college=actor_college):
        messages.error(
            request,
            "Cannot send report yet. Run sentiment analysis for this period first.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?{query}")

    supervisor_evaluation_status = _teacher_supervisor_evaluation_status(teacher, period)
    if not supervisor_evaluation_status["is_complete"]:
        missing_course_names = _course_names_by_id(supervisor_evaluation_status["missing_course_ids"])
        missing_label = ", ".join(
            missing_course_names[course_id]
            for course_id in sorted(missing_course_names)
        )
        message = (
            f"Cannot send report yet. Chairperson SEF evaluations are still missing from: {missing_label}."
            if missing_label
            else "Cannot send report yet. Required chairperson SEF evaluations are not complete."
        )
        messages.error(request, message)
        return redirect(f"{reverse('admin_faculty_reports')}?{query}")

    if not _teacher_has_submitted_development_plan(teacher, period):
        messages.error(
            request,
            "Cannot send report yet. The faculty evaluation and development plan has not been submitted by the chairperson.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?{query}")

    if _teacher_requires_dean_approval(teacher, period=period, teaching_user_ids=teaching_user_ids):
        approval = EvaluationReportApproval.objects.filter(
            teacher=teacher,
            period=period,
            status="approved",
        ).first()
        if not approval:
            messages.error(
                request,
                f"Cannot send report yet. Approval is required from {_teacher_home_college_label(teacher)}.",
            )
            return redirect(f"{reverse('admin_faculty_reports')}?{query}")

    _release_evaluation_report(teacher, period, request.user)

    teacher_name = teacher.get_full_name() or teacher.username
    messages.success(
        request,
        f"Evaluation report sent to {teacher_name} for {period.display_label}.",
    )
    return redirect(f"{reverse('admin_faculty_reports')}?{query}")
