from django.contrib.auth.decorators import login_required
from django.db.models import Avg
from django.shortcuts import redirect, render

from core.models import EvaluationReportRelease, Feedback
from core.view_helpers.comments import collect_all_anonymous_comments as _collect_all_anonymous_comments
from core.view_helpers.periods import period_filter_options as _period_filter_options
from core.view_helpers.periods import select_period_from_list as _select_period_from_list
from core.view_helpers.roles import access_required
from core.views import (
    _can_access_teacher_panel,
    _descriptive_rating_for_score,
    _teacher_available_periods,
    _teacher_code_overview,
)


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_dashboard(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    available_periods = _teacher_available_periods(request.user)
    selected_period, selected_year, selected_semester = _select_period_from_list(available_periods, request)
    year_options, semester_options = _period_filter_options(available_periods)

    context = _teacher_code_overview(request.user, period=selected_period)
    period = context["period"]

    report_release = (
        EvaluationReportRelease.objects.filter(
            teacher=request.user,
            period=period,
        ).select_related("sent_by")
        .first()
        if period
        else None
    )

    can_view_ratings = bool(period and report_release)
    context["dashboard_comments"] = []
    if can_view_ratings:
        set_qs = Feedback.objects.filter(
            teacher=request.user,
            evaluator_role="student",
            period=period,
            computed_rating__gt=0,
        )
        sef_qs = Feedback.objects.filter(
            teacher=request.user,
            evaluator_role="supervisor",
            period=period,
            computed_rating__gt=0,
        )
        overall_set_rating = set_qs.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
        overall_sef_rating = sef_qs.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
        numerical_rating = (overall_set_rating * 0.60) + (overall_sef_rating * 0.40)
        context["overall_set_rating"] = overall_set_rating
        context["overall_sef_rating"] = overall_sef_rating
        context["numerical_rating"] = numerical_rating
        context["descriptive_rating"] = _descriptive_rating_for_score(numerical_rating)
        context["set_responses"] = set_qs.count()
        context["sef_responses"] = sef_qs.count()
        context["rating_status_message"] = ""
        context["dashboard_comments"] = _collect_all_anonymous_comments(set_qs)
    elif not period:
        context["overall_set_rating"] = None
        context["overall_sef_rating"] = None
        context["numerical_rating"] = None
        context["descriptive_rating"] = None
        context["set_responses"] = 0
        context["sef_responses"] = 0
        context["class_rating_chart_labels"] = []
        context["class_rating_chart_values"] = []
        context["class_rating_chart_responses"] = []
        context["rating_status_message"] = (
            "Ratings are not available yet. No active evaluation period is open or the period has already ended."
        )
    else:
        context["overall_set_rating"] = None
        context["overall_sef_rating"] = None
        context["numerical_rating"] = None
        context["descriptive_rating"] = None
        context["set_responses"] = 0
        context["sef_responses"] = 0
        context["class_rating_chart_labels"] = []
        context["class_rating_chart_values"] = []
        context["class_rating_chart_responses"] = []
        context["rating_status_message"] = (
            "Ratings are not available yet. Waiting for the secretary to release your evaluation report."
        )

    context["can_view_ratings"] = can_view_ratings
    context["report_release"] = report_release
    context["selected_academic_year"] = selected_year
    context["selected_semester"] = selected_semester
    context["period_year_options"] = year_options
    context["period_semester_options"] = semester_options
    context["period_options"] = available_periods
    context["selected_period_id"] = str(period.id) if period else ""
    context["active"] = "dashboard"
    return render(request, "teacher/teacher_dashboard.html", context)
