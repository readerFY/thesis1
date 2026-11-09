from datetime import datetime
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse

from core.models import (
    EvaluationPeriod,
    EvaluationReportApproval,
    FacultyDevelopmentPlan,
    Feedback,
    UserProfile,
)
from core.view_helpers.pagination import (
    paginate as _paginate,
    prefixed_pagination_context as _prefixed_pagination_context,
)
from core.view_helpers.periods import (
    period_filter_options as _period_filter_options,
    select_period_from_list as _select_period_from_list,
    sort_periods as _sort_periods,
)
from core.view_helpers.roles import role_of, role_required


def _feedback_evaluation_course_id(*args, **kwargs):
    from core.views import _feedback_evaluation_course_id as helper

    return helper(*args, **kwargs)


def _supervisor_assigned_teachers(*args, **kwargs):
    from core.views import _supervisor_assigned_teachers as helper

    return helper(*args, **kwargs)


def _supervisor_evaluation_course_for_teacher(*args, **kwargs):
    from core.views import _supervisor_evaluation_course_for_teacher as helper

    return helper(*args, **kwargs)


def _teacher_sentiment_analysis_complete(*args, **kwargs):
    from core.views import _teacher_sentiment_analysis_complete as helper

    return helper(*args, **kwargs)


def _dean_approvable_teachers(*args, **kwargs):
    from core.views import _dean_approvable_teachers as helper

    return helper(*args, **kwargs)


