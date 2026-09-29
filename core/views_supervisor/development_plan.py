from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from core.forms import FacultyDevelopmentPlanForm
from core.models import EvaluationPeriod, FacultyDevelopmentPlan, UserProfile
from core.report_docx_exports import build_annex_docx_context, render_annex_docx
from core.view_helpers.pagination import (
    paginate as _paginate,
    prefixed_pagination_context as _prefixed_pagination_context,
)
from core.view_helpers.periods import (
    period_filter_options as _period_filter_options,
    select_period_from_list as _select_period_from_list,
    sort_periods as _sort_periods,
)
from core.view_helpers.reports import report_filename as _report_filename
from core.view_helpers.roles import role_of, role_required


def _build_ifer_data(*args, **kwargs):
    from core.views import _build_ifer_data as helper

    return helper(*args, **kwargs)


def _development_plan_rows_for_supervisor(*args, **kwargs):
    from core.views import _development_plan_rows_for_supervisor as helper

    return helper(*args, **kwargs)


def _development_plan_targets_for_supervisor(*args, **kwargs):
    from core.views import _development_plan_targets_for_supervisor as helper

    return helper(*args, **kwargs)


def _supervisor_type(*args, **kwargs):
    from core.views import _supervisor_type as helper

    return helper(*args, **kwargs)


def _teacher_has_supervisor_evaluation(*args, **kwargs):
    from core.views import _teacher_has_supervisor_evaluation as helper

    return helper(*args, **kwargs)


def _teacher_sentiment_analysis_complete(*args, **kwargs):
    from core.views import _teacher_sentiment_analysis_complete as helper

    return helper(*args, **kwargs)


def _teacher_set_ready_for_report(*args, **kwargs):
    from core.views import _teacher_set_ready_for_report as helper

    return helper(*args, **kwargs)


