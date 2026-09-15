from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Avg, Count
from django.shortcuts import redirect, render

from .models import EvaluationPeriod, EvaluationReportApproval, FacultyDevelopmentPlan, Feedback, UserProfile
from .view_helpers.pagination import paginate as _paginate, prefixed_pagination_context as _prefixed_pagination_context
from .view_helpers.periods import period_filter_options as _period_filter_options
from .view_helpers.periods import select_period_from_list as _select_period_from_list
from .view_helpers.periods import sort_periods as _sort_periods
from .view_helpers.roles import role_of, role_required
from .views import (
    _course_names_by_id,
    _dean_approvable_teachers,
    _dean_viewed_report_keys,
    _pending_sentiment_filter,
    _supervisor_type,
    _teacher_evaluation_collection_complete,
    _teacher_has_submitted_development_plan,
    _teacher_home_college_label,
    _teacher_sentiment_analysis_complete,
    _teacher_set_ready_for_report,
    _teacher_supervisor_evaluation_status,
)


def _build_dean_approval_rows(dean_user, period):
    approvable_teachers = list(_dean_approvable_teachers(dean_user, period))
    if not period or not approvable_teachers:
        return [], None

    approvable_teacher_ids = [teacher.id for teacher in approvable_teachers]
    approvals = EvaluationReportApproval.objects.filter(
        period=period,
        teacher__in=approvable_teachers,
    ).select_related("approved_by")
    approval_map = {approval.teacher_id: approval for approval in approvals}
    latest_approval = approvals.order_by("-approved_at", "-updated_at").first()
    development_plan_map = {
        plan.teacher_id: plan
        for plan in FacultyDevelopmentPlan.objects.filter(
            period=period,
            teacher_id__in=approvable_teacher_ids,
        ).select_related("chairperson")
    }
    set_result_map = {
        row["teacher_id"]: {
            "overall_set_rating": row["overall_set_rating"],
            "total_students": row["total_students"],
        }
        for row in (
            Feedback.objects.filter(
                teacher_id__in=approvable_teacher_ids,
                evaluator_role="student",
                period=period,
                computed_rating__gt=0,
            )
            .values("teacher_id")
            .annotate(
                overall_set_rating=Avg("computed_rating"),
                total_students=Count("id"),
            )
        )
    }
    sef_result_map = {
        row["teacher_id"]: {
            "sef_rating": row["sef_rating"],
            "sef_count": row["sef_count"],
        }
        for row in (
            Feedback.objects.filter(
                teacher_id__in=approvable_teacher_ids,
                evaluator_role="supervisor",
                period=period,
                computed_rating__gt=0,
            )
            .values("teacher_id")
            .annotate(
                sef_rating=Avg("computed_rating"),
                sef_count=Count("id"),
            )
        )
    }
    analysis_stats_by_teacher = {
        row["teacher_id"]: row
        for row in (
            Feedback.objects.filter(
                teacher_id__in=approvable_teacher_ids,
                period=period,
            )
            .values("teacher_id")
            .annotate(
                total=Count("id"),
                pending=Count("id", filter=_pending_sentiment_filter()),
            )
        )
    }
    rows = []
    for teacher in approvable_teachers:
        approval = approval_map.get(teacher.id)
        set_result = set_result_map.get(teacher.id, {})
        sef_result = sef_result_map.get(teacher.id, {})
        supervisor_evaluation_status = _teacher_supervisor_evaluation_status(teacher, period)
        has_supervisor_evaluation = supervisor_evaluation_status["is_complete"]
        required_course_names = _course_names_by_id(supervisor_evaluation_status["required_course_ids"])
        missing_course_names = _course_names_by_id(supervisor_evaluation_status["missing_course_ids"])
        analysis_stats = analysis_stats_by_teacher.get(teacher.id, {})
        total_feedback = int(analysis_stats.get("total") or 0)
        pending_sentiment = int(analysis_stats.get("pending") or 0)
        is_sentiment_analyzed = bool(total_feedback and pending_sentiment == 0)
        profile = getattr(teacher, "userprofile", None)
        development_plan = development_plan_map.get(teacher.id)
        has_development_plan = bool(development_plan and development_plan.status == "submitted")
        is_set_ready = _teacher_set_ready_for_report(teacher, period)
        rows.append(
            {
                "teacher": teacher,
                "approval": approval,
                "is_approved": bool(approval and approval.status == "approved"),
                "is_collection_complete": _teacher_evaluation_collection_complete(teacher, period),
                "is_set_ready": is_set_ready,
                "development_plan": development_plan,
                "has_development_plan": has_development_plan,
                "college": (getattr(getattr(profile, "college", None), "name", "") or "").strip(),
                "department": (getattr(getattr(profile, "department", None), "name", "") or "").strip(),
                "course": (getattr(getattr(profile, "course", None), "name", "") or "").strip(),
                "approval_scope_label": _teacher_home_college_label(teacher),
                "overall_set_rating": set_result.get("overall_set_rating"),
                "sef_rating": sef_result.get("sef_rating"),
                "has_supervisor_evaluation": has_supervisor_evaluation,
                "required_sef_courses": [
                    required_course_names[course_id]
                    for course_id in sorted(required_course_names)
                ],
                "missing_sef_courses": [
                    missing_course_names[course_id]
                    for course_id in sorted(missing_course_names)
                ],
                "total_students": int(set_result.get("total_students") or 0),
                "total_feedback": total_feedback,
                "pending_sentiment": pending_sentiment,
                "is_sentiment_analyzed": is_sentiment_analyzed,
                "is_ready_for_approval": bool(
                    is_set_ready
                    and is_sentiment_analyzed
                    and has_supervisor_evaluation
                    and has_development_plan
                ),
            }
        )
    return rows, latest_approval


@login_required
@role_required("supervisor")
def dean_report_approval_queue(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "dean":
        messages.error(request, "Only deans can access report approvals.")
        return redirect("supervisor_dashboard")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)

    approval_rows, latest_approval = _build_dean_approval_rows(request.user, period)
    viewed_report_keys = _dean_viewed_report_keys(request)
    for row in approval_rows:
        row["is_viewed_for_approval"] = bool(
            period and f"{int(period.id)}:{int(row['teacher'].id)}" in viewed_report_keys
        )

    approved_count = sum(1 for row in approval_rows if row["is_approved"])
    pending_approval_count = max(len(approval_rows) - approved_count, 0)
    approval_rows.sort(
        key=lambda row: (
            2 if row["is_approved"] else 0 if row["is_ready_for_approval"] else 1,
            (row["teacher"].get_full_name() or row["teacher"].username or "").lower(),
        )
    )
    pagination = _paginate(request, approval_rows, page_param="approval_page")

    return render(
        request,
        "supervisor/dean_report_approvals.html",
        {
            "active": "report_approvals",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "approval_rows": pagination["rows"],
            "approval_count": pagination["total_rows"],
            "approval_approved_count": approved_count,
            "approval_pending_count": pending_approval_count,
            "latest_approval": latest_approval,
            **_prefixed_pagination_context(pagination, "approval"),
        },
    )
