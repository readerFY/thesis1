from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models.deletion import ProtectedError
from django.db.models import Count, Max
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from .forms import QuestionnaireQuestionForm
from .models import (
    EvaluationPeriodQuestionnaire,
    QuestionnaireQuestion,
    QuestionnaireResponse,
    QuestionnaireVersion,
)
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
from .view_helpers.roles import (
    is_secretary_role as _is_secretary_role,
    is_superadmin_role as _is_superadmin_role,
)


def _can_manage_questionnaires(user):
    return _is_superadmin_role(user) or _is_secretary_role(user)


def _can_manage_draft(user, version):
    if _is_superadmin_role(user):
        return True
    return bool(
        _is_secretary_role(user)
        and version
        and version.status == "draft"
        and version.created_by_id == user.pk
    )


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


def _draft_modal_redirect(version):
    return f"{reverse('questionnaire_list')}?type={version.evaluator_type}&draft={version.questionnaire_version_id}&open_draft=1"


def _questionnaire_version_can_delete(version):
    if not version or version.status != "published":
        return False
    if (
        QuestionnaireVersion.objects.filter(
            evaluator_type=version.evaluator_type,
            status="published",
        ).count()
        <= 1
    ):
        return False
    if EvaluationPeriodQuestionnaire.objects.filter(questionnaire_version=version).exists():
        return False
    return not QuestionnaireResponse.objects.filter(question__questionnaire_version=version).exists()


def _selected_questionnaire_version(request, evaluator_type):
    versions = QuestionnaireVersion.objects.filter(evaluator_type=evaluator_type).order_by(
        "-version_number",
        "-questionnaire_version_id",
    )
    version_id = (request.GET.get("version") or "").strip()
    if version_id.isdigit():
        selected = versions.filter(questionnaire_version_id=int(version_id)).first()
        if selected and selected.status == "published":
            return selected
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
def questionnaire_version_preview(request, pk):
    if not _is_superadmin_role(request.user):
        raise PermissionDenied("Only superadmin can preview questionnaire versions.")
    version = get_object_or_404(QuestionnaireVersion, pk=pk, status__in=["published", "archived"])
    return render(request, "superadmin/questionnaire_preview.html", {
        "active": "period", "version": version,
        "questions": version.questions.filter(is_active=True).order_by("order", "id"),
    })


@login_required
def questionnaire_list(request):
    if not _can_manage_questionnaires(request.user):
        raise PermissionDenied("Only Superadmin and Secretaries can manage questionnaires.")

    evaluator_type = (request.GET.get("type") or "student").strip().lower()
    valid_types = {"student", "supervisor"}
    if evaluator_type not in valid_types:
        evaluator_type = "student"

    version = _selected_questionnaire_version(request, evaluator_type)
    versions = QuestionnaireVersion.objects.filter(
        evaluator_type=evaluator_type,
        status="published",
    ).order_by(
        "-version_number",
        "-questionnaire_version_id",
    )
    rows = QuestionnaireQuestion.objects.filter(
        evaluator_type=evaluator_type,
        questionnaire_version=version,
    ).order_by("order", "id")
    active_draft = None
    draft_rows = []
    draft_id = (request.GET.get("draft") or "").strip()
    if draft_id.isdigit():
        active_draft = QuestionnaireVersion.objects.filter(
            pk=int(draft_id),
            evaluator_type=evaluator_type,
            status="draft",
        ).first()
        if active_draft and not _can_manage_draft(request.user, active_draft):
            active_draft = None
        if active_draft:
            draft_rows = list(
                QuestionnaireQuestion.objects.filter(
                    evaluator_type=evaluator_type,
                    questionnaire_version=active_draft,
                ).order_by("order", "id")
            )
    if active_draft is None:
        active_draft = _unfinished_questionnaire_draft(request, evaluator_type)
        if active_draft:
            draft_rows = list(active_draft.questions.order_by("order", "id"))
    next_question_order = (
        QuestionnaireQuestion.objects.filter(
            evaluator_type=evaluator_type,
            questionnaire_version=active_draft or version,
        ).aggregate(next_order=Max("order"))["next_order"]
        or 0
    ) + 1
    pagination = _paginate(request, rows)
    rows = pagination["rows"]
    return render(
        request,
        "superadmin/questionnaire_list.html",
        {
            "active": "questionnaire",
            "current_type": evaluator_type,
            "questionnaire_version": version,
            "questionnaire_versions": versions,
            "published_template_versions": versions,
            "can_edit_questionnaire": version.status == "draft",
            "can_delete_questionnaire_version": _is_superadmin_role(request.user) and _questionnaire_version_can_delete(version),
            "questionnaire_base_template": (
                "superadmin/base_superadmin.html"
                if _is_superadmin_role(request.user)
                else "admin/base_admin.html"
            ),
            "is_secretary_questionnaire_view": _is_secretary_role(request.user),
            "active_draft": active_draft,
            "draft_rows": draft_rows,
            "open_draft_modal": request.GET.get("open_draft") == "1",
            "next_question_order": next_question_order,
            "rows": rows,
            **pagination,
            "pagination_label": "question",
            "pagination_aria_label": "Questionnaire pagination",
        },
    )