@login_required
@role_required("supervisor")
def supervisor_development_plan_list(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    supervisor_type = _supervisor_type(profile)
    if supervisor_type not in {"chairperson", "dean"}:
        messages.error(request, "Only chairpersons and deans can access evaluation and development plans.")
        return redirect("supervisor_dashboard")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    _target_qs, target_label, target_plural = _development_plan_targets_for_supervisor(request.user, period)
    rows = [
        row
        for row in _development_plan_rows_for_supervisor(request.user, period)
        if not row["is_submitted"]
    ]
    pagination = _paginate(request, rows, page_param="plan_page")

    return render(
        request,
        "supervisor/development_plan_list.html",
        {
            "active": "annex_d",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "development_plan_rows": pagination["rows"],
            "target_label": target_label,
            "target_plural": target_plural,
            **_prefixed_pagination_context(pagination, "plan"),
        },
    )


@login_required
@role_required("supervisor")
def supervisor_development_plan(request, teacher_id):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    supervisor_type = _supervisor_type(profile)
    if supervisor_type not in {"chairperson", "dean"}:
        messages.error(request, "Only chairpersons and deans can create evaluation and development plans.")
        return redirect("supervisor_dashboard")

    period_id = ((request.POST.get("period_id") or "").strip() or (request.GET.get("period") or "").strip())
    period = EvaluationPeriod.objects.filter(id=int(period_id)).first() if period_id.isdigit() else None
    if not period:
        period_options = _sort_periods(EvaluationPeriod.objects.all())
        period, _, _ = _select_period_from_list(period_options, request)
    if not period:
        messages.error(request, "Please select an evaluation period before creating a development plan.")
        return redirect("supervisor_dashboard")

    target_teachers, target_label, _target_plural = _development_plan_targets_for_supervisor(request.user, period)
    teacher = target_teachers.filter(id=teacher_id).first()
    if not teacher:
        messages.error(request, f"This {target_label} is outside your development plan scope.")
        return redirect("supervisor_dashboard")

    if not _teacher_set_ready_for_report(teacher, period):
        messages.error(request, "The development plan can be created after the secretary runs sentiment analysis.")
        return redirect(f"{reverse('supervisor_dashboard')}?period={period.id}")

    if not _teacher_has_supervisor_evaluation(teacher, period):
        messages.error(
            request,
            "The development plan can be created after all required supervisor SEF evaluations are submitted.",
        )
        return redirect(f"{reverse('supervisor_dashboard')}?period={period.id}")

    if not _teacher_sentiment_analysis_complete(teacher, period):
        messages.error(request, "The development plan can be created after the secretary runs sentiment analysis.")
        return redirect(f"{reverse('supervisor_dashboard')}?period={period.id}")

    plan, _created = FacultyDevelopmentPlan.objects.get_or_create(
        teacher=teacher,
        period=period,
        defaults={
            "chairperson": request.user,
        },
    )
    if plan.chairperson_id is None:
        plan.chairperson = request.user
        plan.save(update_fields=["chairperson", "updated_at"])

    default_back_url = f"{reverse('supervisor_development_plan_list')}?period={period.id}"
    requested_next = (request.GET.get("next") or request.POST.get("next") or "").strip()
    back_url = default_back_url
    if requested_next and url_has_allowed_host_and_scheme(
        requested_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        back_url = requested_next

    ifer = _build_ifer_data(teacher, period)
    form = FacultyDevelopmentPlanForm(request.POST or None, instance=plan)
    is_plan_submitted = plan.status == "submitted"
    if is_plan_submitted:
        for field in form.fields.values():
            field.disabled = True

    if request.method == "POST" and is_plan_submitted:
        messages.info(request, "Submitted development plans are locked and can no longer be edited.")
        return redirect(back_url)

    if request.method == "POST" and form.is_valid():
        plan = form.save(commit=False)
        plan.teacher = teacher
        plan.period = period
        plan.chairperson = request.user
        plan.status = "submitted"
        plan.submitted_at = timezone.now()
        plan.save()
        messages.success(request, "Faculty evaluation and development plan submitted successfully.")
        return redirect(f"{reverse('supervisor_development_plan_list')}?period={period.id}")

    return render(
        request,
        "supervisor/development_plan_form.html",
        {
            "active": "annex_d",
            "teacher": teacher,
            "period": period,
            "ifer": ifer,
            "plan": plan,
            "form": form,
            "back_url": back_url,
            "is_plan_submitted": is_plan_submitted,
            "target_label": target_label,
        },
    )


@login_required
@role_required("supervisor")
def supervisor_development_plan_download(request, teacher_id):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    supervisor_type = _supervisor_type(profile)
    if supervisor_type not in {"chairperson", "dean"}:
        messages.error(request, "Only chairpersons and deans can download development plans.")
        return redirect("supervisor_dashboard")

    period_id = (request.GET.get("period") or "").strip()
    annex = (request.GET.get("annex") or "c").strip().lower()
    if annex not in {"c", "d"}:
        messages.error(request, "Please choose an evaluation report document to download.")
        return redirect(f"{reverse('supervisor_dashboard')}?view=history")

    plan = get_object_or_404(
        FacultyDevelopmentPlan.objects.select_related("teacher", "period", "chairperson"),
        teacher_id=teacher_id,
        chairperson=request.user,
        period_id=period_id if period_id.isdigit() else None,
        status="submitted",
    )
    ifer = _build_ifer_data(plan.teacher, plan.period)
    context = build_annex_docx_context(
        plan.teacher,
        plan.period,
        ifer,
        development_plan=plan,
    )
    content = render_annex_docx(annex, context)
    response = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    filename_prefix = (
        "individual_faculty_evaluation_report"
        if annex == "c"
        else "faculty_evaluation_and_development_acknowledgment_form"
    )
    response["Content-Disposition"] = f'attachment; filename="{_report_filename(filename_prefix, plan.period, "docx")}"'
    return response
