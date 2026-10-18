from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.shortcuts import redirect, render
from django.urls import reverse

from core.models import EvaluationPeriod, Feedback, QuestionnaireResponse
from core.view_helpers.comments import is_placeholder_comment as _is_placeholder_comment
from core.view_helpers.periods import (
    select_period_from_list as _select_period_from_list,
    sort_periods as _sort_periods,
)
from core.view_helpers.questionnaires import QuestionnaireConfigurationError, questionnaire_questions_for_period
from core.view_helpers.roles import role_of, role_required


SENTIMENT_PENDING_LABEL = "pending"


def _compute_score(*args, **kwargs):
    from core.views import _compute_score as helper

    return helper(*args, **kwargs)


def _group_questionnaire(*args, **kwargs):
    from core.views import _group_questionnaire as helper

    return helper(*args, **kwargs)


def _invalidate_finalized_report_for_new_feedback(*args, **kwargs):
    from core.views import _invalidate_finalized_report_for_new_feedback as helper

    return helper(*args, **kwargs)


def _supervisor_assigned_teachers(*args, **kwargs):
    from core.views import _supervisor_assigned_teachers as helper

    return helper(*args, **kwargs)


def _supervisor_evaluation_course_for_teacher(*args, **kwargs):
    from core.views import _supervisor_evaluation_course_for_teacher as helper

    return helper(*args, **kwargs)


@login_required
@role_required("supervisor")
@transaction.atomic
def supervisor_evaluate_teacher(request, teacher_id):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    period_id = ((request.POST.get("period_id") or "").strip() or (request.GET.get("period") or "").strip())
    period = EvaluationPeriod.objects.filter(id=int(period_id)).first() if period_id.isdigit() else None
    if not period:
        period_options = _sort_periods(EvaluationPeriod.objects.all())
        period, _, _ = _select_period_from_list(period_options, request)
    if not period:
        messages.error(request, "Evaluation period is closed.")
        return redirect("supervisor_dashboard")
    if request.method == "POST":
        period = EvaluationPeriod.objects.select_for_update().get(pk=period.pk)
    if not period.is_open:
        messages.error(request, "Evaluation period is closed.")
        return redirect("supervisor_dashboard")

    assigned_teachers_qs, _, _, _ = _supervisor_assigned_teachers(request.user, period=period)
    teacher = assigned_teachers_qs.filter(id=teacher_id).first()
    if not teacher:
        messages.error(request, "This faculty member is not assigned to your supervisor scope.")
        return redirect("supervisor_dashboard")
    if teacher.id == request.user.id:
        messages.error(request, "Self-evaluation is not allowed.")
        return redirect("supervisor_dashboard")
    try:
        questions = questionnaire_questions_for_period(period, "supervisor")
    except QuestionnaireConfigurationError as exc:
        messages.error(request, "Evaluation is unavailable. " + str(exc))
        return redirect("supervisor_dashboard")
    max_score = questions.count() * 5

    evaluation_course = _supervisor_evaluation_course_for_teacher(request.user, teacher, period)
    if not evaluation_course:
        messages.error(
            request,
            "Your chairperson account needs a course/program scope before submitting SEF evaluations.",
        )
        return redirect("supervisor_dashboard")

    already_qs = Feedback.objects.filter(
        teacher=teacher,
        evaluator_role="supervisor",
        period=period,
    )
    if evaluation_course:
        already_qs = already_qs.filter(
            Q(evaluation_course=evaluation_course)
            | Q(evaluation_course__isnull=True, student__userprofile__course=evaluation_course)
        )
    else:
        already_qs = already_qs.filter(student=request.user)
    already = already_qs.exists()
    if already:
        messages.warning(request, "You already submitted a supervisor evaluation for this faculty member.")
        return redirect(f"{reverse('supervisor_dashboard')}?period={period.id}")

    evaluate_url = f"{reverse('supervisor_evaluate_teacher', args=[teacher.id])}?period={period.id}"

    if request.method == "POST":
        questionnaire_answers = []
        for question in questions:
            raw_value = (request.POST.get(f"q_{question.id}") or "").strip()
            if not raw_value:
                messages.error(request, f"Please answer question #{question.order}.")
                return redirect(evaluate_url)

            try:
                rating = int(raw_value)
            except ValueError:
                messages.error(request, f"Invalid answer in question #{question.order}.")
                return redirect(evaluate_url)

            if rating < 1 or rating > 5:
                messages.error(request, f"Rating must be from 1 to 5 for question #{question.order}.")
                return redirect(evaluate_url)

            questionnaire_answers.append((question, rating))

        total_score, computed_rating, _ = _compute_score(questionnaire_answers)

        text = (request.POST.get("text") or "").strip()
        if text and _is_placeholder_comment(text):
            messages.error(
                request,
                "Please write a short comment instead of 'none' or 'N/A'. Even a simple thank you will do.",
            )
            return redirect(evaluate_url)
        if not text:
            text = "No additional comments."

        feedback = Feedback.objects.create(
            student=request.user,
            teacher=teacher,
            text=text,
            evaluator_role="supervisor",
            period=period,
            evaluation_course=evaluation_course,
            total_questionnaire_score=total_score,
            computed_rating=computed_rating,
            predicted_label=SENTIMENT_PENDING_LABEL,
            confidence=0.0,
        )
        _invalidate_finalized_report_for_new_feedback(teacher, period)

        if questionnaire_answers:
            QuestionnaireResponse.objects.bulk_create(
                [
                    QuestionnaireResponse(
                        feedback=feedback,
                        question=question,
                        rating=rating,
                    )
                    for question, rating in questionnaire_answers
                ]
            )

        messages.success(request, "Supervisor evaluation submitted successfully.")
        return redirect("supervisor_dashboard")

    grouped_questions = _group_questionnaire(questions)
    return render(
        request,
        "supervisor/supervisor_evaluate_teacher.html",
        {
            "active": "dashboard",
            "teacher": teacher,
            "period": period,
            "evaluation_course": evaluation_course,
            "grouped_questions": grouped_questions,
            "max_score": max_score,
        },
    )
