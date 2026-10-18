import secrets
import string

from django.conf import settings
from django.db import models
from django.utils import timezone


ROLE_NAME_CHOICES = (
    ("student", "Student"),
    ("teacher", "Instructor"),
    ("admin", "Secretary"),
    ("supervisor", "Supervisor"),
    ("superadmin", "Superadmin"),
)

SUPERVISOR_TYPE_CHOICES_VALUES = (
    ("chairperson", "Chairperson"),
    ("dean", "Dean"),
)

QUESTIONNAIRE_EVALUATOR_TYPE_CHOICES = (
    ("student", "Student (SET)"),
    ("supervisor", "Supervisor (SEF)"),
)

ROLE_PRIORITY = ("superadmin", "admin", "supervisor", "teacher", "student")
ROLE_NAME_VALUES = {value for value, _ in ROLE_NAME_CHOICES}


def make_code(length=6):
    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


class EvaluationPeriod(models.Model):
    SEMESTER_CHOICES = (
        ("1st", "1st Semester"),
        ("2nd", "2nd Semester"),
        ("summer", "Summer"),
    )

    name = models.CharField(max_length=100, default="Midterm Evaluation")
    semester_ref = models.ForeignKey(
        "Semester",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="evaluation_periods",
    )
    academic_year_ref = models.ForeignKey(
        "AcademicYear",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="evaluation_periods",
    )
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    is_open = models.BooleanField(default=False)
    description = models.TextField(blank=True, default="")

    @property
    def academic_year(self):
        if self.academic_year_ref_id and self.academic_year_ref:
            return (self.academic_year_ref.ay_name or "").strip()
        return ""

    @academic_year.setter
    def academic_year(self, value):
        normalized = (value or "").strip()
        if not normalized:
            self.academic_year_ref = None
            return
        self.academic_year_ref, _ = AcademicYear.objects.get_or_create(ay_name=normalized)

    @property
    def semester(self):
        if self.semester_ref_id and self.semester_ref:
            return (self.semester_ref.semester_name or "").strip()
        return ""

    @semester.setter
    def semester(self, value):
        normalized = (value or "").strip()
        if not normalized:
            self.semester_ref = None
            return
        semester_ref = (
            Semester.objects.filter(
                semester_name=normalized,
                academic_year=self.academic_year_ref,
            )
            .order_by("semester_id")
            .first()
        )
        if semester_ref is None:
            semester_ref = Semester.objects.create(
                semester_name=normalized,
                academic_year=self.academic_year_ref,
            )
        self.semester_ref = semester_ref

    def get_semester_display(self):
        semester_value = (self.semester or "").strip()
        return dict(self.SEMESTER_CHOICES).get(semester_value, semester_value)

    @property
    def display_label(self):
        parts = []
        semester_value = (self.semester or "").strip()
        if semester_value:
            semester_label = dict(self.SEMESTER_CHOICES).get(semester_value, semester_value)
            parts.append(semester_label)
        academic_year_value = (self.academic_year or "").strip()
        if academic_year_value:
            parts.append(f"AY {academic_year_value}")
        return " | ".join(parts) or "Evaluation Period"

    def save(self, *args, **kwargs):
        if self.semester_ref_id and not self.academic_year_ref_id and self.semester_ref.academic_year_id:
            self.academic_year_ref = self.semester_ref.academic_year

        if self.semester_ref_id and self.academic_year_ref_id:
            if self.semester_ref.academic_year_id != self.academic_year_ref_id:
                semester_name = (self.semester_ref.semester_name or "").strip()
                semester_ref = (
                    Semester.objects.filter(
                        semester_name=semester_name,
                        academic_year_id=self.academic_year_ref_id,
                    )
                    .order_by("semester_id")
                    .first()
                )
                if semester_ref is None:
                    semester_ref = Semester.objects.create(
                        semester_name=semester_name,
                        academic_year_id=self.academic_year_ref_id,
                    )
                self.semester_ref = semester_ref

        # Keep reference tables in sync with period-level schedule fields.
        if self.academic_year_ref_id:
            ay_updates = []
            if self.start_date and self.academic_year_ref.start_date != self.start_date:
                self.academic_year_ref.start_date = self.start_date
                ay_updates.append("start_date")
            if self.end_date and self.academic_year_ref.end_date != self.end_date:
                self.academic_year_ref.end_date = self.end_date
                ay_updates.append("end_date")
            if ay_updates:
                self.academic_year_ref.save(update_fields=ay_updates)

        if self.semester_ref_id:
            semester_updates = []
            if self.academic_year_ref_id and self.semester_ref.academic_year_id != self.academic_year_ref_id:
                self.semester_ref.academic_year_id = self.academic_year_ref_id
                semester_updates.append("academic_year")
            if self.start_date and self.semester_ref.start_date != self.start_date:
                self.semester_ref.start_date = self.start_date
                semester_updates.append("start_date")
            if self.end_date and self.semester_ref.end_date != self.end_date:
                self.semester_ref.end_date = self.end_date
                semester_updates.append("end_date")
            if self.semester_ref.is_active != self.is_open:
                self.semester_ref.is_active = self.is_open
                semester_updates.append("is_active")
            if semester_updates:
                self.semester_ref.save(update_fields=semester_updates)

        super().save(*args, **kwargs)

    def __str__(self):
        label = self.display_label or self.name
        return f"{label} ({'OPEN' if self.is_open else 'CLOSED'})"


