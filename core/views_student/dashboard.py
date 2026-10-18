from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from core.models import EvaluationCode, EvaluationPeriod, Feedback, StudentEnrollment
from core.view_helpers.pagination import paginate as _paginate
from core.view_helpers.pagination import prefixed_pagination_context as _prefixed_pagination_context
from core.view_helpers.periods import sort_periods as _sort_periods
from core.view_helpers.roles import role_of, role_required


@login_required
@role_required("student")
def student_dashboard(request):
    if role_of(request.user) != "student":
        return redirect("home")

    open_periods = _sort_periods(EvaluationPeriod.objects.filter(is_open=True))
    period = open_periods[0] if open_periods else None

    if request.method == "POST" and (request.POST.get("action") == "enroll_code" or request.POST.get("code")):
        code_value = (request.POST.get("code") or "").strip().upper()

        code = (
            EvaluationCode.objects.filter(
                code_value__iexact=code_value,
                is_active=True,
            )
            .select_related("offering", "period")
            .first()
        )

        if not code:
            messages.error(request, "Invalid or inactive code.")
            return redirect("student_dashboard")

        if not code.period.is_open:
            messages.error(request, "Evaluation period is closed.")
            return redirect("student_dashboard")

        enrollment, created = StudentEnrollment.objects.get_or_create(
            student=request.user,
            offering=code.offering,
            period=code.period,
        )
        if created:
            messages.success(request, "Subject added successfully!")
        elif enrollment.is_submitted:
            messages.warning(request, "You already submitted this subject for the selected period.")
        else:
            messages.info(request, "This subject is already in your evaluation list.")
        return redirect("student_dashboard")

    submission_history = list(
        Feedback.objects.filter(
            student=request.user,
            evaluator_role="student",
        )
        .select_related("offering", "period", "teacher")
        .order_by("-id")
    )
    submission_count = len(submission_history)
    latest_submission = submission_history[0] if submission_history else None
    current_period_submissions = [
        submission for submission in submission_history if period and submission.period_id == period.id
    ]
    kpi_submission_count = len(current_period_submissions)
    submission_period_groups = []
    submission_period_groups_by_key = {}
    for submission in submission_history:
        period_key = submission.period_id or "none"
        if period_key not in submission_period_groups_by_key:
            group = {
                "period": submission.period,
                "period_label": submission.period.display_label if submission.period else "No Period",
                "items": [],
                "count": 0,
            }
            submission_period_groups_by_key[period_key] = group
            submission_period_groups.append(group)
        submission_period_groups_by_key[period_key]["items"].append(submission)
        submission_period_groups_by_key[period_key]["count"] += 1

    enrollments_qs = StudentEnrollment.objects.filter(
        student=request.user,
        is_submitted=False,
    ).select_related("offering", "offering__teacher", "offering__teacher__userprofile", "period")
    kpi_pending_count = enrollments_qs.filter(period=period).count() if period else 0
    pending_count = enrollments_qs.count()
    available_pending_count = enrollments_qs.filter(period__is_open=True).count()
    enrollments = enrollments_qs.order_by(
        "-period__is_open",
        "-period__start_date",
        "-period__id",
        "offering__subject__subject_code",
        "offering__id",
    )
    enrollment_pagination = _paginate(request, list(enrollments), page_param="pending_page")

    return render(
        request,
        "student/student_dashboard.html",
        {
            "active": "dashboard",
            "period": period,
            "open_periods": open_periods,
            "open_period_count": len(open_periods),
            "submission_history": submission_history,
            "submission_period_groups": submission_period_groups,
            "submission_count": submission_count,
            "latest_submission": latest_submission,
            "kpi_submission_count": kpi_submission_count,
            "kpi_pending_count": kpi_pending_count,
            "pending_count": pending_count,
            "available_pending_count": available_pending_count,
            "enrollments": enrollment_pagination["rows"],
            **_prefixed_pagination_context(enrollment_pagination, "pending"),
        },
    )


@login_required
@role_required("student")
def student_enter_code(request):
    if role_of(request.user) != "student":
        return redirect("home")
    return redirect("student_dashboard")
