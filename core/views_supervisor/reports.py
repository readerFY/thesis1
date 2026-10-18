from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from core.models import EvaluationPeriod, EvaluationReportApproval, UserProfile
from core.view_helpers.roles import role_of, role_required


def _build_ifer_data(*args, **kwargs):
    from core.views import _build_ifer_data as helper

    return helper(*args, **kwargs)


def _course_names_by_id(*args, **kwargs):
    from core.views import _course_names_by_id as helper

    return helper(*args, **kwargs)


def _dean_approvable_teachers(*args, **kwargs):
    from core.views import _dean_approvable_teachers as helper

    return helper(*args, **kwargs)


def _dean_report_view_key(*args, **kwargs):
    from core.views import _dean_report_view_key as helper

    return helper(*args, **kwargs)


def _dean_viewed_report_keys(*args, **kwargs):
    from core.views import _dean_viewed_report_keys as helper

    return helper(*args, **kwargs)


def _development_plan_for_teacher(*args, **kwargs):
    from core.views import _development_plan_for_teacher as helper

    return helper(*args, **kwargs)


def _mark_dean_report_viewed(*args, **kwargs):
    from core.views import _mark_dean_report_viewed as helper

    return helper(*args, **kwargs)


def _redirect_to_next_or_default(*args, **kwargs):
    from core.views import _redirect_to_next_or_default as helper

    return helper(*args, **kwargs)


def _release_evaluation_report(*args, **kwargs):
    from core.views import _release_evaluation_report as helper

    return helper(*args, **kwargs)


def _supervisor_type(*args, **kwargs):
    from core.views import _supervisor_type as helper

    return helper(*args, **kwargs)


def _teacher_evaluation_collection_complete(*args, **kwargs):
    from core.views import _teacher_evaluation_collection_complete as helper

    return helper(*args, **kwargs)


def _teacher_has_submitted_development_plan(*args, **kwargs):
    from core.views import _teacher_has_submitted_development_plan as helper

    return helper(*args, **kwargs)


def _teacher_sentiment_analysis_complete(*args, **kwargs):
    from core.views import _teacher_sentiment_analysis_complete as helper

    return helper(*args, **kwargs)


def _teacher_set_ready_for_report(*args, **kwargs):
    from core.views import _teacher_set_ready_for_report as helper

    return helper(*args, **kwargs)


def _teacher_supervisor_evaluation_status(*args, **kwargs):
    from core.views import _teacher_supervisor_evaluation_status as helper

    return helper(*args, **kwargs)


