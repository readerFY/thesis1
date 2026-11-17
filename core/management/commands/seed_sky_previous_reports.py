from datetime import date, datetime

from django.contrib.auth.hashers import make_password
from django.contrib.auth import get_user_model

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import (
    AcademicCollege,
    AcademicCourse,
    AcademicCurriculum,
    AcademicSubject,
    AcademicYear,
    CourseOffering,
    EvaluationCode,
    EvaluationPeriod,
    EvaluationReportApproval,
    EvaluationReportRelease,
    Feedback,
    QuestionnaireResponse,
    Semester,
    StudentEnrollment,
    UserProfile,
    set_user_roles,
)
from core.view_helpers.questionnaires import questionnaire_questions_for_period


User = get_user_model()


class Command(BaseCommand):
    help = "Seeds released previous-period reports for the Sky Trial teacher account."

    STUDENT_PREFIX = "skyhist_student_"
    SUBJECT_PREFIX = "SKYH-"
    DEMO_PASSWORD = "DemoPass123!"

    PERIODS = (
        {
            "academic_year": "2024-2025",
            "semester": "1st",
            "start_date": date(2024, 8, 19),
            "end_date": date(2024, 12, 20),
        },
        {
            "academic_year": "2025-2026",
            "semester": "1st",
            "start_date": date(2025, 8, 18),
            "end_date": date(2025, 12, 19),
        },
    )

    SUBJECTS = (
        ("Computer Architecture", "1", "A"),
        ("Operating Systems", "4", "B"),
    )

    COMMENTS = (
        "The instructor explains difficult ideas clearly and relates them to practical examples.",
        "Class discussions are organized and the teacher encourages participation.",
        "The course materials are helpful and easy to review after class.",
        "Activities support the lessons and make the subject easier to understand.",
        "Some topics would benefit from additional sample problems before assessments.",
        "The teacher answers questions respectfully and gives useful feedback.",
        "Assessment instructions are clear and the grading criteria are explained well.",
        "Lessons are well prepared, though reminders could be announced earlier sometimes.",
        "The pacing is manageable and students are guided during complex topics.",
        "The learning environment feels respectful and focused.",
    )

    SEF_COMMENTS = (
        "Classroom observation shows clear lesson delivery, prepared materials, and respectful engagement.",
        "The faculty member demonstrates strong content knowledge and fair assessment practices.",
    )

    def add_arguments(self, parser):
        parser.add_argument("--feedbacks-per-subject", type=int, default=12)
        parser.add_argument("--reset", action="store_true")

    def handle(self, *args, **options):
        teacher = User.objects.filter(username="Sky").first()
        if not teacher:
            raise CommandError("Teacher account 'Sky' was not found.")

        cosadmin = User.objects.filter(username="cosadmin").first()
        if not cosadmin:
            raise CommandError("COS admin account 'cosadmin' was not found.")

        dean = User.objects.filter(username="Joy").first()
        if not dean:
            raise CommandError("Dean account 'Joy' was not found.")

        chairperson = User.objects.filter(username="cosSupervisor").first()
        if not chairperson:
            raise CommandError("Chairperson account 'cosSupervisor' was not found.")

        feedbacks_per_subject = max(1, int(options["feedbacks_per_subject"]))

        with transaction.atomic():
            periods = [self._period_for(cfg) for cfg in self.PERIODS]
            if options["reset"]:
                self._clear_previous_seed(periods, teacher)

            college = self._cos_college()
            course = self._teacher_course(teacher, college)
            students = self._upsert_students(feedbacks_per_subject * len(self.SUBJECTS) * len(periods), college, course)

            created_feedback = 0
            student_cursor = 0
            for period_idx, period in enumerate(periods):
                offerings = self._upsert_offerings(period, teacher, course, period_idx)
                for offering_idx, offering in enumerate(offerings):
                    for comment_idx in range(feedbacks_per_subject):
                        student = students[student_cursor]
                        student_cursor += 1
                        self._seed_student_row(period, offering, teacher, student, period_idx, offering_idx, comment_idx)
                        created_feedback += 1
                self._seed_sef_row(period, teacher, chairperson, period_idx)
                self._approve_and_release(period, teacher, dean, cosadmin, period_idx)

        self.stdout.write(self.style.SUCCESS("Sky previous reports seeded successfully."))
        self.stdout.write(f"  Teacher: {teacher.get_full_name() or teacher.username}")
        self.stdout.write(f"  Periods released: {', '.join(period.display_label for period in periods)}")
        self.stdout.write(f"  Student feedback rows: {created_feedback}")
        self.stdout.write(f"  SEF feedback rows: {len(periods)}")

    def _period_for(self, cfg):
        academic_year, _ = AcademicYear.objects.get_or_create(ay_name=cfg["academic_year"])
        semester, _ = Semester.objects.get_or_create(
            academic_year=academic_year,
            semester_name=cfg["semester"],
            defaults={
                "start_date": cfg["start_date"],
                "end_date": cfg["end_date"],
                "is_active": False,
            },
        )
        period = (
            EvaluationPeriod.objects.filter(
                academic_year_ref=academic_year,
                semester_ref=semester,
            )
            .order_by("id")
            .first()
        )
        if period is None:
            period = EvaluationPeriod.objects.create(
                name="Historical Evaluation",
                academic_year_ref=academic_year,
                semester_ref=semester,
                start_date=cfg["start_date"],
                end_date=cfg["end_date"],
                is_open=False,
                description="Historical report demo period.",
            )
        else:
            period.start_date = period.start_date or cfg["start_date"]
            period.end_date = period.end_date or cfg["end_date"]
            period.is_open = False
            period.save(update_fields=["start_date", "end_date", "is_open"])
        return period

    def _cos_college(self):
        college = AcademicCollege.objects.filter(name__iexact="College of Sciences").first()
        if not college:
            raise CommandError("College of Sciences was not found.")
        return college

    def _teacher_course(self, teacher, college):
        profile = getattr(teacher, "userprofile", None)
        if profile and profile.course_id:
            return profile.course
        course = AcademicCourse.objects.filter(department__college=college, code__iexact="BSCS").first()
        if not course:
            course = AcademicCourse.objects.filter(department__college=college).order_by("id").first()
        if not course:
            raise CommandError("No COS course was found for Sky's historical reports.")
        return course

    def _upsert_students(self, count, college, course):
        password_hash = make_password(self.DEMO_PASSWORD)
        department = course.department if course else college.departments.order_by("id").first()
        students = []
        first_names = (
            "Alyssa",
            "Brent",
            "Camille",
            "Diane",
            "Ezekiel",
            "Faith",
            "Gio",
            "Hazel",
            "Ianna",
            "Jasper",
            "Kaye",
            "Luis",
        )
        last_names = (
            "Abella",
            "Bautista",
            "Cabatingan",
            "Dela Cruz",
            "Escala",
            "Flores",
            "Garcia",
            "Hidalgo",
            "Imperial",
            "Jumawan",
            "Labrador",
            "Mendoza",
        )
        for idx in range(1, count + 1):
            username = f"{self.STUDENT_PREFIX}{idx:03d}"
            user, _ = User.objects.get_or_create(username=username)
            user.first_name = first_names[(idx - 1) % len(first_names)]
            user.last_name = last_names[(idx - 1) % len(last_names)]
            user.email = f"{username}@bisu.edu.ph"
            user.password = password_hash
            user.is_staff = False
            user.is_superuser = False
            user.save()
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.college = college
            profile.department = department
            profile.course = course
            profile.supervisor_type = ""
            profile.save()
            set_user_roles(user, ["student"])
            students.append(user)
        return students

    def _upsert_offerings(self, period, teacher, course, period_idx):
        curriculum, _ = AcademicCurriculum.objects.get_or_create(
            course=course,
            curriculum_name=f"{course.name} Sky Historical Demo Curriculum",
        )
        offerings = []
        for subject_idx, (title, year_level, section) in enumerate(self.SUBJECTS, start=1):
            subject_code = f"{self.SUBJECT_PREFIX}{period_idx + 1}{subject_idx:02d}"
            subject, _ = AcademicSubject.objects.get_or_create(
                curriculum=curriculum,
                subject_code=subject_code,
                defaults={
                    "course": course,
                    "subject_title": title,
                    "year_level": year_level,
                    "semester": "1",
                },
            )
            subject.course = course
            subject.subject_title = title
            subject.year_level = year_level
            subject.semester = "1"
            subject.save(update_fields=["course", "subject_title", "year_level", "semester"])
            offering, _ = CourseOffering.objects.get_or_create(
                teacher=teacher,
                subject=subject,
                academic_year_ref=period.academic_year_ref,
                semester_ref=period.semester_ref,
                year_level=year_level,
                section=section,
                defaults={"course": course},
            )
            offering.course = course
            offering.save(update_fields=["course"])
            EvaluationCode.objects.get_or_create(
                offering=offering,
                period=period,
                defaults={"created_by": User.objects.filter(username="cosadmin").first(), "is_active": False},
            )
            offerings.append(offering)
        return offerings

    def _seed_student_row(self, period, offering, teacher, student, period_idx, offering_idx, comment_idx):
        StudentEnrollment.objects.update_or_create(
            student=student,
            offering=offering,
            period=period,
            defaults={"is_submitted": True},
        )
        total_score = 64 + ((period_idx * 3 + offering_idx + comment_idx) % 10)
        computed_rating = round((total_score / 75.0) * 100.0, 2)
        label = "positive" if comment_idx % 5 else "negative"
        feedback = Feedback.objects.create(
            student=student,
            teacher=teacher,
            offering=offering,
            period=period,
            text=self.COMMENTS[(comment_idx + offering_idx) % len(self.COMMENTS)],
            evaluator_role="student",
            total_questionnaire_score=total_score,
            computed_rating=computed_rating,
            predicted_label=label,
            confidence=0.84 if label == "positive" else 0.72,
        )
        base_year = int(period.academic_year.split("-")[0])
        feedback.created_at = timezone.make_aware(
            datetime(base_year, 10, 3 + (comment_idx % 20), 9 + (offering_idx % 2), 30, 0)
        )
        feedback.save(update_fields=["created_at"])

    def _seed_sef_row(self, period, teacher, chairperson, period_idx):
        questions = list(questionnaire_questions_for_period(period, "supervisor"))
        ratings = [5 if (idx + period_idx) % 6 else 4 for idx, _question in enumerate(questions, start=1)]
        if questions:
            total_score = sum(ratings)
            computed_rating = round((total_score / (len(questions) * 5.0)) * 100.0, 2)
        else:
            total_score = 70
            computed_rating = 93.33
        feedback = Feedback.objects.create(
            student=chairperson,
            teacher=teacher,
            offering=None,
            period=period,
            text=self.SEF_COMMENTS[period_idx % len(self.SEF_COMMENTS)],
            evaluator_role="supervisor",
            total_questionnaire_score=total_score,
            computed_rating=computed_rating,
            predicted_label="positive",
            confidence=0.91,
        )
        base_year = int(period.academic_year.split("-")[0])
        feedback.created_at = timezone.make_aware(datetime(base_year, 12, 5, 14, 15 + period_idx, 0))
        feedback.save(update_fields=["created_at"])
        if questions:
            QuestionnaireResponse.objects.bulk_create(
                [
                    QuestionnaireResponse(feedback=feedback, question=question, rating=rating)
                    for question, rating in zip(questions, ratings)
                ]
            )

    def _approve_and_release(self, period, teacher, dean, cosadmin, period_idx):
        approved_at = timezone.make_aware(datetime(int(period.academic_year.split("-")[0]) + 1, 1, 8, 10, period_idx, 0))
        EvaluationReportApproval.objects.update_or_create(
            teacher=teacher,
            period=period,
            defaults={
                "status": "approved",
                "approved_by": dean,
                "approved_at": approved_at,
                "remarks": "Historical report approved for demo review.",
            },
        )
        EvaluationReportRelease.objects.update_or_create(
            teacher=teacher,
            period=period,
            defaults={
                "sent_by": cosadmin,
                "sent_at": approved_at,
            },
        )

    def _clear_previous_seed(self, periods, teacher):
        Feedback.objects.filter(period__in=periods).filter(
            Q(student__username__startswith=self.STUDENT_PREFIX)
            | Q(offering__subject__subject_code__startswith=self.SUBJECT_PREFIX)
            | Q(student__username="cosSupervisor", teacher=teacher, evaluator_role="supervisor")
        ).delete()
        StudentEnrollment.objects.filter(period__in=periods).filter(
            Q(student__username__startswith=self.STUDENT_PREFIX)
            | Q(offering__subject__subject_code__startswith=self.SUBJECT_PREFIX)
        ).delete()
        demo_offerings = CourseOffering.objects.filter(
            teacher=teacher,
            subject__subject_code__startswith=self.SUBJECT_PREFIX,
            academic_year_ref__in=[period.academic_year_ref for period in periods],
            semester_ref__in=[period.semester_ref for period in periods],
        )
        EvaluationCode.objects.filter(period__in=periods, offering__in=demo_offerings).delete()
        EvaluationReportRelease.objects.filter(period__in=periods, teacher=teacher).delete()
        EvaluationReportApproval.objects.filter(period__in=periods, teacher=teacher).delete()
        demo_offerings.delete()
        AcademicSubject.objects.filter(subject_code__startswith=self.SUBJECT_PREFIX).delete()