@login_required
def questionnaire_load_cmo_defaults(request):
    if not _is_superadmin_role(request.user):
        raise PermissionDenied("Only superadmin can manage questionnaires.")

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
    return redirect(_draft_modal_redirect(student_version))


@login_required
def questionnaire_add(request):
    if not _can_manage_questionnaires(request.user):
        raise PermissionDenied("Only Superadmin and Secretaries can manage questionnaires.")

    initial_type = (request.GET.get("type") or "student").strip().lower()
    if initial_type not in {"student", "supervisor"}:
        initial_type = "student"

    form = QuestionnaireQuestionForm(
        request.POST or None,
        initial={"evaluator_type": initial_type},
    )

    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        version = None
        version_id = (request.GET.get("version") or "").strip()
        if request.POST.get("_draft_modal") == "1" and version_id.isdigit():
            version = QuestionnaireVersion.objects.filter(
                pk=int(version_id),
                evaluator_type=initial_type,
                status="draft",
            ).first()
        if version is None:
            version = _selected_questionnaire_version(request, initial_type)
        if version.status != "draft":
            messages.error(request, "Published questionnaire versions are locked. Create a new draft before editing.")
            return redirect(_version_redirect(version))
        if not _can_manage_draft(request.user, version):
            raise PermissionDenied("You can only edit a draft questionnaire that you created.")
        obj.created_by = request.user
        obj.evaluator_type = version.evaluator_type
        obj.questionnaire_version = version
        obj.is_active = True
        if obj.evaluator_type == "student":
            obj.verification_guide = ""
        if _draft_question_number_exists(version, obj.order):
            messages.error(request, f"Question number {obj.order} already exists in this draft.")
            return redirect(_draft_modal_redirect(version) if request.POST.get("_draft_modal") == "1" else _version_redirect(version))
        obj.save()
        messages.success(request, "Question added to questionnaire.")
        return redirect(_draft_modal_redirect(version) if request.POST.get("_draft_modal") == "1" else _version_redirect(version))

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
        draft_version_id = (request.GET.get("version") or "").strip()
        if request.POST.get("_draft_modal") == "1" and draft_version_id.isdigit():
            draft_version = QuestionnaireVersion.objects.filter(
                pk=int(draft_version_id),
                evaluator_type=initial_type,
                status="draft",
            ).first()
            if draft_version:
                return redirect(_draft_modal_redirect(draft_version))
        return redirect(f"{reverse('questionnaire_list')}?type={initial_type}&open_add=1")

    return render(
        request,
        "superadmin/questionnaire_add.html",
        {
            "active": "questionnaire",
            "form": form,
            "questionnaire_base_template": (
                "superadmin/base_superadmin.html"
                if _is_superadmin_role(request.user)
                else "admin/base_admin.html"
            ),
        },
    )