@login_required
@role_required("supervisor")
def supervisor_view_evaluation_report(request, teacher_id):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "dean":
        messages.error(request, "Only deans can access report approval preview.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    period_id = (request.GET.get("period") or "").strip()
    period = None
    if period_id.isdigit():
        period = EvaluationPeriod.objects.filter(id=int(period_id)).first()
    if not period:
        period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
    if not period:
        messages.error(request, "No evaluation period available for report preview.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    approvable_teacher = _dean_approvable_teachers(request.user, period).filter(id=teacher_id).first()
    if not approvable_teacher:
        messages.error(request, "This teacher is outside your approval scope.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    accept_header = (request.headers.get("accept") or "").lower()
    wants_json = is_ajax or "application/json" in accept_header

    if not _teacher_sentiment_analysis_complete(approvable_teacher, period):
        if wants_json:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "Report preview is available after the secretary runs sentiment analysis.",
                },
                status=409,
            )
        messages.error(request, "Report preview is available after the secretary runs sentiment analysis.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    _mark_dean_report_viewed(request, period.id, approvable_teacher.id)
    ifer = _build_ifer_data(approvable_teacher, period)
    supervisor_evaluation_status = _teacher_supervisor_evaluation_status(approvable_teacher, period)
    has_supervisor_evaluation = supervisor_evaluation_status["is_complete"]
    missing_course_names = _course_names_by_id(supervisor_evaluation_status["missing_course_ids"])
    missing_sef_courses = [missing_course_names[course_id] for course_id in sorted(missing_course_names)]
    is_collection_complete = _teacher_evaluation_collection_complete(approvable_teacher, period)
    is_set_ready = _teacher_set_ready_for_report(approvable_teacher, period)
    development_plan = _development_plan_for_teacher(approvable_teacher, period)
    has_development_plan = bool(development_plan and development_plan.status == "submitted")
    can_approve_report = is_set_ready and has_supervisor_evaluation and has_development_plan
    if not is_set_ready:
        approval_block_reason = "Waiting for the secretary to run sentiment analysis."
    elif not has_supervisor_evaluation:
        if missing_sef_courses:
            approval_block_reason = "Waiting for chairperson SEF evaluation from " + ", ".join(missing_sef_courses) + "."
        else:
            approval_block_reason = "Waiting for the chairperson to submit the SEF evaluation."
    elif not has_development_plan:
        approval_block_reason = "Waiting for the chairperson to submit the faculty evaluation and development plan."
    else:
        approval_block_reason = ""
    approval = (
        EvaluationReportApproval.objects.filter(teacher=approvable_teacher, period=period)
        .select_related("approved_by")
        .first()
    )

    next_url = (request.GET.get("next") or reverse("supervisor_dashboard")).strip()
    if not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse("supervisor_dashboard")

    approve_action_url = (
        f"{reverse('supervisor_approve_evaluation_report', args=[approvable_teacher.id])}"
        f"?{urlencode({'next': next_url})}"
    )

    def _class_section_label(offering):
        year_level = (getattr(offering, "year_level", "") or "").strip()
        section = (getattr(offering, "section", "") or "").strip()
        return f"{year_level}{section}" if (year_level or section) else "-"

    if wants_json:
        return JsonResponse(
            {
                "ok": True,
                "teacher_id": approvable_teacher.id,
                "teacher_name": approvable_teacher.get_full_name() or approvable_teacher.username,
                "period_id": period.id,
                "period_label": period.display_label,
                "overall_set_rating": round(ifer.get("overall_set_rating") or 0.0, 2),
                "sef_rating": round(ifer.get("sef_rating") or 0.0, 2),
                "numerical_rating": round(ifer.get("numerical_rating") or 0.0, 2),
                "descriptive_rating": ifer.get("descriptive_rating") or "",
                "total_students": int(ifer.get("total_students") or 0),
                "rows": [
                    {
                        "seq": row["seq"],
                        "course_code": row["offering"].course_code,
                        "course_name": row["offering"].course_name,
                        "class_section": _class_section_label(row["offering"]),
                        "semester": row["offering"].get_semester_display(),
                        "num_students": row["num_students"],
                        "avg_set_rating": round(row["avg_set_rating"] or 0.0, 2),
                        "weighted_set_score": round(row["weighted_set_score"] or 0.0, 2),
                    }
                    for row in ifer.get("rows", [])
                ],
                "sentiment_summary": ifer.get("sentiment_summary") or {},
                "aspect_summary": ifer.get("aspect_summary") or {},
                "comment_summaries": ifer.get("comment_summaries") or [],
                "student_comment_summaries": ifer.get("student_comment_summaries") or [],
                "supervisor_comment_summaries": ifer.get("supervisor_comment_summaries") or [],
                "anonymous_comments": [],
                "anonymous_comments_with_sentiment": [],
                "comments_by_subject": ifer.get("comments_by_subject") or [],
                "is_approved": bool(approval and approval.status == "approved"),
                "is_collection_complete": is_collection_complete,
                "is_set_ready": is_set_ready,
                "has_supervisor_evaluation": has_supervisor_evaluation,
                "missing_sef_courses": missing_sef_courses,
                "has_development_plan": has_development_plan,
                "development_plan": {
                    "areas_for_improvement": development_plan.areas_for_improvement,
                    "development_activities": development_plan.development_activities,
                    "action_plan": development_plan.action_plan,
                    "chairperson": (
                        development_plan.chairperson.get_full_name()
                        or development_plan.chairperson.username
                        if development_plan.chairperson
                        else ""
                    ),
                    "submitted_at": development_plan.submitted_at.strftime("%b %d, %Y %I:%M %p")
                    if development_plan.submitted_at
                    else "",
                } if development_plan else None,
                "can_approve": can_approve_report,
                "approval_block_reason": approval_block_reason,
                "approve_action_url": approve_action_url,
            }
        )

    return render(
        request,
        "supervisor/supervisor_report_preview.html",
        {
            "active": "dashboard",
            "teacher": approvable_teacher,
            "period": period,
            "ifer": ifer,
            "approval": approval,
            "is_collection_complete": is_collection_complete,
            "is_set_ready": is_set_ready,
            "has_supervisor_evaluation": has_supervisor_evaluation,
            "missing_sef_courses": missing_sef_courses,
            "development_plan": development_plan,
            "has_development_plan": has_development_plan,
            "can_approve": can_approve_report,
            "approval_block_reason": approval_block_reason,
            "next_url": next_url,
            "approve_action_url": approve_action_url,
        },
    )


@login_required
@role_required("supervisor")
def supervisor_approve_evaluation_report(request, teacher_id):
    if role_of(request.user) != "supervisor":
        return redirect("home")
    if request.method != "POST":
        return redirect("supervisor_dashboard")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "dean":
        messages.error(request, "Only deans can approve evaluation reports.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    period_id = (request.POST.get("period_id") or "").strip()
    period = None
    if period_id.isdigit():
        period = EvaluationPeriod.objects.filter(id=int(period_id)).first()
    if not period:
        period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
    if not period:
        messages.error(request, "No evaluation period available for approval.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    approvable_teacher = _dean_approvable_teachers(request.user, period).filter(id=teacher_id).first()
    if not approvable_teacher:
        messages.error(request, "This teacher is outside your approval scope.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    next_url = (request.GET.get("next") or reverse("supervisor_dashboard")).strip()
    if not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse("supervisor_dashboard")

    if not _teacher_set_ready_for_report(approvable_teacher, period):
        messages.error(
            request,
            "Reports can only be approved after the secretary runs sentiment analysis.",
        )
        return redirect(next_url)

    if not _teacher_sentiment_analysis_complete(approvable_teacher, period):
        messages.error(
            request,
            "Reports can only be approved after the secretary runs sentiment analysis.",
        )
        return redirect(next_url)

    supervisor_evaluation_status = _teacher_supervisor_evaluation_status(approvable_teacher, period)
    if not supervisor_evaluation_status["is_complete"]:
        missing_course_names = _course_names_by_id(supervisor_evaluation_status["missing_course_ids"])
        missing_label = ", ".join(
            missing_course_names[course_id]
            for course_id in sorted(missing_course_names)
        )
        message = (
            f"Reports can only be approved after chairperson SEF evaluations are submitted by: {missing_label}."
            if missing_label
            else "Reports can only be approved after all required chairperson SEF evaluations are submitted."
        )
        messages.error(
            request,
            message,
        )
        return redirect(next_url)

    if not _teacher_has_submitted_development_plan(approvable_teacher, period):
        messages.error(
            request,
            "Reports can only be approved after the chairperson submits the faculty evaluation and development plan.",
        )
        return redirect(next_url)

    viewed_key = _dean_report_view_key(period.id, approvable_teacher.id)
    if viewed_key not in _dean_viewed_report_keys(request):
        messages.error(
            request,
            "Please review the evaluation report contents before approving.",
        )
        preview_query = urlencode(
            {
                "period": str(period.id),
                "next": next_url,
            }
        )
        return redirect(
            f"{reverse('supervisor_view_evaluation_report', args=[approvable_teacher.id])}?{preview_query}"
        )

    with transaction.atomic():
        approval, _created = EvaluationReportApproval.objects.get_or_create(
            teacher=approvable_teacher,
            period=period,
        )
        approval.status = "approved"
        approval.approved_by = request.user
        approval.approved_at = timezone.now()
        approval.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
        _release_evaluation_report(approvable_teacher, period, request.user)

    teacher_name = approvable_teacher.get_full_name() or approvable_teacher.username
    messages.success(
        request,
        f"Evaluation report approved and released to {teacher_name} ({period.display_label}).",
    )
    if next_url:
        return redirect(next_url)
    return _redirect_to_next_or_default(request, "supervisor_dashboard")