class CourseOffering(models.Model):
    SEMESTER_CHOICES = (
        ("1st", "1st Semester"),
        ("2nd", "2nd Semester"),
    )

    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="offerings")
    course = models.ForeignKey(
        "AcademicCourse",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="offerings",
    )
    subject = models.ForeignKey(
        "AcademicSubject",
        on_delete=models.PROTECT,
        related_name="offerings",
    )
    year_level = models.CharField(max_length=30, blank=True, default="")
    section = models.CharField(max_length=50, blank=True, default="")
    academic_year_ref = models.ForeignKey(
        "AcademicYear",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="course_offerings",
    )
    semester_ref = models.ForeignKey(
        "Semester",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="course_offerings",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("subject", "course", "teacher", "year_level", "section", "academic_year_ref", "semester_ref"),
                name="unique_subject_course_teacher_year_section_per_term",
            )
        ]

    @property
    def academic_year(self):
        if self.academic_year_ref_id and self.academic_year_ref:
            return (self.academic_year_ref.ay_name or "").strip()
        return ""

    @academic_year.setter
    def academic_year(self, value):
        normalized = (value or "").strip()
        if not normalized:
            self.academic_year_ref = None
            return
        self.academic_year_ref, _ = AcademicYear.objects.get_or_create(ay_name=normalized)

    @property
    def semester(self):
        if self.semester_ref_id and self.semester_ref:
            return (self.semester_ref.semester_name or "").strip()
        return ""

    @semester.setter
    def semester(self, value):
        normalized = (value or "").strip()
        if not normalized:
            self.semester_ref = None
            return
        semester_ref = (
            Semester.objects.filter(
                semester_name=normalized,
                academic_year=self.academic_year_ref,
            )
            .order_by("semester_id")
            .first()
        )
        if semester_ref is None:
            semester_ref = Semester.objects.create(
                semester_name=normalized,
                academic_year=self.academic_year_ref,
            )
        self.semester_ref = semester_ref

    def get_semester_display(self):
        semester_value = (self.semester or "").strip()
        return dict(self.SEMESTER_CHOICES).get(semester_value, semester_value)

    @property
    def instructor(self):
        return self.teacher

    @instructor.setter
    def instructor(self, value):
        self.teacher = value

    @property
    def course_code(self):
        if self.subject_id:
            return (self.subject.subject_code or "").strip()
        return ""

    @property
    def course_name(self):
        if self.subject_id:
            return (self.subject.subject_title or "").strip()
        return ""

    def save(self, *args, **kwargs):
        if self.semester_ref_id and not self.academic_year_ref_id and self.semester_ref.academic_year_id:
            self.academic_year_ref = self.semester_ref.academic_year

        # Keep semester and academic year references aligned.
        if self.semester_ref_id and self.academic_year_ref_id:
            if self.semester_ref.academic_year_id != self.academic_year_ref_id:
                semester_name = (self.semester_ref.semester_name or "").strip()
                semester_ref = (
                    Semester.objects.filter(
                        semester_name=semester_name,
                        academic_year_id=self.academic_year_ref_id,
                    )
                    .order_by("semester_id")
                    .first()
                )
                if semester_ref is None:
                    semester_ref = Semester.objects.create(
                        semester_name=semester_name,
                        academic_year_id=self.academic_year_ref_id,
                    )
                self.semester_ref = semester_ref
        super().save(*args, **kwargs)

    def __str__(self):
        term_label = self.get_semester_display()
        if (self.academic_year or "").strip():
            term_label = f"{term_label} | AY {self.academic_year}"
        class_label = " ".join(part for part in [self.year_level, self.section] if part).strip()
        if class_label:
            return f"{self.course_code} - {self.course_name} [{class_label}] ({term_label})"
        return f"{self.course_code} - {self.course_name} ({term_label})"


