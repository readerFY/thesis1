from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from core.view_helpers.roles import access_required
from core.views import (
    _build_ifer_data,
    _build_teacher_subject_rows,
    _can_access_teacher_panel,
    _development_plan_for_teacher,
    _selected_released_report,
)


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_ifer_report(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    (
        period,
        selected_release,
        released_reports,
        released_period_options,
    ) = _selected_released_report(request, request.user)

    ifer = _build_ifer_data(request.user, period) if period else None
    development_plan = _development_plan_for_teacher(request.user, period) if period and selected_release else None
    subject_rows = _build_teacher_subject_rows(request.user, period) if period and selected_release else []
    selected_release_sender = ""
    if selected_release and selected_release.sent_by:
        sender_name = selected_release.sent_by.get_full_name() or selected_release.sent_by.username
        selected_release_sender = f" by {sender_name}"
    return render(
        request,
        "teacher/teacher_ifer_report.html",
        {
            "active": "reports",
            "period": period,
            "ifer": ifer,
            "development_plan": development_plan,
            "subject_rows": subject_rows,
            "selected_release": selected_release,
            "selected_release_sender": selected_release_sender,
            "released_reports": released_reports,
            "released_period_options": released_period_options,
            "selected_period_id": str(period.id) if period else "",
        },
    )
