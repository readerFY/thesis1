from datetime import date, datetime

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import (
    AcademicYear,
    AcademicCurriculum,
    AcademicCollege,
    AcademicCourse,
    AcademicDepartment,
    AcademicSubject,
    CourseOffering,
    EvaluationCode,
    EvaluationPeriod,
    EvaluationReportApproval,
    EvaluationReportRelease,
    Feedback,
    Semester,
    StudentEnrollment,
    UserProfile,
)


class Command(BaseCommand):
    help = (
        "Seeds demo data for AY 2024-2025 and AY 2025-2026 (1st Semester) so period filtering "
        "can be demonstrated on secretary/admin and teacher pages."
    )

    PERIOD_DEFINITIONS = (
        {
            "name": "Demo Historical Evaluation",
            "academic_year": "2024-2025",
            "semester": "1st",
            "start_date": date(2024, 8, 19),
            "end_date": date(2024, 12, 20),
            "is_open": False,
            "description": "Historical demo period for AY 2024-2025 1st Semester.",
        },
        {
            "name": "Demo Comparative Evaluation",
            "academic_year": "2025-2026",
            "semester": "1st",
            "start_date": date(2025, 8, 18),
            "end_date": date(2025, 12, 19),
            "is_open": False,
            "description": "Comparative demo period for AY 2025-2026 1st Semester.",
        },
    )

    SECRETARY_USERNAME = "demo_secretary"
    TEACHER_USERNAMES = ("demo_teacher_alvarez", "demo_teacher_reyes")
    SUPERVISOR_USERNAME = "demo_supervisor_chair"
    STUDENT_USERNAMES = tuple(f"demo_student_{idx:02d}" for idx in range(1, 13))
    DEMO_PASSWORD = "DemoPass123!"

    def handle(self, *args, **options):
        with transaction.atomic():
            secretary = self._upsert_user(
                username=self.SECRETARY_USERNAME,
                first_name="Mara",
                last_name="Santos",
                email="demo.secretary@example.com",
                role="admin",
            )
            teacher_alvarez = self._upsert_user(
                username=self.TEACHER_USERNAMES[0],
                first_name="Ana",
                last_name="Alvarez",
                email="demo.alvarez@example.com",
                role="teacher",
            )
            teacher_reyes = self._upsert_user(
                username=self.TEACHER_USERNAMES[1],
                first_name="Ben",
                last_name="Reyes",
                email="demo.reyes@example.com",
                role="teacher",
            )
            supervisor = self._upsert_user(
                username=self.SUPERVISOR_USERNAME,
                first_name="Carlo",
                last_name="Mendoza",
                email="demo.supervisor@example.com",
                role="supervisor",
                supervisor_type="chairperson",
            )

            students = []
            for idx, username in enumerate(self.STUDENT_USERNAMES, start=1):
                students.append(
                    self._upsert_user(
                        username=username,
                        first_name=f"Student{idx}",
                        last_name="Demo",
                        email=f"{username}@example.com",
                        role="student",
                    )
                )

            offerings = self._upsert_offerings(teacher_alvarez, teacher_reyes)
            seed_summaries = []
            for period_cfg in self.PERIOD_DEFINITIONS:
                period = self._upsert_period(period_cfg)
                self._clear_old_demo_rows(
                    period,
                    offerings,
                    students,
                    supervisor,
                    [teacher_alvarez, teacher_reyes],
                )
                self._seed_codes(period, offerings, secretary)
                submission_rows = self._seed_student_enrollments_and_feedback(period, offerings, students)
                self._seed_supervisor_feedback(period, supervisor, [teacher_alvarez, teacher_reyes])
                self._seed_releases(period, secretary, [teacher_alvarez, teacher_reyes])
                seed_summaries.append({"period": period, "submissions": submission_rows})

        self.stdout.write(self.style.SUCCESS("Demo period data seeded successfully."))
        self.stdout.write("")
        self.stdout.write("Use these demo accounts:")
        self.stdout.write(f"  Secretary/Admin: {self.SECRETARY_USERNAME} / {self.DEMO_PASSWORD}")
        self.stdout.write(f"  Teacher 1: {self.TEACHER_USERNAMES[0]} / {self.DEMO_PASSWORD}")
        self.stdout.write(f"  Teacher 2: {self.TEACHER_USERNAMES[1]} / {self.DEMO_PASSWORD}")
        self.stdout.write("")
        self.stdout.write("Seed summary:")
        self.stdout.write(f"  Offerings: {len(offerings)}")
        for summary in seed_summaries:
            period = summary["period"]
            self.stdout.write(f"  Period: {period.display_label} (id={period.id})")
            self.stdout.write(f"    Student submissions created: {summary['submissions']}")
            self.stdout.write("    Supervisor submissions created: 2")
            self.stdout.write("    Released reports: 2")

    def _upsert_period(self, period_cfg):
        academic_year_ref, _ = AcademicYear.objects.get_or_create(ay_name=period_cfg["academic_year"])
        semester_ref, _ = Semester.objects.get_or_create(
            semester_name=period_cfg["semester"],
            academic_year=academic_year_ref,
        )
        period, _ = EvaluationPeriod.objects.get_or_create(
            name=period_cfg["name"],
            academic_year_ref=academic_year_ref,
            semester_ref=semester_ref,
            defaults={
                "start_date": period_cfg["start_date"],
                "end_date": period_cfg["end_date"],
                "is_open": period_cfg["is_open"],
                "description": period_cfg["description"],
            },
        )
        period.academic_year_ref = academic_year_ref
        period.semester_ref = semester_ref
        period.start_date = period_cfg["start_date"]
        period.end_date = period_cfg["end_date"]
        period.is_open = period_cfg["is_open"]
        period.description = period_cfg["description"]
        period.save(
            update_fields=[
                "academic_year_ref",
                "semester_ref",
                "start_date",
                "end_date",
                "is_open",
                "description",
            ]
        )
        return period

    def _upsert_user(
        self,
        username,
        first_name,
        last_name,
        email,
        role,
        supervisor_type="",
    ):
        user, _ = User.objects.get_or_create(username=username)
        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        user.is_staff = role in {"admin", "superadmin"}
        user.is_superuser = role == "superadmin"
        user.set_password(self.DEMO_PASSWORD)
        user.save()

        profile, _ = UserProfile.objects.get_or_create(user=user, defaults={"role": role})
        profile.role = role
        profile.supervisor_type = supervisor_type if role == "supervisor" else ""
        # Keep scope blank so dean-approval scope rules do not interfere with demo sending.
        profile.college = None
        profile.department = None
        profile.course = None
        profile.save()
        return user

    def _upsert_offerings(self, teacher_alvarez, teacher_reyes):
        college, _ = AcademicCollege.objects.get_or_create(name="Demo College of Computing", defaults={"code": "DCC"})
        department, _ = AcademicDepartment.objects.get_or_create(
            college=college,
            name="Demo Department of Information Technology",
            defaults={"code": "DIT"},
        )

        course_bsit, _ = AcademicCourse.objects.get_or_create(
            department=department,
            name="BS Information Technology",
            defaults={"code": "BSIT"},
        )
        course_bscs, _ = AcademicCourse.objects.get_or_create(
            department=department,
            name="BS Computer Science",
            defaults={"code": "BSCS"},
        )

        definitions = [
            {
                "teacher": teacher_alvarez,
                "course": course_bsit,
                "subject_code": "DEMO-IT101",
                "subject_title": "Introduction to Computing",
                "year_level": "1",
                "section": "A",
                "semester": "1st",
            },
            {
                "teacher": teacher_alvarez,
                "course": course_bsit,
                "subject_code": "DEMO-IT102",
                "subject_title": "Computer Programming 1",
                "year_level": "1",
                "section": "B",
                "semester": "1st",
            },
            {
                "teacher": teacher_reyes,
                "course": course_bscs,
                "subject_code": "DEMO-CS201",
                "subject_title": "Data Structures",
                "year_level": "2",
                "section": "A",
                "semester": "1st",
            },
        ]

        offerings = []
        for item in definitions:
            curriculum, _ = AcademicCurriculum.objects.get_or_create(
                course=item["course"],
                curriculum_name=f"{item['course'].name} Curriculum",
            )
            subject, _ = AcademicSubject.objects.get_or_create(
                curriculum=curriculum,
                course=item["course"],
                subject_code=item["subject_code"],
                defaults={
                    "year_level": item["year_level"],
                    "semester": "1",
                    "subject_title": item["subject_title"],
                    "subject_description": "",
                    "hours_lecture": 3.0,
                    "hours_laboratory": 0.0,
                    "units_lecture": 3.0,
                    "units_laboratory": 0.0,
                    "units_total": 3.0,
                    "prerequisites": "NONE",
                },
            )
            if subject.curriculum_id != curriculum.id:
                subject.curriculum = curriculum
                subject.save(update_fields=["curriculum"])
            if subject.course_id != item["course"].id:
                subject.course = item["course"]
                subject.save(update_fields=["course"])
            semester_ref = (
                Semester.objects.filter(
                    semester_name=item["semester"],
                    academic_year__isnull=True,
                )
                .order_by("semester_id")
                .first()
            )
            if semester_ref is None:
                semester_ref = Semester.objects.create(
                    semester_name=item["semester"],
                    academic_year=None,
                )
            offering, _ = CourseOffering.objects.get_or_create(
                teacher=item["teacher"],
                subject=subject,
                semester_ref=semester_ref,
                year_level=item["year_level"],
                section=item["section"],
                defaults={"course": item["course"]},
            )
            offering.course = item["course"]
            offering.subject = subject
            offering.semester_ref = semester_ref
            offering.save(update_fields=["course", "subject", "semester_ref"])
            offerings.append(offering)
        return offerings

    def _clear_old_demo_rows(self, period, offerings, students, supervisor, teachers):
        EvaluationReportRelease.objects.filter(period=period, teacher__in=teachers).delete()
        EvaluationReportApproval.objects.filter(period=period, teacher__in=teachers).delete()
        EvaluationCode.objects.filter(period=period, offering__in=offerings).delete()
        StudentEnrollment.objects.filter(period=period, offering__in=offerings, student__in=students).delete()

        Feedback.objects.filter(period=period).filter(
            Q(offering__in=offerings, student__in=students)
            | Q(evaluator_role="supervisor", teacher__in=teachers, student=supervisor)
        ).delete()

    def _seed_codes(self, period, offerings, secretary):
        for offering in offerings:
            EvaluationCode.objects.create(
                offering=offering,
                period=period,
                created_by=secretary,
                is_active=False,
            )

    def _seed_student_enrollments_and_feedback(self, period, offerings, students):
        comments_positive = [
            "Explains topics clearly and keeps discussions organized.",
            "Gives practical examples that help us understand lessons.",
            "Provides fair assessments and returns feedback promptly.",
            "Class activities are engaging and well prepared.",
            "The pacing is appropriate and easy to follow.",
            "Encourages participation and answers questions well.",
        ]
        comments_negative = [
            "Some topics moved too fast for the class.",
            "Instructions were unclear in a few activities.",
            "Could improve consistency in class reminders.",
            "Needs more examples for difficult concepts.",
        ]

        submission_count = 0
        offering_student_map = {
            offerings[0]: students[0:8],
            offerings[1]: students[4:12],
            offerings[2]: students[2:10],
        }

        for offering_idx, offering in enumerate(offerings):
            enrolled_students = offering_student_map[offering]
            submitted_limit = 6
            for student_idx, student in enumerate(enrolled_students):
                is_submitted = student_idx < submitted_limit
                StudentEnrollment.objects.create(
                    student=student,
                    offering=offering,
                    period=period,
                    is_submitted=is_submitted,
                )
                if not is_submitted:
                    continue

                score_base = 34 + ((student_idx + offering_idx * 3) % 15)
                total_score = max(25, min(50, score_base))
                computed_rating = round((total_score / 50.0) * 100.0, 2)
                is_positive = computed_rating >= 78.0
                comment_pool = comments_positive if is_positive else comments_negative
                text = comment_pool[(student_idx + offering_idx) % len(comment_pool)]
                confidence = round(0.68 + (((student_idx + offering_idx) % 6) * 0.05), 2)

                feedback = Feedback.objects.create(
                    student=student,
                    teacher=offering.teacher,
                    offering=offering,
                    period=period,
                    text=text,
                    evaluator_role="student",
                    total_questionnaire_score=total_score,
                    computed_rating=computed_rating,
                    predicted_label="positive" if is_positive else "negative",
                    confidence=confidence,
                )
                base_year = int((period.academic_year or "2024-2025").split("-")[0])
                feedback.created_at = timezone.make_aware(
                    datetime(base_year, 10, 5 + (student_idx % 20), 9 + (offering_idx % 3), 15, 0)
                )
                feedback.save(update_fields=["created_at"])
                submission_count += 1

        return submission_count

    def _seed_supervisor_feedback(self, period, supervisor, teachers):
        supervisor_rows = [
            {"teacher": teachers[0], "score": 44, "rating": 88.0},
            {"teacher": teachers[1], "score": 42, "rating": 84.0},
        ]
        for idx, row in enumerate(supervisor_rows):
            feedback = Feedback.objects.create(
                student=supervisor,
                teacher=row["teacher"],
                offering=None,
                period=period,
                text="Supervisor evaluation completed for historical demo data.",
                evaluator_role="supervisor",
                total_questionnaire_score=row["score"],
                computed_rating=row["rating"],
                predicted_label="positive",
                confidence=0.9,
            )
            base_year = int((period.academic_year or "2024-2025").split("-")[0])
            feedback.created_at = timezone.make_aware(datetime(base_year, 12, 1 + idx, 14, 30, 0))
            feedback.save(update_fields=["created_at"])

    def _seed_releases(self, period, secretary, teachers):
        for idx, teacher in enumerate(teachers):
            base_year = int((period.academic_year or "2024-2025").split("-")[0]) + 1
            EvaluationReportRelease.objects.create(
                teacher=teacher,
                period=period,
                sent_by=secretary,
                sent_at=timezone.make_aware(datetime(base_year, 1, 8 + idx, 10, 0, 0)),
            )
