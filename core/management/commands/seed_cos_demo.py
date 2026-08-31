from datetime import datetime

from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.models import (
    AcademicCollege,
    AcademicCourse,
    AcademicCurriculum,
    AcademicSubject,
    CourseOffering,
    EvaluationCode,
    EvaluationPeriod,
    EvaluationReportApproval,
    EvaluationReportRelease,
    Feedback,
    QuestionnaireQuestion,
    QuestionnaireResponse,
    Semester,
    StudentEnrollment,
    UserProfile,
    set_user_roles,
)


class Command(BaseCommand):
    help = "Seeds realistic College of Sciences demo feedback into an existing evaluation period."

    DEMO_PASSWORD = "DemoPass123!"
    STUDENT_PREFIX = "cosdemo_student_"
    SUBJECT_PREFIX = "COSD-"
    TEACHER_USERNAMES = ("natan", "Jean", "Alma", "Sky", "Rodelou", "Ninyoh")
    REALISTIC_STUDENTS = (
        ("Aira", "Cabatingan"),
        ("Bianca", "Salcedo"),
        ("Carla", "Meneses"),
        ("Denise", "Toring"),
        ("Elaine", "Bautista"),
        ("Francis", "Dela Cruz"),
        ("Gian", "Labrador"),
        ("Hannah", "Montes"),
        ("Ivy", "Abellar"),
        ("Janine", "Ramos"),
        ("Kyle", "Villanueva"),
        ("Lara", "Sarmiento"),
        ("Mika", "Cabrera"),
        ("Nico", "Fernandez"),
        ("Olivia", "Reyes"),
        ("Paolo", "Cantos"),
        ("Queenie", "Lacson"),
        ("Rafael", "Soriano"),
        ("Sofia", "Navarro"),
        ("Trisha", "Gonzales"),
        ("Uriel", "Santos"),
        ("Vince", "Mendoza"),
        ("Wendy", "Alvarez"),
        ("Xandra", "Castillo"),
        ("Yanna", "Cruz"),
        ("Zion", "Flores"),
        ("Andrea", "Mercado"),
        ("Bryan", "Aquino"),
        ("Clarisse", "Padilla"),
        ("Daryl", "Pineda"),
        ("Erika", "Lim"),
        ("Felix", "Domingo"),
        ("Grace", "Torres"),
        ("Harold", "Villareal"),
        ("Isabel", "Romero"),
        ("Jerome", "Sanchez"),
        ("Katrina", "Diaz"),
        ("Leon", "Marquez"),
        ("Maureen", "Velasco"),
        ("Nathaniel", "Rios"),
        ("Patricia", "Ocampo"),
        ("Rica", "Lorenzo"),
        ("Samuel", "Garcia"),
        ("Thea", "Valdez"),
        ("Uno", "Del Rosario"),
        ("Vanessa", "Robles"),
        ("Wilbert", "Aguilar"),
        ("Yvette", "Bernal"),
        ("Zachary", "Morales"),
        ("Angel", "Ferrer"),
    )
    SUBJECTS = (
        ("CS 211", "Data Structures and Algorithms", "2", "A"),
        ("CS 314", "Methods of Research", "3", "A"),
        ("CS 212", "Discrete Structures", "2", "B"),
        ("CS 412", "Thesis Writing 2", "4", "A"),
        ("CS 113", "Computer Architecture", "1", "A"),
        ("CS 413", "Operating Systems", "4", "B"),
        ("ES 211", "Environmental Chemistry", "2", "A"),
        ("ES 314", "Ecology and Biodiversity", "3", "A"),
        ("CS ELEC 5", "Parallel and Distributed Computing", "4", "A"),
        ("GE RIZAL", "The Life and Works of Rizal", "1", "C"),
        ("CS 311", "Software Engineering", "3", "B"),
        ("CS 421", "Information Assurance and Security", "4", "C"),
    )
    COMMENTS = (
        "The instructor explains the lesson clearly and connects the topic to real examples.",
        "Class discussions are organized and the learning activities help us understand the concepts.",
        "The teacher gives useful examples, especially when the topic becomes difficult.",
        "The class is engaging and students are encouraged to participate.",
        "Assessment instructions are generally clear and the grading system is explained well.",
        "The instructor is approachable and responds to questions respectfully.",
        "Lessons are well prepared and the pacing is manageable for most topics.",
        "Some complex topics would be easier if more sample problems were given.",
        "The teacher provides helpful feedback that guides students in improving their work.",
        "Reminders about deadlines are helpful, but they could be announced earlier sometimes.",
        "The instructor uses relevant materials and examples that support the course outcomes.",
        "Students are treated fairly and the classroom environment feels respectful.",
    )
    SEF_COMMENTS = (
        "Classroom observation shows organized lesson delivery, clear assessment expectations, and respectful student engagement.",
        "The faculty member demonstrates strong content knowledge and provides learning activities aligned with course outcomes.",
        "Instructional materials are prepared and the teacher gives constructive feedback for student improvement.",
        "The class is managed professionally, with transparent criteria and appropriate support for learners.",
        "The faculty member maintains a positive learning environment and relates course topics to practical applications.",
        "There is consistent evidence of preparation, fair assessment practices, and student-centered instruction.",
    )

    def add_arguments(self, parser):
        parser.add_argument("--period-id", type=int, default=None)
        parser.add_argument("--feedbacks-per-subject", type=int, default=25)
        parser.add_argument("--reset", action="store_true")

    def handle(self, *args, **options):
        feedbacks_per_subject = max(1, int(options["feedbacks_per_subject"]))
        period = self._select_period(options.get("period_id"))
        college = AcademicCollege.objects.filter(name__iexact="College of Sciences").first()
        if not college:
            raise CommandError("College of Sciences was not found.")

        teachers = list(
            User.objects.filter(username__in=self.TEACHER_USERNAMES)
            .select_related("userprofile", "userprofile__course", "userprofile__department")
            .order_by("last_name", "first_name", "username")
        )
        if len(teachers) < 3:
            raise CommandError("Not enough COS teachers found for the demo seed.")

        cosadmin = User.objects.filter(username="cosadmin").first()
        if not cosadmin:
            raise CommandError("COS admin account 'cosadmin' was not found.")

        with transaction.atomic():
            if options["reset"]:
                self._clear_previous_seed(period)

            password_hash = make_password(self.DEMO_PASSWORD)
            students = self._upsert_students(feedbacks_per_subject * len(self.SUBJECTS), college, password_hash)
            offerings = []
            feedback_count = 0
            student_cursor = 0
            for idx, subject_def in enumerate(self.SUBJECTS, start=1):
                teacher = teachers[(idx - 1) % len(teachers)]
                subject = self._upsert_subject(subject_def, teacher, idx)
                offering = self._upsert_offering(subject_def, teacher, subject, period)
                offerings.append(offering)
                EvaluationCode.objects.get_or_create(
                    offering=offering,
                    period=period,
                    defaults={"created_by": cosadmin, "is_active": False},
                )
                for comment_idx in range(feedbacks_per_subject):
                    student = students[student_cursor]
                    student_cursor += 1
                    StudentEnrollment.objects.get_or_create(
                        student=student,
                        offering=offering,
                        period=period,
                        defaults={"is_submitted": True},
                    )
                    self._create_pending_feedback(student, teacher, offering, period, idx, comment_idx)
                    feedback_count += 1
            sef_count = self._seed_pending_sef_feedback(teachers, period)

            # New demo feedback changes teacher-period report totals, so old approvals/releases are stale.
            EvaluationReportRelease.objects.filter(period=period, teacher__in=teachers).delete()
            EvaluationReportApproval.objects.filter(period=period, teacher__in=teachers).delete()

        self.stdout.write(self.style.SUCCESS("COS demo feedback seeded successfully."))
        self.stdout.write(f"  Period: {period.display_label} (id={period.id}, open={period.is_open})")
        self.stdout.write(f"  College: {college.name}")
        self.stdout.write(f"  Teachers used: {', '.join(t.get_full_name() or t.username for t in teachers)}")
        self.stdout.write(f"  Subjects: {len(offerings)}")
        self.stdout.write(f"  Pending student feedbacks: {feedback_count}")
        self.stdout.write(f"  Pending SEF feedbacks: {sef_count}")
        self.stdout.write(f"  Feedback per subject: {feedbacks_per_subject}")
        self.stdout.write(f"  Demo student password: {self.DEMO_PASSWORD}")

    def _select_period(self, period_id):
        if period_id:
            period = EvaluationPeriod.objects.filter(id=period_id).first()
            if not period:
                raise CommandError(f"Evaluation period id={period_id} was not found.")
            return period
        period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
        if not period:
            raise CommandError("No open evaluation period found. Pass --period-id to use a closed period.")
        return period

    def _clear_previous_seed(self, period):
        Feedback.objects.filter(period=period).filter(
            Q(student__username__startswith=self.STUDENT_PREFIX)
            | Q(offering__subject__subject_code__startswith=self.SUBJECT_PREFIX)
            | Q(student__username="cosSupervisor", teacher__username__in=self.TEACHER_USERNAMES, evaluator_role="supervisor")
        ).delete()
        StudentEnrollment.objects.filter(period=period).filter(
            Q(student__username__startswith=self.STUDENT_PREFIX)
            | Q(offering__subject__subject_code__startswith=self.SUBJECT_PREFIX)
        ).delete()
        demo_offerings = CourseOffering.objects.filter(
            subject__subject_code__startswith=self.SUBJECT_PREFIX,
            academic_year_ref=period.academic_year_ref,
            semester_ref=period.semester_ref,
        )
        EvaluationCode.objects.filter(period=period, offering__in=demo_offerings).delete()
        demo_teachers = User.objects.filter(offerings__in=demo_offerings).distinct()
        EvaluationReportRelease.objects.filter(period=period, teacher__in=demo_teachers).delete()
        EvaluationReportApproval.objects.filter(period=period, teacher__in=demo_teachers).delete()
        demo_offerings.delete()
        AcademicSubject.objects.filter(subject_code__startswith=self.SUBJECT_PREFIX).delete()

    def _upsert_students(self, needed_count, college, password_hash):
        department = college.departments.order_by("id").first()
        course = AcademicCourse.objects.filter(department__college=college, code__iexact="BSCS").first()
        if not course:
            course = AcademicCourse.objects.filter(department__college=college).order_by("id").first()
        students = []
        for idx in range(1, needed_count + 1):
            first, last = self.REALISTIC_STUDENTS[(idx - 1) % len(self.REALISTIC_STUDENTS)]
            cycle = ((idx - 1) // len(self.REALISTIC_STUDENTS)) + 1
            username = f"{self.STUDENT_PREFIX}{idx:03d}"
            user, _ = User.objects.get_or_create(username=username)
            user.first_name = first
            user.last_name = f"{last}" if cycle == 1 else f"{last} {cycle}"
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

    def _upsert_subject(self, subject_def, teacher, idx):
        code, title, year_level, _section = subject_def
        course = getattr(getattr(teacher, "userprofile", None), "course", None)
        if not course:
            course = AcademicCourse.objects.filter(department__college__name__iexact="College of Sciences").order_by("id").first()
        curriculum, _ = AcademicCurriculum.objects.get_or_create(
            course=course,
            curriculum_name=f"{course.name} COS Demo Curriculum",
        )
        subject, _ = AcademicSubject.objects.get_or_create(
            curriculum=curriculum,
            subject_code=f"{self.SUBJECT_PREFIX}{idx:03d}",
            defaults={
                "course": course,
                "year_level": year_level,
                "semester": "1",
                "subject_title": f"{code} - {title}",
            },
        )
        subject.course = course
        subject.year_level = year_level
        subject.semester = "1"
        subject.subject_title = f"{code} - {title}"
        subject.save(update_fields=["course", "year_level", "semester", "subject_title"])
        return subject

    def _upsert_offering(self, subject_def, teacher, subject, period):
        _code, _title, year_level, section = subject_def
        semester = period.semester_ref
        if semester is None:
            semester, _ = Semester.objects.get_or_create(
                academic_year=period.academic_year_ref,
                semester_name=period.semester,
            )
        offering, _ = CourseOffering.objects.get_or_create(
            teacher=teacher,
            subject=subject,
            academic_year_ref=period.academic_year_ref,
            semester_ref=semester,
            year_level=year_level,
            section=section,
            defaults={"course": subject.course},
        )
        offering.course = subject.course
        offering.save(update_fields=["course"])
        return offering

    def _create_pending_feedback(self, student, teacher, offering, period, subject_idx, comment_idx):
        comment = self.COMMENTS[(subject_idx + comment_idx) % len(self.COMMENTS)]
        total_score = 61 + ((subject_idx + comment_idx) % 13)
        computed_rating = round((total_score / 75.0) * 100.0, 2)
        feedback = Feedback.objects.create(
            student=student,
            teacher=teacher,
            offering=offering,
            period=period,
            text=comment,
            evaluator_role="student",
            total_questionnaire_score=total_score,
            computed_rating=computed_rating,
            predicted_label="pending",
            confidence=0.0,
        )
        feedback.created_at = timezone.make_aware(
            datetime(2026, 10, 2 + ((subject_idx + comment_idx) % 24), 8 + (comment_idx % 7), 20, 0)
        )
        feedback.save(update_fields=["created_at"])

    def _seed_pending_sef_feedback(self, teachers, period):
        chairperson = User.objects.filter(username="cosSupervisor").first()
        if not chairperson:
            raise CommandError("COS chairperson account 'cosSupervisor' was not found.")

        questions = list(
            QuestionnaireQuestion.objects.filter(
                evaluator_type="supervisor",
                is_active=True,
            ).order_by("order", "id")
        )
        seeded = 0
        for idx, teacher in enumerate(teachers):
            total_score = 0
            if questions:
                ratings = [5 if (q_idx + idx) % 5 else 4 for q_idx, _question in enumerate(questions, start=1)]
                total_score = sum(ratings)
                computed_rating = round((total_score / (len(questions) * 5.0)) * 100.0, 2)
            else:
                ratings = []
                total_score = 68 + (idx % 5)
                computed_rating = round((total_score / 75.0) * 100.0, 2)

            feedback = Feedback.objects.create(
                student=chairperson,
                teacher=teacher,
                offering=None,
                period=period,
                text=self.SEF_COMMENTS[idx % len(self.SEF_COMMENTS)],
                evaluator_role="supervisor",
                total_questionnaire_score=total_score,
                computed_rating=computed_rating,
                predicted_label="pending",
                confidence=0.0,
            )
            feedback.created_at = timezone.make_aware(datetime(2026, 10, 28, 14, 10 + idx, 0))
            feedback.save(update_fields=["created_at"])
            if questions:
                QuestionnaireResponse.objects.bulk_create(
                    [
                        QuestionnaireResponse(
                            feedback=feedback,
                            question=question,
                            rating=rating,
                        )
                        for question, rating in zip(questions, ratings)
                    ]
                )
            seeded += 1
        return seeded