class EvaluationCode(models.Model):
    offering = models.ForeignKey(CourseOffering, on_delete=models.CASCADE, related_name="codes")
    period = models.ForeignKey(EvaluationPeriod, on_delete=models.CASCADE, related_name="codes")
    code_value = models.CharField(max_length=20, unique=True, db_index=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="codes_created")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["offering", "period"],
                name="unique_evaluation_code_per_offering_period",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.code_value:
            self.code_value = f"BISU-{make_code()}"
        super().save(*args, **kwargs)

    def __str__(self):
        return self.code_value


class Feedback(models.Model):
    EVALUATOR_ROLE_CHOICES = (
        ("student", "Student"),
        ("supervisor", "Supervisor"),
    )

    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="feedbacks_given")
    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="feedbacks_received")
    offering = models.ForeignKey(
        "CourseOffering",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="feedback_entries",
    )
    period = models.ForeignKey(
        "EvaluationPeriod",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="feedback_entries",
    )
    evaluation_course = models.ForeignKey(
        "AcademicCourse",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="feedback_entries",
    )
    text = models.TextField()
    evaluator_role = models.CharField(max_length=20, choices=EVALUATOR_ROLE_CHOICES, default="student")
    total_questionnaire_score = models.PositiveIntegerField(default=0)
    computed_rating = models.FloatField(default=0.0)

    predicted_label = models.CharField(max_length=10)  # positive/negative
    confidence = models.FloatField()

    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def instructor(self):
        return self.teacher

    @instructor.setter
    def instructor(self, value):
        self.teacher = value

    def __str__(self):
        return f"{self.student.username} -> {self.teacher.username} ({self.evaluator_role})"


class EvaluationReportRelease(models.Model):
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="evaluation_report_releases",
    )
    period = models.ForeignKey(
        "EvaluationPeriod",
        on_delete=models.CASCADE,
        related_name="evaluation_report_releases",
    )
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="evaluation_reports_sent",
    )
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = ("teacher", "period")
        ordering = ("-sent_at", "-id")

    def __str__(self):
        teacher_name = getattr(self.teacher, "username", "teacher")
        period_name = getattr(self.period, "display_label", None) or getattr(self.period, "name", "period")
        return f"{teacher_name} | {period_name}"


class CommentSummary(models.Model):
    comment_summary_id = models.AutoField(primary_key=True)
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comment_summaries",
    )
    period = models.ForeignKey(
        "EvaluationPeriod",
        on_delete=models.CASCADE,
        related_name="comment_summaries",
    )
    summaries = models.JSONField(default=list, blank=True)

    class Meta:
        unique_together = ("teacher", "period")
        ordering = ("teacher_id", "period_id")

    def __str__(self):
        teacher_name = getattr(self.teacher, "username", "teacher")
        period_name = getattr(self.period, "display_label", None) or getattr(self.period, "name", "period")
        return f"{teacher_name} | {period_name} comment summary"


class AcademicYear(models.Model):
    ay_id = models.AutoField(primary_key=True)
    ay_name = models.CharField(max_length=9, unique=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ("ay_name",)

    def __str__(self):
        return self.ay_name


class Semester(models.Model):
    semester_id = models.AutoField(primary_key=True)
    academic_year = models.ForeignKey(
        "AcademicYear",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="semesters",
    )
    semester_name = models.CharField(max_length=20)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=False)

    class Meta:
        ordering = ("academic_year__ay_name", "semester_name")
        unique_together = ("academic_year", "semester_name")

    def __str__(self):
        if self.academic_year_id:
            return f"{self.semester_name} (AY {self.academic_year.ay_name})"
        return self.semester_name


