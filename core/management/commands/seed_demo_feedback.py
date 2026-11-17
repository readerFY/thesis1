from datetime import date, datetime

from django.contrib.auth import get_user_model

from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import (
    AcademicCollege,
    AcademicCourse,
    AcademicCurriculum,
    AcademicDepartment,
    AcademicSubject,
    AcademicYear,
    CourseOffering,
    EvaluationCode,
    EvaluationPeriod,
    EvaluationReportApproval,
    EvaluationReportRelease,
    Feedback,
    Semester,
    StudentEnrollment,
    UserProfile,
    set_user_roles,
)


User = get_user_model()


class Command(BaseCommand):
    help = "Seeds a larger defense demo dataset with many subjects and realistic feedback."

    DEMO_PASSWORD = "DemoPass123!"
    PERIOD_NAME = "Demo Analysis Batch"
    ACADEMIC_YEAR = "2026-2027"
    SEMESTER = "1st"

    POSITIVE_COMMENTS = (
        "The instructor explains the lessons clearly and gives practical examples.",
        "The class is organized, and the activities help me understand the topic.",
        "The teacher answers questions respectfully and encourages participation.",
        "Lessons are well prepared, and the pacing is easy to follow.",
        "The instructor gives useful feedback that helps students improve.",
        "Class discussions are engaging and connected to real situations.",
        "The requirements are clear, and grading feels fair.",
        "The teacher makes difficult topics easier to understand.",
        "I appreciate the patience and consistency during discussions.",
        "The course materials are helpful and easy to review.",
    )
    NEGATIVE_COMMENTS = (
        "Some instructions were unclear and caused confusion during activities.",
        "The pacing was too fast for several difficult lessons.",
        "More examples would help students understand the harder topics.",
        "Announcements could be more consistent before deadlines.",
        "The class would improve with more guided practice.",
        "Some feedback on submitted work arrived later than expected.",
    )
    SUBJECT_TITLES = (
        "Introduction to Computing",
        "Computer Programming 1",
        "Data Structures and Algorithms",
        "Discrete Structures",
        "Information Management",
        "Web Systems and Technologies",
        "Operating Systems",
        "Human Computer Interaction",
        "Application Development",
        "Capstone Project Preparation",
    )
    TEACHER_NAMES = (
        ("Ana", "Alvarez"),
        ("Ben", "Reyes"),
        ("Carlo", "Mendoza"),
        ("Dina", "Santos"),
        ("Eli", "Navarro"),
        ("Faye", "Cruz"),
        ("Gino", "Ramos"),
        ("Hana", "Lim"),
        ("Ivan", "Torres"),
        ("Jessa", "Garcia"),
        ("Karlo", "Dela Cruz"),
        ("Lia", "Mabini"),
    )

    def add_arguments(self, parser):
        parser.add_argument("--teachers", type=int, default=8)
        parser.add_argument("--subjects-per-teacher", type=int, default=3)
        parser.add_argument("--feedbacks-per-subject", type=int, default=20)
        parser.add_argument(
            "--pending",
            type=int,
            default=40,
            help="Total student feedback items left pending for live sentiment analysis.",
        )
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Delete this command's previous demo rows before seeding again.",
        )

    def handle(self, *args, **options):
        teacher_count = max(1, min(int(options["teachers"]), len(self.TEACHER_NAMES)))
        subjects_per_teacher = max(1, int(options["subjects_per_teacher"]))
        feedbacks_per_subject = max(1, int(options["feedbacks_per_subject"]))
        pending_target = max(0, int(options["pending"]))
        password_hash = make_password(self.DEMO_PASSWORD)

        with transaction.atomic():
            college, department, course = self._demo_scope()
            secretary = self._upsert_user(
                "demo_batch_secretary",
                "Mara",
                "Santos",
                "demo.batch.secretary@example.com",
                "admin",
                college=college,
                department=department,
                course=course,
                password_hash=password_hash,
            )
            chairperson = self._upsert_user(
                "demo_batch_chair",
                "Nora",
                "Villanueva",
                "demo.batch.chair@example.com",
                "supervisor",
                college=college,
                department=department,
                course=course,
                password_hash=password_hash,
                supervisor_type="chairperson",
            )
            dean = self._upsert_user(
                "demo_batch_dean",
                "Oscar",
                "Rivera",
                "demo.batch.dean@example.com",
                "supervisor",
                college=college,
                department=department,
                course=course,
                password_hash=password_hash,
                supervisor_type="dean",
            )
            period = self._upsert_period()
            semester = period.semester_ref
            teachers = [
                self._upsert_user(
                    f"demo_batch_teacher_{idx:02d}",
                    first_name,
                    last_name,
                    f"demo.batch.teacher{idx:02d}@example.com",
                    "teacher",
                    college=college,
                    department=department,
                    course=course,
                    password_hash=password_hash,
                )
                for idx, (first_name, last_name) in enumerate(self.TEACHER_NAMES[:teacher_count], start=1)
            ]

            if options["reset"]:
                self._clear_previous_demo(period, teachers)

            students = [
                self._upsert_user(
                    f"demo_batch_student_{idx:03d}",
                    f"Student{idx:03d}",
                    "Demo",
                    f"demo.batch.student{idx:03d}@example.com",
                    "student",
                    college=college,
                    department=department,
                    course=course,
                    password_hash=password_hash,
                )
                for idx in range(1, (teacher_count * subjects_per_teacher * feedbacks_per_subject) + 1)
            ]

            curriculum, _ = AcademicCurriculum.objects.get_or_create(
                course=course,
                curriculum_name=f"{course.name} Demo Curriculum",
            )

            offerings = []
            pending_created = 0
            student_cursor = 0
            feedback_created = 0
            for teacher_idx, teacher in enumerate(teachers, start=1):
                for subject_idx in range(1, subjects_per_teacher + 1):
                    global_subject_idx = ((teacher_idx - 1) * subjects_per_teacher) + subject_idx
                    subject = self._upsert_subject(curriculum, course, global_subject_idx)
                    offering = self._upsert_offering(
                        teacher,
                        course,
                        subject,
                        semester,
                        year_level=str(((subject_idx - 1) % 4) + 1),
                        section=chr(ord("A") + ((teacher_idx + subject_idx) % 5)),
                    )
                    offerings.append(offering)
                    EvaluationCode.objects.get_or_create(
                        offering=offering,
                        period=period,
                        defaults={"created_by": secretary, "is_active": False},
                    )

                    for feedback_idx in range(feedbacks_per_subject):
                        student = students[student_cursor]
                        student_cursor += 1
                        StudentEnrollment.objects.get_or_create(
                            student=student,
                            offering=offering,
                            period=period,
                            defaults={"is_submitted": True},
                        )
                        leave_pending = pending_created < pending_target
                        self._create_feedback(
                            student,
                            teacher,
                            offering,
                            period,
                            feedback_idx,
                            global_subject_idx,
                            leave_pending=leave_pending,
                        )
                        pending_created += 1 if leave_pending else 0
                        feedback_created += 1

        self.stdout.write(self.style.SUCCESS("Defense demo feedback seeded successfully."))
        self.stdout.write(f"  Period: {period.display_label} (id={period.id}, closed)")
        self.stdout.write(f"  College: {college.name}")
        self.stdout.write(f"  Teachers: {len(teachers)}")
        self.stdout.write(f"  Subjects: {len(offerings)}")
        self.stdout.write(f"  Student feedbacks: {feedback_created}")
        self.stdout.write(f"  Pending for live analysis: {pending_created}")
        self.stdout.write(f"  Demo secretary: demo_batch_secretary / {self.DEMO_PASSWORD}")
        self.stdout.write(f"  Demo chairperson: demo_batch_chair / {self.DEMO_PASSWORD}")
        self.stdout.write(f"  Demo dean: demo_batch_dean / {self.DEMO_PASSWORD}")

    def _demo_scope(self):
        profile = (
            UserProfile.objects.filter(user__is_staff=True, college__isnull=False)
            .select_related("college", "department", "course")
            .order_by("id")
            .first()
        )
        if profile and profile.college and profile.department and profile.course:
            return profile.college, profile.department, profile.course

        college, _ = AcademicCollege.objects.get_or_create(
            name="Demo College of Computing",
            defaults={"code": "DCC"},
        )
        department, _ = AcademicDepartment.objects.get_or_create(
            college=college,
            name="Demo Department of Information Technology",
            defaults={"code": "DIT"},
        )
        course, _ = AcademicCourse.objects.get_or_create(
            department=department,
            name="BS Information Technology",
            defaults={"code": "BSIT"},
        )
        return college, department, course

    def _upsert_period(self):
        ay, _ = AcademicYear.objects.get_or_create(ay_name=self.ACADEMIC_YEAR)
        semester, _ = Semester.objects.get_or_create(academic_year=ay, semester_name=self.SEMESTER)
        period, _ = EvaluationPeriod.objects.get_or_create(
            name=self.PERIOD_NAME,
            academic_year_ref=ay,
            semester_ref=semester,
            defaults={
                "start_date": date(2026, 8, 17),
                "end_date": date(2026, 12, 18),
                "is_open": False,
                "description": "Closed demo period with realistic feedback volume for defense.",
            },
        )
        period.start_date = date(2026, 8, 17)
        period.end_date = date(2026, 12, 18)
        period.is_open = False
        period.description = "Closed demo period with realistic feedback volume for defense."
        period.save(update_fields=["start_date", "end_date", "is_open", "description"])
        return period

    def _upsert_user(
        self,
        username,
        first_name,
        last_name,
        email,
        role,
        college,
        department,
        course,
        password_hash,
        supervisor_type="",
    ):
        user, _ = User.objects.get_or_create(username=username)
        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        user.is_staff = role == "admin"
        user.is_superuser = False
        user.password = password_hash
        user.save()
        profile, _ = UserProfile.objects.get_or_create(user=user)
        profile.college = college
        profile.department = department
        profile.course = course
        profile.supervisor_type = supervisor_type if role == "supervisor" else ""
        if role in {"teacher", "supervisor"} and not profile.faculty_rank:
            profile.faculty_rank = "instructor_i"
        profile.save()
        set_user_roles(user, [role], supervisor_type=profile.supervisor_type)
        return user

    def _clear_previous_demo(self, period, teachers):
        usernames = Q(student__username__startswith="demo_batch_student_") | Q(
            teacher__username__startswith="demo_batch_teacher_"
        )
        Feedback.objects.filter(period=period).filter(usernames).delete()
        StudentEnrollment.objects.filter(
            period=period,
            student__username__startswith="demo_batch_student_",
        ).delete()
        EvaluationCode.objects.filter(period=period, offering__teacher__in=teachers).delete()
        EvaluationReportRelease.objects.filter(period=period, teacher__in=teachers).delete()
        EvaluationReportApproval.objects.filter(period=period, teacher__in=teachers).delete()

    def _upsert_subject(self, curriculum, course, subject_number):
        title = self.SUBJECT_TITLES[(subject_number - 1) % len(self.SUBJECT_TITLES)]
        subject, _ = AcademicSubject.objects.get_or_create(
            curriculum=curriculum,
            subject_code=f"DEMO-{subject_number:03d}",
            defaults={
                "course": course,
                "year_level": str(((subject_number - 1) % 4) + 1),
                "semester": "1",
                "subject_title": title,
            },
        )
        subject.course = course
        subject.subject_title = title
        subject.save(update_fields=["course", "subject_title"])
        return subject

    def _upsert_offering(self, teacher, course, subject, semester, year_level, section):
        offering, _ = CourseOffering.objects.get_or_create(
            teacher=teacher,
            subject=subject,
            academic_year_ref=semester.academic_year,
            semester_ref=semester,
            year_level=year_level,
            section=section,
            defaults={"course": course},
        )
        offering.course = course
        offering.save(update_fields=["course"])
        return offering

    def _create_feedback(self, student, teacher, offering, period, feedback_idx, subject_idx, leave_pending):
        is_positive = (feedback_idx + subject_idx) % 5 != 0
        comment_pool = self.POSITIVE_COMMENTS if is_positive else self.NEGATIVE_COMMENTS
        text = comment_pool[(feedback_idx + subject_idx) % len(comment_pool)]
        total_score = 64 + ((feedback_idx + subject_idx) % 12) if is_positive else 47 + ((feedback_idx + subject_idx) % 8)
        computed_rating = round((total_score / 75.0) * 100.0, 2)
        feedback = Feedback.objects.create(
            student=student,
            teacher=teacher,
            offering=offering,
            period=period,
            text=text,
            evaluator_role="student",
            total_questionnaire_score=total_score,
            computed_rating=computed_rating,
            predicted_label="pending" if leave_pending else ("positive" if is_positive else "negative"),
            confidence=0.0 if leave_pending else round(0.72 + ((feedback_idx % 6) * 0.04), 2),
        )
        feedback.created_at = timezone.make_aware(
            datetime(2026, 10, 3 + ((feedback_idx + subject_idx) % 24), 9 + (feedback_idx % 6), 10, 0)
        )
        feedback.save(update_fields=["created_at"])
