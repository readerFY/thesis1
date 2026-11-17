from django.contrib.auth import get_user_model

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import (
    CourseOffering,
    EvaluationPeriod,
    EvaluationPeriodCurriculum,
    Feedback,
    QuestionnaireResponse,
    StudentEnrollment,
)
from core.view_helpers.questionnaires import (
    QuestionnaireConfigurationError,
    questionnaire_questions_for_period,
)


User = get_user_model()


class Command(BaseCommand):
    help = "Seed mock SET submissions for Rodelou's three 1st Semester 2027-2028 classes."

    MOCK_MARKER = "[MOCK EVALUATION]"
    COMMENTS = (
        "The lessons are organized, and practical examples help explain the topics.",
        "Class activities give me useful practice with the course concepts.",
        "The instructor answers questions respectfully and encourages participation.",
        "Course materials are helpful; a few difficult topics could use more examples.",
        "Feedback on class work is useful and helps me understand how to improve.",
        "The pace is manageable overall, though some lessons move quickly.",
    )

    def add_arguments(self, parser):
        parser.add_argument("--teacher-username", default="Rodelou")

    def handle(self, *args, **options):
        periods = list(
            EvaluationPeriod.objects.filter(
                academic_year_ref__ay_name="2027-2028",
                semester_ref__semester_name__iexact="1st",
            ).select_related("academic_year_ref", "semester_ref")
        )
        if len(periods) != 1:
            raise CommandError(
                f"Expected one 1st Semester 2027-2028 period; found {len(periods)}."
            )
        period = periods[0]
        if not period.is_open:
            raise CommandError(f"{period.display_label} is not open.")

        teacher = User.objects.filter(username__iexact=options["teacher_username"]).first()
        if not teacher:
            raise CommandError(f"Teacher '{options['teacher_username']}' was not found.")

        offerings = list(
            CourseOffering.objects.filter(
                teacher=teacher,
                academic_year_ref=period.academic_year_ref,
                semester_ref=period.semester_ref,
            )
            .select_related("course", "subject")
            .order_by("id")
        )
        populated_offerings = [
            offering
            for offering in offerings
            if StudentEnrollment.objects.filter(period=period, offering=offering).exists()
        ]
        if len(populated_offerings) != 3:
            raise CommandError(
                f"Expected exactly three populated classes for {teacher.username}; "
                f"found {len(populated_offerings)}. No data was changed."
            )

        enrollments_by_offering = {}
        student_sets = []
        for offering in populated_offerings:
            enrollments = list(
                StudentEnrollment.objects.filter(period=period, offering=offering)
                .select_related("student")
                .order_by("student_id")
            )
            enrollments_by_offering[offering.id] = enrollments
            student_sets.append({enrollment.student_id for enrollment in enrollments})

        if any(len(student_ids) != 15 for student_ids in student_sets):
            raise CommandError("Each target class must have exactly 15 enrolled students.")
        if not (student_sets[0] == student_sets[1] == student_sets[2]):
            raise CommandError("The three target classes do not share the same 15 students.")

        active_mappings = set(
            EvaluationPeriodCurriculum.objects.filter(period=period, is_active=True)
            .values_list("course_id", "curriculum_id", "year_level")
        )
        invalid_offerings = [
            offering
            for offering in populated_offerings
            if (
                offering.course_id,
                offering.subject.curriculum_id,
                offering.year_level,
            )
            not in active_mappings
        ]
        if invalid_offerings:
            ids = ", ".join(str(offering.id) for offering in invalid_offerings)
            raise CommandError(f"Target offerings {ids} are not mapped to the active period curriculum.")

        try:
            questions = list(questionnaire_questions_for_period(period, "student"))
        except QuestionnaireConfigurationError as exc:
            raise CommandError(str(exc)) from exc

        existing_feedbacks = list(
            Feedback.objects.filter(
                teacher=teacher,
                period=period,
                evaluator_role="student",
                offering__in=populated_offerings,
            ).select_related("student", "offering")
        )
        feedback_by_pair = {}
        for feedback in existing_feedbacks:
            if not feedback.text.startswith(self.MOCK_MARKER):
                raise CommandError(
                    "Real student feedback already exists in a target class. "
                    "No data was changed."
                )
            key = (feedback.student_id, feedback.offering_id)
            if key in feedback_by_pair:
                raise CommandError("Duplicate mock feedback was found. No data was changed.")
            feedback_by_pair[key] = feedback

        created_feedback_count = 0
        existing_feedback_count = 0
        response_objects = []
        enrollments_to_mark = []

        with transaction.atomic():
            for offering_index, offering in enumerate(populated_offerings):
                for student_index, enrollment in enumerate(enrollments_by_offering[offering.id]):
                    key = (enrollment.student_id, offering.id)
                    existing_feedback = feedback_by_pair.get(key)
                    if existing_feedback:
                        if not enrollment.is_submitted:
                            enrollment.is_submitted = True
                            enrollments_to_mark.append(enrollment)
                        existing_feedback_count += 1
                        continue
                    if enrollment.is_submitted:
                        raise CommandError(
                            f"Enrollment {enrollment.id} is marked submitted but has no feedback. "
                            "No data was changed."
                        )

                    ratings = [
                        3 + ((student_index + question.order + offering_index) % 3)
                        for question in questions
                    ]
                    total_score = sum(ratings)
                    max_score = len(questions) * 5
                    text = self.COMMENTS[(student_index + offering_index) % len(self.COMMENTS)]
                    feedback = Feedback.objects.create(
                        student=enrollment.student,
                        teacher=teacher,
                        offering=offering,
                        period=period,
                        evaluation_course=offering.course,
                        text=f"{self.MOCK_MARKER} {text}",
                        evaluator_role="student",
                        total_questionnaire_score=total_score,
                        computed_rating=(total_score / max_score * 100) if max_score else 0,
                        predicted_label="pending",
                        confidence=0.0,
                    )
                    response_objects.extend(
                        QuestionnaireResponse(
                            feedback=feedback,
                            question=question,
                            rating=rating,
                        )
                        for question, rating in zip(questions, ratings)
                    )
                    enrollment.is_submitted = True
                    enrollments_to_mark.append(enrollment)
                    created_feedback_count += 1

            QuestionnaireResponse.objects.bulk_create(response_objects)
            StudentEnrollment.objects.bulk_update(enrollments_to_mark, ["is_submitted"])

        self.stdout.write(self.style.SUCCESS("Rodelou SET mock evaluations are ready."))
        self.stdout.write(f"  Period: {period.display_label} (id={period.id})")
        self.stdout.write(f"  Classes: {', '.join(offering.course_code for offering in populated_offerings)}")
        self.stdout.write(f"  Students: 15 shared across all three classes")
        self.stdout.write(f"  New feedback: {created_feedback_count}")
        self.stdout.write(f"  Existing mock feedback retained: {existing_feedback_count}")
        self.stdout.write(f"  Questionnaire responses created: {len(response_objects)}")
        self.stdout.write("  Sentiment status: pending analysis")