class EvaluationReportApproval(models.Model):
    STATUS_CHOICES = (
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
    )

    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="evaluation_report_approvals",
    )
    period = models.ForeignKey(
        "EvaluationPeriod",
        on_delete=models.CASCADE,
        related_name="evaluation_report_approvals",
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="evaluation_report_approvals_given",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    remarks = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("teacher", "period")
        ordering = ("-updated_at", "-id")

    def __str__(self):
        teacher_name = getattr(self.teacher, "username", "teacher")
        period_name = getattr(self.period, "display_label", None) or getattr(self.period, "name", "period")
        return f"{teacher_name} | {period_name} | {self.status}"


class FacultyDevelopmentPlan(models.Model):
    STATUS_CHOICES = (
        ("draft", "Draft"),
        ("submitted", "Submitted"),
    )

    plan_id = models.AutoField(primary_key=True)
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="development_plans_received",
    )
    period = models.ForeignKey(
        "EvaluationPeriod",
        on_delete=models.CASCADE,
        related_name="faculty_development_plans",
    )
    chairperson = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="development_plans_created",
    )
    areas_for_improvement = models.TextField(blank=True, default="")
    development_activities = models.TextField(blank=True, default="")
    action_plan = models.TextField(blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="draft")
    submitted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["teacher", "period"],
                name="unique_development_plan_per_teacher_period",
            ),
        ]
        ordering = ("-updated_at", "-plan_id")

    def __str__(self):
        teacher_name = getattr(self.teacher, "username", "teacher")
        period_name = getattr(self.period, "display_label", None) or getattr(self.period, "name", "period")
        return f"{teacher_name} | {period_name} | {self.status}"


class AcademicCollege(models.Model):
    name = models.CharField(max_length=150, unique=True)
    code = models.CharField(max_length=30, blank=True, default="")

    class Meta:
        ordering = ("name",)

    def __str__(self):
        if self.code:
            return f"{self.code} - {self.name}"
        return self.name


class AcademicDepartment(models.Model):
    college = models.ForeignKey(
        "AcademicCollege",
        on_delete=models.CASCADE,
        related_name="departments",
    )
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=30, blank=True, default="")

    class Meta:
        ordering = ("name",)
        unique_together = ("college", "name")

    def __str__(self):
        if self.code:
            return f"{self.code} - {self.name}"
        return self.name


class AcademicCourse(models.Model):
    department = models.ForeignKey(
        "AcademicDepartment",
        on_delete=models.CASCADE,
        related_name="courses",
    )
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=30, blank=True, default="")

    class Meta:
        ordering = ("name",)
        unique_together = ("department", "name")

    def __str__(self):
        if self.code:
            return f"{self.code} - {self.name}"
        return self.name


class AcademicCurriculum(models.Model):
    course = models.ForeignKey(
        "AcademicCourse",
        on_delete=models.CASCADE,
        related_name="curricula",
    )
    curriculum_name = models.CharField(max_length=200)

    class Meta:
        ordering = (
            "course__department__college__name",
            "course__department__name",
            "course__name",
            "curriculum_name",
        )
        unique_together = ("course", "curriculum_name")

    def save(self, *args, **kwargs):
        self.curriculum_name = (self.curriculum_name or "").strip()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.curriculum_name or f"{self.course} Curriculum"


class AcademicSubject(models.Model):
    curriculum = models.ForeignKey(
        "AcademicCurriculum",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="subjects",
    )
    course = models.ForeignKey(
        "AcademicCourse",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="subjects",
    )
    year_level = models.CharField(max_length=30, blank=True, default="")
    semester = models.CharField(max_length=20, blank=True, default="")
    subject_code = models.CharField(max_length=30)
    subject_title = models.CharField(max_length=200)

    class Meta:
        ordering = (
            "curriculum__curriculum_name",
            "year_level",
            "semester",
            "course__department__college__name",
            "course__department__name",
            "course__name",
            "subject_code",
            "subject_title",
        )
        constraints = [
            models.UniqueConstraint(
                fields=("curriculum", "subject_code"),
                name="unique_subject_code_per_curriculum",
            )
        ]

    def save(self, *args, **kwargs):
        self.subject_code = (self.subject_code or "").strip().upper()
        self.year_level = (self.year_level or "").strip()
        self.semester = (self.semester or "").strip()
        self.subject_title = (self.subject_title or "").strip()
        update_fields = kwargs.get("update_fields")
        update_fields_set = set(update_fields) if update_fields is not None else None

        if self.curriculum_id and self.curriculum:
            if self.course_id != self.curriculum.course_id:
                self.course_id = self.curriculum.course_id
                if update_fields_set is not None:
                    update_fields_set.add("course")
        if update_fields_set is not None:
            kwargs["update_fields"] = list(update_fields_set)
        super().save(*args, **kwargs)

    def __str__(self):
        base_label = f"{self.subject_code} - {self.subject_title}".strip(" -")
        if self.curriculum_id and self.curriculum:
            return f"{base_label} ({self.curriculum})"
        if self.course_id and self.course:
            return f"{base_label} ({self.course.name})"
        return base_label


