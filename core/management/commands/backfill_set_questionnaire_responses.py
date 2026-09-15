import random

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count

from core.models import Feedback, QuestionnaireQuestion, QuestionnaireResponse


MAX_RATING = 5
MIN_RATING = 1


class Command(BaseCommand):
    help = "Backfills missing 15-item student SET questionnaire responses for existing feedback rows."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be updated without creating responses.",
        )
        parser.add_argument(
            "--keep-feedback-scores",
            action="store_true",
            help="Do not update Feedback total_questionnaire_score/computed_rating after filling responses.",
        )

    def handle(self, *args, **options):
        questions = list(
            QuestionnaireQuestion.objects.filter(
                evaluator_type="student",
                is_active=True,
            ).order_by("order", "id")
        )
        if len(questions) != 15:
            raise CommandError(
                f"Expected exactly 15 active student SET questions, found {len(questions)}."
            )

        dry_run = bool(options["dry_run"])
        keep_feedback_scores = bool(options["keep_feedback_scores"])
        question_ids = {question.id for question in questions}
        max_total = len(questions) * MAX_RATING

        feedbacks = (
            Feedback.objects.filter(evaluator_role="student")
            .annotate(response_count=Count("questionnaire_responses", distinct=True))
            .filter(response_count__lt=len(questions))
            .prefetch_related("questionnaire_responses")
            .order_by("id")
        )

        updated_feedbacks = 0
        created_responses = 0
        skipped_complete = 0
        adjusted_scores = 0

        with transaction.atomic():
            for feedback in feedbacks:
                existing_by_question_id = {
                    response.question_id: response
                    for response in feedback.questionnaire_responses.all()
                    if response.question_id in question_ids
                }
                missing_questions = [
                    question
                    for question in questions
                    if question.id not in existing_by_question_id
                ]
                if not missing_questions:
                    skipped_complete += 1
                    continue

                target_total = self._target_total(feedback, max_total)
                existing_total = sum(response.rating for response in existing_by_question_id.values())
                missing_ratings = self._ratings_for_missing_questions(
                    feedback_id=feedback.id,
                    missing_count=len(missing_questions),
                    target_remaining=target_total - existing_total,
                )
                actual_total = existing_total + sum(missing_ratings)
                actual_rating = round((actual_total / max_total) * 100.0, 2)

                if dry_run:
                    updated_feedbacks += 1
                    created_responses += len(missing_questions)
                    if (
                        int(feedback.total_questionnaire_score or 0) != actual_total
                        or round(float(feedback.computed_rating or 0.0), 2) != actual_rating
                    ):
                        adjusted_scores += 1
                    continue

                QuestionnaireResponse.objects.bulk_create(
                    [
                        QuestionnaireResponse(
                            feedback=feedback,
                            question=question,
                            rating=rating,
                        )
                        for question, rating in zip(missing_questions, missing_ratings)
                    ]
                )
                created_responses += len(missing_questions)
                updated_feedbacks += 1

                if not keep_feedback_scores and (
                    int(feedback.total_questionnaire_score or 0) != actual_total
                    or round(float(feedback.computed_rating or 0.0), 2) != actual_rating
                ):
                    feedback.total_questionnaire_score = actual_total
                    feedback.computed_rating = actual_rating
                    feedback.save(update_fields=["total_questionnaire_score", "computed_rating"])
                    adjusted_scores += 1

            if dry_run:
                transaction.set_rollback(True)

        action = "Would update" if dry_run else "Updated"
        self.stdout.write(
            self.style.SUCCESS(
                f"{action} {updated_feedbacks} feedback row(s), "
                f"create {created_responses} questionnaire response(s), "
                f"adjust {adjusted_scores} score field(s)."
            )
        )
        if skipped_complete:
            self.stdout.write(f"Skipped {skipped_complete} already complete active-question row(s).")

    def _target_total(self, feedback, max_total):
        raw_total = int(feedback.total_questionnaire_score or 0)
        if len(str(raw_total)) and MIN_RATING * 15 <= raw_total <= max_total:
            return raw_total

        computed_rating = float(feedback.computed_rating or 0.0)
        if computed_rating > 0:
            return max(MIN_RATING * 15, min(max_total, round((computed_rating / 100.0) * max_total)))

        return 60

    def _ratings_for_missing_questions(self, feedback_id, missing_count, target_remaining):
        min_total = missing_count * MIN_RATING
        max_total = missing_count * MAX_RATING
        target_remaining = max(min_total, min(max_total, int(round(target_remaining))))

        ratings = [MIN_RATING] * missing_count
        extra_points = target_remaining - min_total
        rng = random.Random(feedback_id)
        indices = list(range(missing_count))
        while extra_points > 0:
            rng.shuffle(indices)
            for index in indices:
                if extra_points <= 0:
                    break
                if ratings[index] < MAX_RATING:
                    ratings[index] += 1
                    extra_points -= 1
        return ratings