@login_required
def questionnaire_edit(request, pk):
    if not _can_manage_questionnaires(request.user):
        raise PermissionDenied("Only Superadmin and Secretaries can manage questionnaires.")

    obj = get_object_or_404(QuestionnaireQuestion, pk=pk)
    version = obj.questionnaire_version
    if not _can_manage_draft(request.user, version):
        raise PermissionDenied("You can only edit a draft questionnaire that you created.")
    if version and version.status != "draft":
        messages.error(request, "Published questionnaire versions are locked. Create a new draft before editing.")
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
            return redirect(_draft_modal_redirect(version) if request.POST.get("_draft_modal") == "1" else _version_redirect(version))
        obj.save()
        messages.success(request, "Question updated successfully.")
        if request.POST.get("_draft_modal") == "1" and obj.questionnaire_version:
            return redirect(_draft_modal_redirect(obj.questionnaire_version))
        return redirect(_version_redirect(obj.questionnaire_version) if obj.questionnaire_version else f"{reverse('questionnaire_list')}?type={obj.evaluator_type}")

    return render(
        request,
        "superadmin/questionnaire_edit.html",
        {
            "active": "questionnaire",
            "form": form,
            "question": obj,
            "questionnaire_base_template": (
                "superadmin/base_superadmin.html"
                if _is_superadmin_role(request.user)
                else "admin/base_admin.html"
            ),
        },
    )


@login_required
def questionnaire_delete(request, pk):
    if not _can_manage_questionnaires(request.user):
        raise PermissionDenied("Only Superadmin and Secretaries can manage questionnaires.")

    obj = get_object_or_404(QuestionnaireQuestion, pk=pk)
    version = obj.questionnaire_version
    if not _can_manage_draft(request.user, version):
        raise PermissionDenied("You can only delete questions from a draft questionnaire that you created.")
    if version and version.status != "draft":
        messages.error(request, "Published questionnaire versions are locked. Create a new draft before deleting questions.")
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
                if request.POST.get("_draft_modal") == "1":
                    return redirect(_draft_modal_redirect(version))
                return redirect(_version_redirect(version))
            return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")
        messages.success(request, "Question deleted successfully.")
        if version:
            if request.POST.get("_draft_modal") == "1":
                return redirect(_draft_modal_redirect(version))
            return redirect(_version_redirect(version))
        return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")

    return render(
        request,
        "superadmin/questionnaire_delete.html",
        {
            "active": "questionnaire",
            "object": obj,
            "questionnaire_base_template": (
                "superadmin/base_superadmin.html"
                if _is_superadmin_role(request.user)
                else "admin/base_admin.html"
            ),
        },
    )


@login_required
def questionnaire_version_duplicate(request, pk):
    if not _can_manage_questionnaires(request.user):
        raise PermissionDenied("Only Superadmin and Secretaries can manage questionnaires.")
    if request.method != "POST":
        return redirect("questionnaire_list")

    source = get_object_or_404(QuestionnaireVersion, pk=pk)
    if _is_secretary_role(request.user) and source.status != "published":
        raise PermissionDenied("Secretaries can only create drafts from published questionnaires.")
    draft = duplicate_questionnaire_version(source, actor=request.user)
    messages.success(request, f"{source.title} was duplicated as {draft.title}.")
    return redirect(_version_redirect(draft))