class EvaluationPeriodCurriculum(models.Model):
    YEAR_LEVEL_CHOICES = (
        ("1", "Year 1"),
        ("2", "Year 2"),
        ("3", "Year 3"),
        ("4", "Year 4"),
    )

    period = models.ForeignKey(
        "EvaluationPeriod",
        on_delete=models.CASCADE,
        related_name="curriculum_mappings",
    )
    course = models.ForeignKey(
        "AcademicCourse",
        on_delete=models.CASCADE,
        related_name="period_curriculum_mappings",
    )
    year_level = models.CharField(max_length=30, choices=YEAR_LEVEL_CHOICES)
    curriculum = models.ForeignKey(
        "AcademicCurriculum",
        on_delete=models.CASCADE,
        related_name="period_mappings",
    )
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = (
            "period__academic_year_ref__ay_name",
            "period__semester_ref__semester_name",
            "course__name",
            "year_level",
        )
        constraints = [
            models.UniqueConstraint(
                fields=("period", "course", "year_level"),
                name="unique_curriculum_mapping_per_period_course_year",
            )
        ]

    def clean(self):
        super().clean()
        if self.curriculum_id and self.course_id and self.curriculum.course_id != self.course_id:
            from django.core.exceptions import ValidationError

            raise ValidationError({"curriculum": "Selected curriculum must belong to the selected course."})

    def save(self, *args, **kwargs):
        if self.curriculum_id and not self.course_id:
            self.course_id = self.curriculum.course_id
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.period.display_label} | {self.course} | Year {self.year_level}: {self.curriculum}"


class Role(models.Model):
    role_id = models.AutoField(primary_key=True)
    role_name = models.CharField(max_length=30, choices=ROLE_NAME_CHOICES, unique=True)

    class Meta:
        ordering = ("role_name",)

    def __str__(self):
        return self.get_role_name_display()


class UserRole(models.Model):
    user_role_id = models.AutoField(primary_key=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="role_assignments",
    )
    role = models.ForeignKey(
        "Role",
        on_delete=models.PROTECT,
        related_name="user_assignments",
    )
    supervisor_type = models.CharField(
        max_length=20,
        choices=SUPERVISOR_TYPE_CHOICES_VALUES,
        blank=True,
        default="",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "role"),
                name="unique_user_role_assignment",
            )
        ]
        ordering = ("user_id", "role__role_name")

    def __str__(self):
        role_name = getattr(self.role, "role_name", "")
        if role_name == "supervisor" and self.supervisor_type:
            return f"{self.user.username} - {self.role.get_role_name_display()} ({self.get_supervisor_type_display()})"
        return f"{self.user.username} - {self.role.get_role_name_display()}"



