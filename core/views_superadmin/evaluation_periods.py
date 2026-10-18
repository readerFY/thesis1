from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.http import JsonResponse
from django.urls import reverse

from ..forms import EvaluationPeriodForm
from ..models import EvaluationPeriod
from ..view_helpers.pagination import paginate as _paginate
from ..view_helpers.periods import period_label as _period_label
from ..view_helpers.questionnaires import ensure_period_questionnaire_assignments as _ensure_period_questionnaire_assignments
from ..view_helpers.questionnaires import questionnaire_assignment_errors_for_period as _questionnaire_assignment_errors_for_period
from ..view_helpers.roles import is_superadmin_role as _is_superadmin_role


@login_required
def evaluation_period_list(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    return _render_period_list(request)


def _render_period_list(request, bound_form=None, edit_period=None):
    q = (request.GET.get("q") or "").strip()
    rows = EvaluationPeriod.objects.prefetch_related("questionnaire_assignments__questionnaire_version").all().order_by("-is_open", "-start_date", "-id")
    if q:
        rows = rows.filter(
            Q(name__icontains=q)
            | Q(academic_year_ref__ay_name__icontains=q)
            | Q(semester_ref__semester_name__icontains=q)
        )
    pagination = _paginate(request, rows)
    rows = list(pagination["rows"])
    if edit_period and not any(row.pk == edit_period.pk for row in rows):
        rows.insert(0, edit_period)
    for row in rows:
        row.questionnaire_form = bound_form if edit_period and row.pk == edit_period.pk else EvaluationPeriodForm(instance=row, auto_id=f"period-{row.pk}-%s")
        selected = {a.evaluator_type: a.questionnaire_version for a in row.questionnaire_assignments.all()}
        row.student_questionnaire_version = selected.get("student")
        row.supervisor_questionnaire_version = selected.get("supervisor")

    from ..views import _admin_template_for_request

    return render(request, _admin_template_for_request(request, "evaluation_period_list.html"),
        {
            "add_form": bound_form if bound_form is not None and edit_period is None else EvaluationPeriodForm(auto_id="period-add-%s"),
            "open_period_modal": f"edit-period-{edit_period.pk}" if edit_period else ("add-period-modal" if bound_form is not None else ""),
            "active": "period",
            "q": q,
            **pagination,
            "rows": rows,
            "pagination_label": "period",
            "pagination_aria_label": "Evaluation period pagination",
        },
    )


@login_required
@transaction.atomic
def evaluation_period_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = EvaluationPeriodForm(request.POST if request.method == "POST" else None, auto_id="period-add-%s")

    if request.method == "POST" and form.is_valid():
        try:
            form.save(actor=request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "Evaluation period created successfully.")
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"redirect_url": reverse("evaluation_period_list")})
            return redirect("evaluation_period_list")

    if request.method == "POST":
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"errors": form.errors.get_json_data()}, status=400)
        if request.POST.get("_period_modal") == "1":
            return _render_period_list(request, bound_form=form)

    from ..views import _admin_template_for_request

    return render(request, _admin_template_for_request(request, "evaluation_period_add.html"),
        {
            "active": "period",
            "form": form,
        },
    )


@login_required
@transaction.atomic
def evaluation_period_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(EvaluationPeriod.objects.select_for_update(), pk=pk)
    form = EvaluationPeriodForm(request.POST if request.method == "POST" else None, instance=obj, auto_id=f"period-{obj.pk}-%s")

    if request.method == "POST" and form.is_valid():
        try:
            form.save(actor=request.user)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "Evaluation period updated successfully.")
            if request.headers.get("X-Requested-With") == "XMLHttpRequest":
                return JsonResponse({"redirect_url": reverse("evaluation_period_list")})
            return redirect("evaluation_period_list")

    if request.method == "POST":
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return JsonResponse({"errors": form.errors.get_json_data()}, status=400)
        if request.POST.get("_period_modal") == "1":
            return _render_period_list(request, bound_form=form, edit_period=obj)

    from ..views import _admin_template_for_request

    return render(request, _admin_template_for_request(request, "evaluation_period_edit.html"),
        {
            "active": "period",
            "form": form,
            "period_obj": obj,
        },
    )


@login_required
def evaluation_period_delete(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(EvaluationPeriod, pk=pk)

    if request.method == "POST":
        obj.delete()
        messages.success(request, "Evaluation period deleted successfully.")
        return redirect("evaluation_period_list")

    from ..views import _admin_template_for_request

    return render(request, _admin_template_for_request(request, "evaluation_period_delete.html"),
        {
            "active": "period",
            "object": obj,
        },
    )


@login_required
@transaction.atomic
def evaluation_period_toggle_open(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")
    if request.method != "POST":
        return redirect("evaluation_period_list")

    obj = get_object_or_404(EvaluationPeriod.objects.select_for_update(), pk=pk)
    opening_period = not obj.is_open
    if opening_period:
        validation_errors = _questionnaire_assignment_errors_for_period(obj)
        if validation_errors:
            messages.error(request, "Cannot open this period. " + " ".join(validation_errors))
            return redirect("evaluation_period_list")

    obj.is_open = not obj.is_open
    obj.save(update_fields=["is_open"])
    _ensure_period_questionnaire_assignments(obj, request.user)

    if obj.is_open:
        messages.success(request, f"{_period_label(obj)} is now OPEN.")
    else:
        messages.success(request, f"{_period_label(obj)} is now CLOSED.")

    return redirect("evaluation_period_list")
