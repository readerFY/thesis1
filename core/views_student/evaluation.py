from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from core.models import (
    CourseOffering,
    EvaluationPeriod,
    Feedback,
    QuestionnaireResponse,
    StudentEnrollment,
)
from core.view_helpers.questionnaires import QuestionnaireConfigurationError, questionnaire_questions_for_period
from core.view_helpers.roles import role_of, role_required
from core.views import (
    SENTIMENT_PENDING_LABEL,
    _compute_score,
    _course_for_offering,
    _group_questionnaire,
    _invalidate_finalized_report_for_new_feedback,
    _is_placeholder_comment,
)


@login_required
@role_required("student")
def submit_feedback(request):
    if role_of(request.user) != "student":
        return redirect("home")

    messages.info(request, "Please submit evaluations from your enrolled subject list.")
    return redirect("student_dashboard")


@login_required
@role_required("student")
@transaction.atomic
def student_evaluate_offering(request, offering_id):
    if role_of(request.user) != "student":
        return redirect("home")

    offering = get_object_or_404(
        CourseOffering.objects.select_related("course__department__college"),
        id=offering_id,
    )
    period_id = ((request.POST.get("period_id") or "").strip() or (request.GET.get("period") or "").strip())
    enrollment_qs = StudentEnrollment.objects.filter(
        student=request.user,
        offering=offering,
    ).select_related("period")
    if period_id.isdigit():
        enrollment_qs = enrollment_qs.filter(period_id=int(period_id))
    else:
        enrollment_qs = enrollment_qs.filter(is_submitted=False, period__is_open=True)
    enrollment = enrollment_qs.order_by("-period__start_date", "-period__id", "-id").first()
    period = enrollment.period if enrollment else None
    if period and request.method == "POST":
        period = EvaluationPeriod.objects.select_for_update().get(pk=period.pk)
        enrollment.refresh_from_db(fields=["is_submitted"])
    evaluate_url = (
        f"{reverse('student_evaluate_offering', args=[offering.id])}?period={period.id}"
        if period
        else reverse("student_evaluate_offering", args=[offering.id])
    )

    if not period:
        messages.error(request, "Please enter the class code before evaluating this subject.")
        return redirect("student_dashboard")

    if not period.is_open:
        messages.error(request, "Evaluation period is closed.")
        return redirect("student_dashboard")

    if enrollment.is_submitted:
        messages.warning(request, "You already submitted evaluation for this subject in the selected period.")
        return redirect("student_dashboard")

    try:
        questions = questionnaire_questions_for_period(period, "student")
    except QuestionnaireConfigurationError as exc:
        messages.error(request, "Evaluation is unavailable. " + str(exc))
        return redirect("student_dashboard")
    max_score = questions.count() * 5

    already = Feedback.objects.filter(
        student=request.user,
        teacher=offering.teacher,
        evaluator_role="student",
        offering=offering,
        period=period,
    ).exists()
    if already:
        messages.warning(request, "You already submitted evaluation for this subject in the selected period.")
        return redirect("student_dashboard")

    success = False
    submitted_total_score = None
    submitted_computed_rating = None

    if request.method == "POST":
        text = (request.POST.get("text") or "").strip()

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

        if not text:
            messages.error(request, "Feedback comment is required.")
            return redirect(evaluate_url)
        if _is_placeholder_comment(text):
            messages.error(
                request,
                "Please write a short comment instead of 'none' or 'N/A'. Even a simple thank you will do.",
            )
            return redirect(evaluate_url)

        feedback = Feedback.objects.create(
            student=request.user,
            teacher=offering.teacher,
            offering=offering,
            period=period,
            evaluation_course=_course_for_offering(offering),
            text=text,
            evaluator_role="student",
            total_questionnaire_score=total_score,
            computed_rating=computed_rating,
            predicted_label=SENTIMENT_PENDING_LABEL,
            confidence=0.0,
        )
        _invalidate_finalized_report_for_new_feedback(offering.teacher, period)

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

        enrollment.is_submitted = True
        enrollment.save(update_fields=["is_submitted"])

        success = True
        submitted_total_score = total_score
        submitted_computed_rating = computed_rating
        messages.success(request, "Evaluation submitted successfully!")

    return render(
        request,
        "student/evaluate_offering.html",
        {
            "active": "code",
            "offering": offering,
            "period": period,
            "enrollment": enrollment,
            "grouped_questions": _group_questionnaire(questions),
            "max_score": max_score,
            "success": success,
            "submitted_total_score": submitted_total_score,
            "submitted_computed_rating": submitted_computed_rating,
        },
    )
