from django.db import models
from django.utils import timezone

from ..models import EvaluationPeriodQuestionnaire, Feedback, QuestionnaireQuestion, QuestionnaireVersion


def latest_published_questionnaire_version(evaluator_type):
    return (
        QuestionnaireVersion.objects.filter(
            evaluator_type=evaluator_type,
            status="published",
        )
        .order_by("-version_number", "-questionnaire_version_id")
        .first()
    )


def assigned_questionnaire_version(period, evaluator_type):
    if not period:
        return None
    assignment = (
        EvaluationPeriodQuestionnaire.objects.select_related("questionnaire_version")
        .filter(evaluation_period=period, evaluator_type=evaluator_type)
        .first()
    )
    if assignment:
        return assignment.questionnaire_version
    return None


def questionnaire_questions_for_period(period, evaluator_type):
    version = assigned_questionnaire_version(period, evaluator_type)
    if version:
        questions = QuestionnaireQuestion.objects.filter(
            evaluator_type=evaluator_type,
            questionnaire_version=version,
            is_active=True,
        ).order_by("order", "id")
        if questions.exists():
            return questions

    latest_version = latest_published_questionnaire_version(evaluator_type)
    if latest_version:
        questions = QuestionnaireQuestion.objects.filter(
            evaluator_type=evaluator_type,
            questionnaire_version=latest_version,
            is_active=True,
        ).order_by("order", "id")
        if questions.exists():
            return questions

    return QuestionnaireQuestion.objects.filter(
        evaluator_type=evaluator_type,
        is_active=True,
    ).order_by("order", "id")


def ensure_default_questionnaire_version(evaluator_type, actor=None):
    title = "SET Version 1" if evaluator_type == "student" else "SEF Version 1"
    version, created = QuestionnaireVersion.objects.get_or_create(
        evaluator_type=evaluator_type,
        version_number=1,
        defaults={
            "title": title,
            "status": "published",
            "created_by": actor,
            "published_by": actor,
            "published_at": timezone.now(),
        },
    )
    if created:
        QuestionnaireQuestion.objects.filter(
            evaluator_type=evaluator_type,
            questionnaire_version__isnull=True,
        ).update(questionnaire_version=version)
    return version


def ensure_period_questionnaire_assignments(period, actor=None):
    if not period:
        return []

    assignments = []
    has_feedback = Feedback.objects.filter(period=period).exists()
    for evaluator_type in ("student", "supervisor"):
        version = latest_published_questionnaire_version(evaluator_type) or ensure_default_questionnaire_version(
            evaluator_type,
            actor,
        )
        assignment, _created = EvaluationPeriodQuestionnaire.objects.get_or_create(
            evaluation_period=period,
            evaluator_type=evaluator_type,
            defaults={
                "questionnaire_version": version,
                "assigned_by": actor,
                "is_locked": bool(period.is_open),
                "locked_at": timezone.now() if period.is_open else None,
            },
        )
        if (
            not assignment.is_locked
            and not has_feedback
            and assignment.questionnaire_version_id != version.questionnaire_version_id
        ):
            assignment.questionnaire_version = version
            assignment.assigned_by = actor
            assignment.assigned_at = timezone.now()
            assignment.save(update_fields=["questionnaire_version", "assigned_by", "assigned_at"])
        if period.is_open and not assignment.is_locked:
            assignment.is_locked = True
            assignment.locked_at = timezone.now()
            assignment.save(update_fields=["is_locked", "locked_at"])
        assignments.append(assignment)
    return assignments


def questionnaire_assignment_errors_for_period(period):
    assignments = ensure_period_questionnaire_assignments(period)
    assignment_by_type = {assignment.evaluator_type: assignment for assignment in assignments}
    labels = {
        "student": "Student SET",
        "supervisor": "Supervisor SEF",
    }
    errors = []

    for evaluator_type in ("student", "supervisor"):
        label = labels[evaluator_type]
        assignment = assignment_by_type.get(evaluator_type)
        if not assignment or not assignment.questionnaire_version_id:
            errors.append(f"{label} questionnaire is not assigned.")
            continue

        version = assignment.questionnaire_version
        if version.status != "published":
            errors.append(f"{label} questionnaire must be published before opening the period.")
            continue

        questions = QuestionnaireQuestion.objects.filter(
            questionnaire_version=version,
            evaluator_type=evaluator_type,
            is_active=True,
        )
        if not questions.exists():
            errors.append(f"{label} questionnaire has no active questions.")
            continue

        duplicate_orders = (
            questions.values("order")
            .order_by("order")
            .annotate(total=models.Count("id"))
            .filter(total__gt=1)
            .values_list("order", flat=True)
        )
        duplicate_orders = list(duplicate_orders)
        if duplicate_orders:
            shown = ", ".join(str(order) for order in duplicate_orders[:5])
            errors.append(f"{label} questionnaire has duplicate active display order(s): {shown}.")

    return errors


def next_questionnaire_version_number(evaluator_type):
    latest = (
        QuestionnaireVersion.objects.filter(evaluator_type=evaluator_type)
        .order_by("-version_number", "-questionnaire_version_id")
        .first()
    )
    return (latest.version_number if latest else 0) + 1


def duplicate_questionnaire_version(source_version, actor=None, title=None):
    new_version = QuestionnaireVersion.objects.create(
        evaluator_type=source_version.evaluator_type,
        version_number=next_questionnaire_version_number(source_version.evaluator_type),
        title=title or f"{source_version.title} Draft Copy",
        description=source_version.description,
        status="draft",
        created_by=actor,
    )
    source_questions = QuestionnaireQuestion.objects.filter(
        questionnaire_version=source_version,
    ).order_by("order", "id")
    QuestionnaireQuestion.objects.bulk_create(
        [
            QuestionnaireQuestion(
                evaluator_type=question.evaluator_type,
                questionnaire_version=new_version,
                section=question.section,
                section_description=question.section_description,
                text=question.text,
                verification_guide=question.verification_guide,
                order=question.order,
                is_active=question.is_active,
                created_by=actor,
            )
            for question in source_questions
        ]
    )
    return new_version