@login_required
@role_required("supervisor")
def supervisor_dashboard(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    teachers_qs, assignment_scope, has_assignment_scope, supervisor_type = _supervisor_assigned_teachers(
        request.user,
        period=period,
    )
    teachers = list(teachers_qs)
    supervisor_profile, _ = UserProfile.objects.get_or_create(user=request.user)
    supervisor_course = supervisor_profile.course
    home_college_label = (
        (getattr(supervisor_profile.college, "name", "") or "").strip()
        if supervisor_profile.college
        else ""
    )
    report_approval_count = 0
    if supervisor_type == "dean" and period:
        approvable_teacher_ids = list(
            _dean_approvable_teachers(request.user, period).values_list("id", flat=True)
        )
        approved_teacher_count = EvaluationReportApproval.objects.filter(
            period=period,
            teacher_id__in=approvable_teacher_ids,
            status="approved",
        ).count()
        report_approval_count = max(len(approvable_teacher_ids) - approved_teacher_count, 0)

    feedback_history_qs = Feedback.objects.filter(
        student=request.user,
        evaluator_role="supervisor",
    ).select_related("teacher", "period", "evaluation_course")

    feedback_qs = feedback_history_qs.filter(teacher__in=teachers)
    if supervisor_type != "dean" and supervisor_course:
        feedback_qs = feedback_qs.filter(
            Q(evaluation_course=supervisor_course)
            | Q(evaluation_course__isnull=True, student__userprofile__course=supervisor_course)
        )

    if period:
        feedback_qs = feedback_qs.filter(period=period)
    else:
        feedback_qs = feedback_qs.none()

    latest_submission = feedback_qs.order_by("-created_at").first()

    scoped_submitted_qs = Feedback.objects.filter(
        evaluator_role="supervisor",
        teacher__in=teachers,
    ).select_related("teacher", "period", "evaluation_course", "student__userprofile")
    if period:
        scoped_submitted_qs = scoped_submitted_qs.filter(period=period)
    else:
        scoped_submitted_qs = scoped_submitted_qs.none()
    if supervisor_type != "dean" and supervisor_course:
        scoped_submitted_qs = scoped_submitted_qs.filter(
            Q(evaluation_course=supervisor_course)
            | Q(evaluation_course__isnull=True, student__userprofile__course=supervisor_course)
        )
    else:
        scoped_submitted_qs = scoped_submitted_qs.filter(student=request.user)

    latest_by_teacher = {}
    for fb in scoped_submitted_qs.order_by("-created_at"):
        feedback_course_id = _feedback_evaluation_course_id(fb)
        key = (fb.teacher_id, feedback_course_id) if supervisor_type != "dean" else (fb.teacher_id, None)
        if key not in latest_by_teacher:
            latest_by_teacher[key] = fb

    rows = []
    for teacher in teachers:
        evaluation_course = _supervisor_evaluation_course_for_teacher(request.user, teacher, period)
        evaluation_course_id = evaluation_course.id if evaluation_course else None
        latest_key = (teacher.id, evaluation_course_id) if supervisor_type != "dean" else (teacher.id, None)
        latest = latest_by_teacher.get(latest_key)
        profile = getattr(teacher, "userprofile", None)
        rows.append(
            {
                "teacher": teacher,
                "is_submitted": latest is not None,
                "score": latest.total_questionnaire_score if latest else None,
                "rating": latest.computed_rating if latest else None,
                "evaluation_scope": str(evaluation_course) if evaluation_course else "",
                "college": (getattr(getattr(profile, "college", None), "name", "") or "").strip(),
                "department": (getattr(getattr(profile, "department", None), "name", "") or "").strip(),
                "course": (getattr(getattr(profile, "course", None), "name", "") or "").strip(),
            }
        )

    pending_rows = [row for row in rows if not row["is_submitted"]]
    submitted_count = len(rows) - len(pending_rows)
    submission_history = [
        {
            "type": "SEF Evaluation",
            "teacher": feedback.teacher,
            "period": feedback.period,
            "score": feedback.total_questionnaire_score,
            "rating": feedback.computed_rating,
            "submitted_at": feedback.created_at,
            "url": "",
            "action_label": "",
        }
        for feedback in feedback_history_qs.order_by("-created_at")
    ]

    submitted_plan_history = []
    if supervisor_type in {"chairperson", "dean"}:
        submitted_plan_history = [
            {
                "type": "Development Plan",
                "teacher": plan.teacher,
                "period": plan.period,
                "score": None,
                "rating": None,
                "submitted_at": plan.submitted_at or plan.updated_at,
                "url": (
                    f"{reverse('supervisor_development_plan', args=[plan.teacher_id])}?"
                    + urlencode(
                        {
                            "period": plan.period_id,
                            "next": f"{reverse('supervisor_dashboard')}?view=history&period={plan.period_id}",
                        }
                    )
                    if plan.period_id
                    else reverse("supervisor_development_plan", args=[plan.teacher_id])
                ),
                "download_url": (
                    f"{reverse('supervisor_development_plan_download', args=[plan.teacher_id])}?"
                    + urlencode({"period": plan.period_id})
                    if plan.period_id
                    else ""
                ),
                "annex_c_download_url": (
                    f"{reverse('supervisor_development_plan_download', args=[plan.teacher_id])}?"
                    + urlencode({"period": plan.period_id, "annex": "c"})
                    if plan.period_id
                    else ""
                ),
                "annex_d_download_url": (
                    f"{reverse('supervisor_development_plan_download', args=[plan.teacher_id])}?"
                    + urlencode({"period": plan.period_id, "annex": "d"})
                    if plan.period_id
                    else ""
                ),
                "action_label": "View Plan",
            }
            for plan in FacultyDevelopmentPlan.objects.filter(
                chairperson=request.user,
                status="submitted",
            )
            .select_related("teacher", "period")
            .order_by("-submitted_at", "-updated_at")
        ]
    submitted_approval_history = []
    if supervisor_type == "dean":
        for approval in (
            EvaluationReportApproval.objects.filter(
                approved_by=request.user,
                status="approved",
            )
            .select_related("teacher", "period")
            .order_by("-approved_at", "-updated_at")
        ):
            can_view_approved_report = bool(
                approval.period
                and _teacher_sentiment_analysis_complete(approval.teacher, approval.period)
            )
            submitted_approval_history.append(
                {
                "type": "Report Approval",
                "teacher": approval.teacher,
                "period": approval.period,
                "score": None,
                "rating": None,
                "submitted_at": approval.approved_at or approval.updated_at,
                "url": (
                    f"{reverse('supervisor_view_evaluation_report', args=[approval.teacher_id])}?"
                    + urlencode(
                        {
                            "period": approval.period_id,
                            "next": f"{reverse('supervisor_dashboard')}?view=history&period={approval.period_id}",
                        }
                    )
                    if can_view_approved_report
                    else ""
                ),
                "action_label": "View Report",
            }
            )
    submission_history = sorted(
        submission_history + submitted_plan_history + submitted_approval_history,
        key=lambda item: (item["submitted_at"] is not None, item["submitted_at"] or datetime.min),
        reverse=True,
    )
    current_period_submissions = [
        item
        for item in submission_history
        if period and item["period"] and item["period"].id == period.id
    ]
    latest_submission = current_period_submissions[0] if current_period_submissions else None

    pending_pagination = _paginate(request, pending_rows, page_param="pending_page")
    history_pagination = _paginate(request, submission_history, page_param="history_page")

    return render(
        request,
        "supervisor/supervisor_dashboard.html",
        {
            "active": "dashboard",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "rows": pending_pagination["rows"],
            "pending_rows": pending_pagination["rows"],
            "assigned_count": len(rows),
            "pending_count": pending_pagination["total_rows"],
            "submission_count": len(current_period_submissions),
            "report_approval_count": report_approval_count,
            "latest_submission": latest_submission,
            "submission_history": history_pagination["rows"],
            "assignment_scope": assignment_scope,
            "home_college_label": home_college_label,
            "has_assignment_scope": has_assignment_scope,
            "supervisor_type": supervisor_type,
            **_prefixed_pagination_context(pending_pagination, "pending"),
            **_prefixed_pagination_context(history_pagination, "history"),
        },
    )