class UserProfile(models.Model):
    SUPERVISOR_TYPE_CHOICES = SUPERVISOR_TYPE_CHOICES_VALUES
    FACULTY_RANK_CHOICES = (
        ("instructor_i", "Instructor I"),
        ("instructor_ii", "Instructor II"),
        ("instructor_iii", "Instructor III"),
        ("assistant_professor_i", "Assistant Professor I"),
        ("assistant_professor_ii", "Assistant Professor II"),
        ("assistant_professor_iii", "Assistant Professor III"),
        ("assistant_professor_iv", "Assistant Professor IV"),
        ("associate_professor_i", "Associate Professor I"),
        ("associate_professor_ii", "Associate Professor II"),
        ("associate_professor_iii", "Associate Professor III"),
        ("associate_professor_iv", "Associate Professor IV"),
        ("associate_professor_v", "Associate Professor V"),
        ("professor_i", "Professor I"),
        ("professor_ii", "Professor II"),
        ("professor_iii", "Professor III"),
        ("professor_iv", "Professor IV"),
        ("professor_v", "Professor V"),
        ("professor_vi", "Professor VI"),
        ("college_university_professor", "College/University Professor"),
    )
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    middle_name = models.CharField(max_length=150, blank=True, default="")
    profile_photo = models.ImageField(upload_to="profile_photos/", null=True, blank=True)
    student_id = models.CharField(max_length=50, unique=True, null=True, blank=True)
    faculty_id = models.CharField(max_length=50, unique=True, null=True, blank=True)
    supervisor_type = models.CharField(
        max_length=20,
        choices=SUPERVISOR_TYPE_CHOICES,
        blank=True,
        default="",
    )
    college = models.ForeignKey(
        "AcademicCollege",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="user_profiles",
    )
    department = models.ForeignKey(
        "AcademicDepartment",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="user_profiles",
    )
    course = models.ForeignKey(
        "AcademicCourse",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="user_profiles",
    )
    faculty_rank = models.CharField(
        max_length=80,
        choices=FACULTY_RANK_CHOICES,
        blank=True,
        default="",
    )

    def __str__(self):
        return self.user.username

    @property
    def has_supervisor_role(self):
        return self.user.role_assignments.filter(role__role_name="supervisor").exists()


def normalize_role_name(role_name):
    return (role_name or "").strip().lower()


def get_or_create_role(role_name):
    normalized = normalize_role_name(role_name)
    if normalized not in ROLE_NAME_VALUES:
        raise ValueError(f"Unsupported role: {role_name}")
    role, _ = Role.objects.get_or_create(role_name=normalized)
    return role


def assign_user_role(user, role_name, supervisor_type="", role=None):
    normalized = normalize_role_name(role_name)
    if role is None:
        role = get_or_create_role(normalized)
    elif role.role_name != normalized:
        raise ValueError("Provided role does not match the requested role.")
    is_supervisor = normalized == "supervisor"
    desired_supervisor_type = (supervisor_type or "").strip().lower() if is_supervisor else ""
    if is_supervisor and desired_supervisor_type not in {"chairperson", "dean"}:
        desired_supervisor_type = "chairperson"

    assignment, _ = UserRole.objects.get_or_create(
        user=user,
        role=role,
        defaults={"supervisor_type": desired_supervisor_type},
    )
    if assignment.supervisor_type != desired_supervisor_type:
        assignment.supervisor_type = desired_supervisor_type
        assignment.save(update_fields=["supervisor_type"])
    return assignment


def set_user_roles(user, role_names, supervisor_type=""):
    normalized_roles = []
    seen = set()
    for role_name in role_names:
        normalized = normalize_role_name(role_name)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        normalized_roles.append(normalized)

    if "supervisor" in normalized_roles and "teacher" not in normalized_roles:
        normalized_roles.append("teacher")

    existing_assignments = list(UserRole.objects.filter(user=user).select_related("role"))
    keep_names = set(normalized_roles)

    for role_name in keep_names:
        assign_user_role(user, role_name, supervisor_type=supervisor_type if role_name == "supervisor" else "")

    removable_ids = [
        assignment.user_role_id
        for assignment in existing_assignments
        if assignment.role.role_name not in keep_names
    ]
    if removable_ids:
        UserRole.objects.filter(user_role_id__in=removable_ids).delete()


def role_names_for_user(user):
    if not getattr(user, "pk", None):
        return set()
    return set(
        UserRole.objects.filter(user=user).values_list("role__role_name", flat=True)
    )


def primary_role_for_user(user):
    roles = role_names_for_user(user)
    if not roles:
        if getattr(user, "is_superuser", False):
            return "superadmin"
        if getattr(user, "is_staff", False):
            return "admin"
        return "student"
    for role_name in ROLE_PRIORITY:
        if role_name in roles:
            return role_name
    return "student"


def user_has_role(user, role_name):
    normalized = normalize_role_name(role_name)
    return normalized in role_names_for_user(user)


def role_label(role_name):
    normalized = normalize_role_name(role_name)
    labels = dict(ROLE_NAME_CHOICES)
    return labels.get(normalized, normalized.title())


