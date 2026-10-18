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


class QuestionnaireConfigurationError(ValueError):
    pass


def questionnaire_version_errors(version, evaluator_type):
    label = "Student SET" if evaluator_type == "student" else "Supervisor SEF"
    if not version:
        return [f"{label} questionnaire is not assigned."]
    if version.status != "published" or version.evaluator_type != evaluator_type:
        return [f"{label} must use a published questionnaire of the correct type."]
    items = list(version.questions.filter(is_active=True).values_list("order", "evaluator_type"))
    if not items:
        return [f"{label} questionnaire has no active questions."]
    orders = [order for order, _ in items]
    errors = []
    if any(kind != evaluator_type for _, kind in items):
        errors.append(f"{label} contains questions of the wrong evaluator type.")
    if len(orders) != len(set(orders)) or any(order < 1 for order in orders):
        errors.append(f"{label} must have unique positive question numbers.")
    if evaluator_type == "student" and sorted(orders) != list(range(1, 16)):
        errors.append("Student SET must contain exactly 15 active questions numbered 1 to 15 for the detailed rating report.")
    return errors


def questionnaire_questions_for_period(period, evaluator_type):
    version = assigned_questionnaire_version(period, evaluator_type)
    errors = questionnaire_version_errors(version, evaluator_type)
    if errors:
        raise QuestionnaireConfigurationError(" ".join(errors))
    return version.questions.filter(evaluator_type=evaluator_type, is_active=True).order_by("order", "id")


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
    """Synchronize locks only; never create or substitute questionnaire assignments."""
    if not period:
        return []
    assignments = list(EvaluationPeriodQuestionnaire.objects.filter(
        evaluation_period=period
    ).select_related("questionnaire_version"))
    locked = period.is_open or Feedback.objects.filter(period=period).exists()
    for assignment in assignments:
        if assignment.is_locked != locked:
            assignment.is_locked = locked
            assignment.locked_at = timezone.now() if locked else None
            assignment.save(update_fields=["is_locked", "locked_at"])
    return assignments


def questionnaire_assignment_errors_for_period(period):
    assignments = {a.evaluator_type: a for a in EvaluationPeriodQuestionnaire.objects.filter(
        evaluation_period=period
    ).select_related("questionnaire_version")}
    errors = []
    for evaluator_type in ("student", "supervisor"):
        assignment = assignments.get(evaluator_type)
        errors.extend(questionnaire_version_errors(
            assignment.questionnaire_version if assignment else None, evaluator_type
        ))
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
