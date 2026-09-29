from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render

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

    q = (request.GET.get("q") or "").strip()
    rows = EvaluationPeriod.objects.all().order_by("-is_open", "-start_date", "-id")
    if q:
        rows = rows.filter(
            Q(name__icontains=q)
            | Q(academic_year_ref__ay_name__icontains=q)
            | Q(semester_ref__semester_name__icontains=q)
        )
    pagination = _paginate(request, rows)
    rows = pagination["rows"]

    from ..views import _admin_template_for_request

    return render(request, _admin_template_for_request(request, "evaluation_period_list.html"),
        {
            "active": "period",
            "rows": rows,
            "q": q,
            **pagination,
            "pagination_label": "period",
            "pagination_aria_label": "Evaluation period pagination",
        },
    )


@login_required
def evaluation_period_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = EvaluationPeriodForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        obj = form.save()
        _ensure_period_questionnaire_assignments(obj, request.user)
        messages.success(request, "Evaluation period created successfully.")
        return redirect("evaluation_period_list")

    from ..views import _admin_template_for_request

    return render(request, _admin_template_for_request(request, "evaluation_period_add.html"),
        {
            "active": "period",
            "form": form,
        },
    )


@login_required
def evaluation_period_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(EvaluationPeriod, pk=pk)
    form = EvaluationPeriodForm(request.POST or None, instance=obj)

    if request.method == "POST" and form.is_valid():
        obj = form.save()
        _ensure_period_questionnaire_assignments(obj, request.user)
        messages.success(request, "Evaluation period updated successfully.")
        return redirect("evaluation_period_list")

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
def evaluation_period_toggle_open(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")
    if request.method != "POST":
        return redirect("evaluation_period_list")

    obj = get_object_or_404(EvaluationPeriod, pk=pk)
    opening_period = not obj.is_open
    if opening_period:
        _ensure_period_questionnaire_assignments(obj, request.user)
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