@login_required
def questionnaire_version_create(request):
    if not _can_manage_questionnaires(request.user):
        raise PermissionDenied("Only Superadmin and Secretaries can manage questionnaires.")
    if request.method != "POST":
        return redirect("questionnaire_list")

    evaluator_type = (request.POST.get("type") or "student").strip().lower()
    if evaluator_type not in {"student", "supervisor"}:
        evaluator_type = "student"

    existing = _unfinished_questionnaire_draft(request, evaluator_type)
    if existing:
        return redirect(_draft_modal_redirect(existing))

    source_id = (request.POST.get("source_version") or "").strip()
    source_qs = QuestionnaireVersion.objects.filter(
        evaluator_type=evaluator_type,
        status="published",
    )
    source = source_qs.filter(pk=int(source_id)).first() if source_id.isdigit() else None
    if source is None:
        source = latest_published_questionnaire_version(evaluator_type) or ensure_default_questionnaire_version(
            evaluator_type,
            request.user,
        )

    title = (request.POST.get("title") or "").strip()
    if len(title) > 150:
        title = title[:150].strip()
    draft = duplicate_questionnaire_version(
        source,
        actor=request.user,
        title=title or f"{source.title} New Draft",
    )
    messages.success(request, f"New draft created from {source.title}. Review it, then publish when ready.")
    return redirect(_draft_modal_redirect(draft))


def _unfinished_questionnaire_draft(request, evaluator_type):
    drafts = QuestionnaireVersion.objects.filter(
        evaluator_type=evaluator_type, status="draft", created_by=request.user,
    )
    # Cancelling the current draft must not expose an older leftover draft.
    cutoff = getattr(request, "session", {}).get(f"questionnaire_cancelled_{evaluator_type}")
    if cutoff:
        drafts = drafts.filter(created_at__gt=cutoff)
    return drafts.order_by("-created_at", "-questionnaire_version_id").first()


@login_required
def questionnaire_version_cancel_draft(request, pk):
    if not _can_manage_questionnaires(request.user):
        raise PermissionDenied("Only Superadmin and Secretaries can manage questionnaires.")
    if request.method != "POST":
        return redirect("questionnaire_list")

    version = get_object_or_404(QuestionnaireVersion, pk=pk)
    evaluator_type = version.evaluator_type
    if version.status != "draft":
        messages.error(request, "Only draft questionnaire versions can be cancelled.")
        return redirect(_version_redirect(version))
    if not _can_manage_draft(request.user, version):
        raise PermissionDenied("You can only cancel a draft questionnaire that you created.")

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

    request.session[f"questionnaire_cancelled_{evaluator_type}"] = timezone.now().isoformat()
    messages.success(request, "Draft questionnaire version cancelled.")
    if fallback:
        return redirect(_version_redirect(fallback))
    return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")


@login_required
def questionnaire_version_delete(request, pk):
    if not _is_superadmin_role(request.user):
        raise PermissionDenied("Only superadmin can manage questionnaires.")
    if request.method != "POST":
        return redirect("questionnaire_list")

    version = get_object_or_404(QuestionnaireVersion, pk=pk)
    evaluator_type = version.evaluator_type
    if not _questionnaire_version_can_delete(version):
        messages.error(
            request,
            "This questionnaire version cannot be deleted because it is already in use or it is the only published version.",
        )
        return redirect(_version_redirect(version))

    try:
        QuestionnaireQuestion.objects.filter(questionnaire_version=version).delete()
        title = version.title
        version.delete()
    except ProtectedError:
        messages.error(request, "This questionnaire version is already referenced by evaluation data and cannot be deleted.")
        return redirect(_version_redirect(version))

    fallback = latest_published_questionnaire_version(evaluator_type)
    messages.success(request, f"{title} was deleted.")
    if fallback:
        return redirect(_version_redirect(fallback))
    return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")


@login_required
def questionnaire_version_publish(request, pk):
    if not _can_manage_questionnaires(request.user):
        raise PermissionDenied("Only Superadmin and Secretaries can manage questionnaires.")
    if request.method != "POST":
        return redirect("questionnaire_list")

    version = get_object_or_404(QuestionnaireVersion, pk=pk)
    if not _can_manage_draft(request.user, version):
        raise PermissionDenied("You can only publish a draft questionnaire that you created.")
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
