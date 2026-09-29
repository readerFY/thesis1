from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models.deletion import ProtectedError
from django.db.models import Count, Max
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from .forms import QuestionnaireQuestionForm
from .models import QuestionnaireQuestion, QuestionnaireVersion
from .questionnaire_defaults import (
    DEFAULT_STUDENT_SET_QUESTIONS,
    DEFAULT_SUPERVISOR_SEF_QUESTIONS,
    STUDENT_SET_SECTIONS,
)
from .view_helpers.pagination import paginate as _paginate
from .view_helpers.questionnaires import (
    duplicate_questionnaire_version,
    ensure_default_questionnaire_version,
    latest_published_questionnaire_version,
    next_questionnaire_version_number,
)
from .views import _admin_template_for_request
from .view_helpers.roles import is_secretary_role as _is_secretary_role


def _upsert_questionnaire_set(evaluator_type, records, default_section_descriptions=None, version=None):
    if default_section_descriptions is None:
        default_section_descriptions = {}
    if version is None:
        version = ensure_default_questionnaire_version(evaluator_type)

    used_ids = []

    for row in records:
        section = row.get("section", "").strip()
        section_description = row.get("section_description", "").strip()
        if not section_description:
            section_description = default_section_descriptions.get(section, "")

        candidates = QuestionnaireQuestion.objects.filter(
            evaluator_type=evaluator_type,
            questionnaire_version=version,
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
                questionnaire_version=version,
                section=section,
                section_description=section_description,
                text=row["text"].strip(),
                verification_guide=row.get("verification_guide", "").strip(),
                order=row["order"],
                is_active=True,
            )

        used_ids.append(obj.id)

    return used_ids


def _version_redirect(version):
    return f"{reverse('questionnaire_list')}?type={version.evaluator_type}&version={version.questionnaire_version_id}"


def _selected_questionnaire_version(request, evaluator_type):
    versions = QuestionnaireVersion.objects.filter(evaluator_type=evaluator_type).order_by(
        "-version_number",
        "-questionnaire_version_id",
    )
    version_id = (request.GET.get("version") or "").strip()
    if version_id.isdigit():
        selected = versions.filter(questionnaire_version_id=int(version_id)).first()
        if selected:
            return selected
    draft = versions.filter(status="draft").first()
    if draft:
        return draft
    return latest_published_questionnaire_version(evaluator_type) or ensure_default_questionnaire_version(evaluator_type)


def _create_cmo_draft(evaluator_type, records, actor, default_section_descriptions=None):
    title_prefix = "SET CMO" if evaluator_type == "student" else "SEF CMO"
    version = QuestionnaireVersion.objects.create(
        evaluator_type=evaluator_type,
        version_number=next_questionnaire_version_number(evaluator_type),
        title=f"{title_prefix} Draft Version",
        description="Draft created from CMO default questionnaire items.",
        status="draft",
        created_by=actor,
    )
    _upsert_questionnaire_set(
        evaluator_type=evaluator_type,
        records=records,
        default_section_descriptions=default_section_descriptions,
        version=version,
    )
    return version


def _active_duplicate_orders(version):
    return (
        QuestionnaireQuestion.objects.filter(questionnaire_version=version, is_active=True)
        .values("order")
        .annotate(total=Count("id"))
        .filter(total__gt=1)
        .values_list("order", flat=True)
    )


def _draft_question_number_exists(version, order, exclude_pk=None):
    qs = QuestionnaireQuestion.objects.filter(
        questionnaire_version=version,
        order=order,
        is_active=True,
    )
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.exists()


