from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from .forms import QuestionnaireQuestionForm
from .models import QuestionnaireQuestion
from .questionnaire_defaults import (
    DEFAULT_STUDENT_SET_QUESTIONS,
    DEFAULT_SUPERVISOR_SEF_QUESTIONS,
    STUDENT_SET_SECTIONS,
)
from .view_helpers.pagination import paginate as _paginate
from .views import _admin_template_for_request
from .view_helpers.roles import is_secretary_role as _is_secretary_role


def _upsert_questionnaire_set(evaluator_type, records, default_section_descriptions=None):
    if default_section_descriptions is None:
        default_section_descriptions = {}

    used_ids = []

    for row in records:
        section = row.get("section", "").strip()
        section_description = row.get("section_description", "").strip()
        if not section_description:
            section_description = default_section_descriptions.get(section, "")

        candidates = QuestionnaireQuestion.objects.filter(
            evaluator_type=evaluator_type,
            order=row["order"],
        ).order_by("id")

        if candidates.exists():
            obj = candidates.first()
            obj.section = section
            obj.section_description = section_description
            obj.text = row["text"].strip()
            obj.verification_guide = row.get("verification_guide", "").strip()
            obj.is_active = True
            obj.save()

            extra_ids = list(candidates.values_list("id", flat=True))[1:]
            if extra_ids:
                QuestionnaireQuestion.objects.filter(id__in=extra_ids).update(is_active=False)
        else:
            obj = QuestionnaireQuestion.objects.create(
                evaluator_type=evaluator_type,
                section=section,
                section_description=section_description,
                text=row["text"].strip(),
                verification_guide=row.get("verification_guide", "").strip(),
                order=row["order"],
                is_active=True,
            )

        used_ids.append(obj.id)

    return used_ids


@login_required
def questionnaire_list(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    evaluator_type = (request.GET.get("type") or "student").strip().lower()
    valid_types = {"student", "supervisor"}
    if evaluator_type not in valid_types:
        evaluator_type = "student"

    rows = QuestionnaireQuestion.objects.filter(evaluator_type=evaluator_type).order_by("order", "id")
    pagination = _paginate(request, rows)
    rows = pagination["rows"]
    return render(
        request,
        _admin_template_for_request(request, "questionnaire_list.html"),
        {
            "active": "questionnaire",
            "current_type": evaluator_type,
            "rows": rows,
            **pagination,
            "pagination_label": "question",
            "pagination_aria_label": "Questionnaire pagination",
        },
    )


@login_required
def questionnaire_load_cmo_defaults(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect("questionnaire_list")

    student_ids = _upsert_questionnaire_set(
        evaluator_type="student",
        records=DEFAULT_STUDENT_SET_QUESTIONS,
        default_section_descriptions=STUDENT_SET_SECTIONS,
    )
    supervisor_ids = _upsert_questionnaire_set(
        evaluator_type="supervisor",
        records=DEFAULT_SUPERVISOR_SEF_QUESTIONS,
        default_section_descriptions=STUDENT_SET_SECTIONS,
    )

    QuestionnaireQuestion.objects.filter(evaluator_type="student").exclude(id__in=student_ids).update(is_active=False)
    QuestionnaireQuestion.objects.filter(evaluator_type="supervisor").exclude(id__in=supervisor_ids).update(is_active=False)

    messages.success(
        request,
        "CMO Annex A (Student SET) and Annex B (Supervisor SEF) questionnaires were loaded successfully.",
    )
    return redirect("questionnaire_list")


@login_required
def questionnaire_add(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    initial_type = (request.GET.get("type") or "student").strip().lower()
    if initial_type not in {"student", "supervisor"}:
        initial_type = "student"

    form = QuestionnaireQuestionForm(
        request.POST or None,
        initial={"evaluator_type": initial_type},
    )

    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.created_by = request.user
        obj.save()
        messages.success(request, "Question added to questionnaire.")
        return redirect(f"{reverse('questionnaire_list')}?type={obj.evaluator_type}")

    if request.method == "POST" and request.POST.get("_from_modal") == "1":
        errors = []
        for field_errors in form.errors.values():
            errors.extend(field_errors)
        if errors:
            messages.error(
                request,
                "Unable to add question: " + " | ".join(str(err) for err in errors[:4]),
            )
        else:
            messages.error(request, "Unable to add question. Please check the form values.")
        return redirect(f"{reverse('questionnaire_list')}?type={initial_type}&open_add=1")

    return render(
        request,
        _admin_template_for_request(request, "questionnaire_add.html"),
        {
            "active": "questionnaire",
            "form": form,
        },
    )


@login_required
def questionnaire_edit(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")

    obj = get_object_or_404(QuestionnaireQuestion, pk=pk)
    form = QuestionnaireQuestionForm(request.POST or None, instance=obj)

    if request.method == "POST" and form.is_valid():
        obj = form.save()
        messages.success(request, "Question updated successfully.")
        return redirect(f"{reverse('questionnaire_list')}?type={obj.evaluator_type}")

    return render(
        request,
        _admin_template_for_request(request, "questionnaire_edit.html"),
        {
            "active": "questionnaire",
            "form": form,
            "question": obj,
        },
    )


@login_required
def questionnaire_delete(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")

    obj = get_object_or_404(QuestionnaireQuestion, pk=pk)

    if request.method == "POST":
        evaluator_type = obj.evaluator_type
        obj.delete()
        messages.success(request, "Question deleted successfully.")
        return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")

    return render(
        request,
        _admin_template_for_request(request, "questionnaire_delete.html"),
        {
            "active": "questionnaire",
            "object": obj,
        },
    )