class AllowedEmail(models.Model):
    ROLE_CHOICES = (
        ("student", "Student"),
        ("teacher", "Instructor"),
        ("admin", "Secretary"),
        ("supervisor", "Supervisor/Dean/Chair"),
        ("superadmin", "Superadmin"),
    )

    email = models.EmailField(unique=True)
    allowed_type = models.CharField(max_length=20, choices=ROLE_CHOICES)
    is_registered = models.BooleanField(default=False)

    imported_at = models.DateTimeField(auto_now_add=True)
    imported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name="allowed_emails_imported"
    )

    def __str__(self):
        return f"{self.email} ({self.allowed_type})"

class StudentEnrollment(models.Model):
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    offering = models.ForeignKey("CourseOffering", on_delete=models.CASCADE)
    period = models.ForeignKey("EvaluationPeriod", on_delete=models.CASCADE)
    is_submitted = models.BooleanField(default=False)
    enrolled_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("student", "offering", "period")

    def __str__(self):
        return f"{self.student.username} - {self.offering.course_code}"


class QuestionnaireVersion(models.Model):
    STATUS_CHOICES = (
        ("draft", "Draft"),
        ("published", "Published"),
        ("archived", "Archived"),
    )

    questionnaire_version_id = models.AutoField(primary_key=True)
    evaluator_type = models.CharField(max_length=20, choices=QUESTIONNAIRE_EVALUATOR_TYPE_CHOICES, default="student")
    version_number = models.PositiveIntegerField(default=1)
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="draft")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="questionnaire_versions_created",
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="questionnaire_versions_published",
    )
    published_at = models.DateTimeField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("evaluator_type", "version_number")
        ordering = ("evaluator_type", "-version_number", "-questionnaire_version_id")

    @property
    def is_published(self):
        return self.status == "published"

    def __str__(self):
        return f"{self.title} ({self.get_status_display()})"


class QuestionnaireQuestion(models.Model):
    EVALUATOR_TYPE_CHOICES = QUESTIONNAIRE_EVALUATOR_TYPE_CHOICES

    evaluator_type = models.CharField(max_length=20, choices=EVALUATOR_TYPE_CHOICES, default="student")
    questionnaire_version = models.ForeignKey(
        "QuestionnaireVersion",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="questions",
    )
    section = models.CharField(max_length=120, blank=True, default="")
    section_description = models.TextField(blank=True, default="")
    text = models.CharField(max_length=500)
    verification_guide = models.TextField(blank=True, default="")
    order = models.PositiveIntegerField(default=1, db_index=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="questionnaire_questions_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("evaluator_type", "questionnaire_version", "order", "id")

    def __str__(self):
        return f"{self.evaluator_type.upper()} Q{self.order}: {self.text[:60]}"


class EvaluationPeriodQuestionnaire(models.Model):
    evaluation_period_questionnaire_id = models.AutoField(primary_key=True)
    evaluation_period = models.ForeignKey(
        "EvaluationPeriod",
        on_delete=models.CASCADE,
        related_name="questionnaire_assignments",
    )
    evaluator_type = models.CharField(max_length=20, choices=QuestionnaireQuestion.EVALUATOR_TYPE_CHOICES, default="student")
    questionnaire_version = models.ForeignKey(
        "QuestionnaireVersion",
        on_delete=models.PROTECT,
        related_name="period_assignments",
    )
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="questionnaire_assignments_made",
    )
    assigned_at = models.DateTimeField(auto_now_add=True)
    is_locked = models.BooleanField(default=False)
    locked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ("evaluation_period", "evaluator_type")
        ordering = ("evaluation_period_id", "evaluator_type")

    def __str__(self):
        return f"{self.evaluation_period} - {self.evaluator_type}: {self.questionnaire_version}"


class QuestionnaireResponse(models.Model):
    RATING_CHOICES = (
        (1, "1 - Strongly Disagree"),
        (2, "2 - Disagree"),
        (3, "3 - Neutral"),
        (4, "4 - Agree"),
        (5, "5 - Strongly Agree"),
    )

    feedback = models.ForeignKey(
        "Feedback",
        on_delete=models.CASCADE,
        related_name="questionnaire_responses",
    )
    question = models.ForeignKey(
        "QuestionnaireQuestion",
        on_delete=models.PROTECT,
        related_name="responses",
    )
    rating = models.PositiveSmallIntegerField(choices=RATING_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("feedback", "question")

    def __str__(self):
        return f"{self.feedback_id} - {self.question_id}: {self.rating}"