@login_required
def questionnaire_list(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    evaluator_type = (request.GET.get("type") or "student").strip().lower()
    valid_types = {"student", "supervisor"}
    if evaluator_type not in valid_types:
        evaluator_type = "student"

    version = _selected_questionnaire_version(request, evaluator_type)
    versions = QuestionnaireVersion.objects.filter(evaluator_type=evaluator_type).order_by(
        "-version_number",
        "-questionnaire_version_id",
    )
    rows = QuestionnaireQuestion.objects.filter(
        evaluator_type=evaluator_type,
        questionnaire_version=version,
    ).order_by("order", "id")
    next_question_order = (
        QuestionnaireQuestion.objects.filter(
            evaluator_type=evaluator_type,
            questionnaire_version=version,
        ).aggregate(next_order=Max("order"))["next_order"]
        or 0
    ) + 1
    pagination = _paginate(request, rows)
    rows = pagination["rows"]
    return render(
        request,
        _admin_template_for_request(request, "questionnaire_list.html"),
        {
            "active": "questionnaire",
            "current_type": evaluator_type,
            "questionnaire_version": version,
            "questionnaire_versions": versions,
            "can_edit_questionnaire": version.status == "draft",
            "next_question_order": next_question_order,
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

    student_version = _create_cmo_draft(
        evaluator_type="student",
        records=DEFAULT_STUDENT_SET_QUESTIONS,
        actor=request.user,
        default_section_descriptions=STUDENT_SET_SECTIONS,
    )
    supervisor_version = _create_cmo_draft(
        evaluator_type="supervisor",
        records=DEFAULT_SUPERVISOR_SEF_QUESTIONS,
        actor=request.user,
        default_section_descriptions=STUDENT_SET_SECTIONS,
    )

    messages.success(
        request,
        "CMO default questionnaires were created as draft versions. Review and publish before use.",
    )
    return redirect(_version_redirect(student_version))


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
        version = _selected_questionnaire_version(request, initial_type)
        if version.status != "draft":
            messages.error(request, "Published questionnaire versions are locked. Duplicate the version to create a draft before editing.")
            return redirect(_version_redirect(version))
        obj.created_by = request.user
        obj.evaluator_type = version.evaluator_type
        obj.questionnaire_version = version
        obj.is_active = True
        if obj.evaluator_type == "student":
            obj.verification_guide = ""
        if _draft_question_number_exists(version, obj.order):
            messages.error(request, f"Question number {obj.order} already exists in this draft.")
            return redirect(_version_redirect(version))
        obj.save()
        messages.success(request, "Question added to questionnaire.")
        return redirect(_version_redirect(version))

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
    version = obj.questionnaire_version
    if version and version.status != "draft":
        messages.error(request, "Published questionnaire versions are locked. Duplicate the version to create a draft before editing.")
        return redirect(_version_redirect(version))
    form = QuestionnaireQuestionForm(request.POST or None, instance=obj)

    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        if version:
            obj.evaluator_type = version.evaluator_type
            obj.questionnaire_version = version
        obj.is_active = True
        if obj.evaluator_type == "student":
            obj.verification_guide = ""
        if version and _draft_question_number_exists(version, obj.order, exclude_pk=obj.pk):
            messages.error(request, f"Question number {obj.order} already exists in this draft.")
            return redirect(_version_redirect(version))
        obj.save()
        messages.success(request, "Question updated successfully.")
        return redirect(_version_redirect(obj.questionnaire_version) if obj.questionnaire_version else f"{reverse('questionnaire_list')}?type={obj.evaluator_type}")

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
    version = obj.questionnaire_version
    if version and version.status != "draft":
        messages.error(request, "Published questionnaire versions are locked. Duplicate the version to create a draft before deleting questions.")
        return redirect(_version_redirect(version))

    if request.method == "POST":
        evaluator_type = obj.evaluator_type
        try:
            obj.delete()
        except ProtectedError:
            messages.error(
                request,
                "This question already has recorded responses and cannot be deleted. Mark it inactive in a draft version instead.",
            )
            if version:
                return redirect(_version_redirect(version))
            return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")
        messages.success(request, "Question deleted successfully.")
        if version:
            return redirect(_version_redirect(version))
        return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")

    return render(
        request,
        _admin_template_for_request(request, "questionnaire_delete.html"),
        {
            "active": "questionnaire",
            "object": obj,
        },
    )


@login_required
def questionnaire_version_duplicate(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")
    if request.method != "POST":
        return redirect("questionnaire_list")

    source = get_object_or_404(QuestionnaireVersion, pk=pk)
    draft = duplicate_questionnaire_version(source, actor=request.user)
    messages.success(request, f"{source.title} was duplicated as {draft.title}.")
    return redirect(_version_redirect(draft))


@login_required
def questionnaire_version_cancel_draft(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")
    if request.method != "POST":
        return redirect("questionnaire_list")

    version = get_object_or_404(QuestionnaireVersion, pk=pk)
    evaluator_type = version.evaluator_type
    if version.status != "draft":
        messages.error(request, "Only draft questionnaire versions can be cancelled.")
        return redirect(_version_redirect(version))

    fallback = latest_published_questionnaire_version(evaluator_type)
    try:
        QuestionnaireQuestion.objects.filter(questionnaire_version=version).delete()
        version.delete()
    except ProtectedError:
        messages.error(
            request,
            "This draft cannot be cancelled because it is already referenced by recorded data.",
        )
        return redirect(_version_redirect(version))

    messages.success(request, "Draft questionnaire version cancelled.")
    if fallback:
        return redirect(_version_redirect(fallback))
    return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")


@login_required
def questionnaire_version_publish(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")
    if request.method != "POST":
        return redirect("questionnaire_list")

    version = get_object_or_404(QuestionnaireVersion, pk=pk)
    if version.status != "draft":
        messages.info(request, "Only draft questionnaire versions can be published.")
        return redirect(_version_redirect(version))

    active_count = QuestionnaireQuestion.objects.filter(questionnaire_version=version, is_active=True).count()
    if active_count == 0:
        messages.error(request, "Add at least one active question before publishing this questionnaire version.")
        return redirect(_version_redirect(version))

    duplicate_orders = list(_active_duplicate_orders(version))
    if duplicate_orders:
        shown = ", ".join(str(order) for order in duplicate_orders[:5])
        messages.error(request, f"Resolve duplicate active display order(s) before publishing: {shown}.")
        return redirect(_version_redirect(version))

    version.status = "published"
    version.published_by = request.user
    version.published_at = timezone.now()
    version.save(update_fields=["status", "published_by", "published_at", "updated_at"])
    messages.success(request, f"{version.title} was published and locked.")
    return redirect(_version_redirect(version))
