import re

from django import forms
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import (
    AcademicCurriculum,
    AcademicCollege,
    AcademicCourse,
    AcademicDepartment,
    AcademicSubject,
    EvaluationPeriod,
    FacultyDevelopmentPlan,
    Feedback,
    AllowedEmail,
    CourseOffering,
    UserProfile,
    QuestionnaireQuestion,
    QuestionnaireVersion,
    EvaluationPeriodQuestionnaire,
    primary_role_for_user,
    role_label,
    set_user_roles,
)
from .student_accounts import make_temporary_password


MAX_CSV_UPLOAD_SIZE = 2 * 1024 * 1024
MAX_PROFILE_PHOTO_SIZE = 2 * 1024 * 1024
ALLOWED_PROFILE_PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp"}


def validate_csv_upload(file_obj):
    if file_obj and file_obj.size > MAX_CSV_UPLOAD_SIZE:
        raise ValidationError("CSV file must be 2 MB or smaller.")
    if file_obj and not file_obj.name.lower().endswith(".csv"):
        raise ValidationError("Please upload a CSV file.")
    return file_obj


def validate_profile_photo_upload(photo):
    if not photo:
        return photo
    if photo.size > MAX_PROFILE_PHOTO_SIZE:
        raise ValidationError("Profile photo must be 2 MB or smaller.")
    content_type = (getattr(photo, "content_type", "") or "").lower()
    if content_type not in ALLOWED_PROFILE_PHOTO_TYPES:
        raise ValidationError("Profile photo must be a JPG, PNG, or WEBP image.")
    return photo


class AllowedEmailForm(forms.ModelForm):
    def __init__(self, *args, allowed_type_choices=None, **kwargs):
        super().__init__(*args, **kwargs)
        if allowed_type_choices is not None:
            self.fields["allowed_type"].choices = list(allowed_type_choices)

    class Meta:
        model = AllowedEmail
        fields = ("email", "allowed_type")
        widgets = {
            "email": forms.EmailInput(attrs={"placeholder": "e.g. student1@bisu.edu.ph"}),
        }


class AllowedEmailAdminEditForm(forms.Form):
    PROVISIONABLE_ROLES = {"teacher", "admin", "supervisor", "superadmin"}
    ACADEMIC_ASSIGNABLE_ROLES = {"student", "teacher", "admin", "supervisor"}
    SUPERVISOR_TYPE_CHOICES = [("", "Select Supervisor Type")] + list(UserProfile.SUPERVISOR_TYPE_CHOICES)
    FACULTY_RANK_CHOICES = [("", "Select Faculty Rank")] + list(UserProfile.FACULTY_RANK_CHOICES)

    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={"placeholder": "e.g. user@bisu.edu.ph"}),
    )
    allowed_type = forms.ChoiceField(
        choices=AllowedEmail.ROLE_CHOICES,
        required=True,
    )
    supervisor_type = forms.ChoiceField(
        choices=SUPERVISOR_TYPE_CHOICES,
        required=False,
    )
    username = forms.CharField(
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "Username"}),
    )
    first_name = forms.CharField(
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "First name"}),
    )
    middle_name = forms.CharField(
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "Middle name"}),
    )
    last_name = forms.CharField(
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "Last name"}),
    )
    student_id = forms.CharField(
        required=False,
        max_length=50,
        widget=forms.TextInput(attrs={"placeholder": "Student ID"}),
    )
    faculty_id = forms.CharField(
        required=False,
        max_length=50,
        widget=forms.TextInput(attrs={"placeholder": "Faculty ID"}),
    )
    college = forms.ModelChoiceField(
        queryset=AcademicCollege.objects.none(),
        required=False,
        empty_label="Select College",
    )
    department = forms.ModelChoiceField(
        queryset=AcademicDepartment.objects.none(),
        required=False,
        empty_label="Select Department",
    )
    course = forms.ModelChoiceField(
        queryset=AcademicCourse.objects.none(),
        required=False,
        empty_label="Select Course",
    )
    student_id = forms.CharField(
        max_length=50,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Enter student ID"}),
    )
    faculty_rank = forms.ChoiceField(
        choices=FACULTY_RANK_CHOICES,
        required=False,
    )

    def __init__(
        self,
        *args,
        allowed=None,
        user=None,
        profile=None,
        allowed_type_choices=None,
        restricted_college=None,
        **kwargs,
    ):
        self.allowed = allowed
        self.user = user
        self.profile = profile
        self.restricted_college = restricted_college
        self.created_user = None
        self.created_temporary_password = ""

        initial = kwargs.get("initial", {})
        if allowed:
            initial.setdefault("email", allowed.email)
            initial.setdefault("allowed_type", allowed.allowed_type)

        if user:
            initial.setdefault("username", user.username)
            initial.setdefault("first_name", user.first_name)
            initial.setdefault("last_name", user.last_name)

        selected_college = None
        selected_department = None
        selected_course = None

        if profile:
            selected_college = profile.college
            selected_department = profile.department
            selected_course = profile.course
            initial.setdefault("middle_name", (profile.middle_name or "").strip())
            initial.setdefault("student_id", (profile.student_id or "").strip())
            initial.setdefault("faculty_id", (profile.faculty_id or "").strip())
            initial.setdefault("supervisor_type", (profile.supervisor_type or "").strip())
            initial.setdefault("faculty_rank", (profile.faculty_rank or "").strip())

        if selected_college:
            initial.setdefault("college", selected_college)
        if selected_department:
            initial.setdefault("department", selected_department)
        if selected_course:
            initial.setdefault("course", selected_course)

        kwargs["initial"] = initial
        super().__init__(*args, **kwargs)

        if allowed_type_choices is not None:
            self.fields["allowed_type"].choices = list(allowed_type_choices)

        # Usernames are managed by the account, not this management form.
        self.fields["username"].widget = forms.HiddenInput()
        if self.user:
            self.fields["username"].disabled = True

        if self.restricted_college:
            self.fields["college"].queryset = AcademicCollege.objects.filter(
                id=self.restricted_college.id
            ).order_by("name")
        else:
            self.fields["college"].queryset = AcademicCollege.objects.all().order_by("name")

        college_id = (self.data.get("college") if self.is_bound else None) or (
            str(selected_college.id) if selected_college else ""
        )
        if college_id and str(college_id).isdigit():
            self.fields["department"].queryset = AcademicDepartment.objects.filter(
                college_id=int(college_id)
            ).order_by("name")
        else:
            self.fields["department"].queryset = AcademicDepartment.objects.none()

        department_id = (self.data.get("department") if self.is_bound else None) or (
            str(selected_department.id) if selected_department else ""
        )
        if department_id and str(department_id).isdigit():
            self.fields["course"].queryset = AcademicCourse.objects.filter(
                department_id=int(department_id)
            ).order_by("name")
        else:
            self.fields["course"].queryset = AcademicCourse.objects.none()

        requested_role = (self.data.get("allowed_type") if self.is_bound else None) or (
            initial.get("allowed_type") or (allowed.allowed_type if allowed else "")
        )
        requested_role = (requested_role or "").strip().lower()
        can_assign_supervisor_type = requested_role == "supervisor"
        if not can_assign_supervisor_type:
            self.fields["supervisor_type"].disabled = True
            self.fields["supervisor_type"].required = False

        can_assign_faculty_rank = requested_role in {"teacher", "supervisor"}
        if not can_assign_faculty_rank:
            self.fields["faculty_rank"].disabled = True
            self.fields["faculty_rank"].required = False
            self.fields["faculty_id"].disabled = True
            self.fields["faculty_id"].required = False

        can_assign_student_id = bool(self.user) and requested_role == "student"
        if not can_assign_student_id:
            self.fields["student_id"].disabled = True
            self.fields["student_id"].required = False

        can_assign_academic_fields = bool(self.user) or (requested_role in {"teacher", "admin", "supervisor"})
        if not can_assign_academic_fields:
            for field_name in ("college", "department", "course"):
                self.fields[field_name].disabled = True
                self.fields[field_name].required = False

        if not self.user:
            can_provision_account = requested_role in self.PROVISIONABLE_ROLES
            if can_provision_account:
                self.fields["username"].required = False
            else:
                for field_name in ("username", "first_name", "middle_name", "last_name"):
                    self.fields[field_name].disabled = True
                    self.fields[field_name].required = False

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip().lower()

        if not email:
            raise ValidationError("Email is required.")

        if self.allowed and AllowedEmail.objects.exclude(id=self.allowed.id).filter(email__iexact=email).exists():
            raise ValidationError("This email is already authorized for another record.")

        if self.user:
            if User.objects.exclude(id=self.user.id).filter(email__iexact=email).exists():
                raise ValidationError("This email is already used by another user account.")
        else:
            requested_role = (self.data.get("allowed_type") or "").strip().lower()
            if requested_role in self.PROVISIONABLE_ROLES and User.objects.filter(email__iexact=email).exists():
                raise ValidationError("This email is already used by another user account.")

        return email

    def clean_username(self):
        if self.user:
            return self.user.username
        requested_role = (self.data.get("allowed_type") or "").strip().lower()
        if requested_role not in self.PROVISIONABLE_ROLES:
            return ""
        email = (self.cleaned_data.get("email") or "").strip().lower()
        # Reserve room for suffixes and keep supported username characters.
        base = re.sub(r"[^\w.@+-]", "", email.split("@", 1)[0])[:130] or "user"
        candidate = base
        suffix = 2
        while User.objects.filter(username__iexact=candidate).exists():
            candidate = f"{base}_{suffix}"
            suffix += 1
        return candidate

    def clean_student_id(self):
        student_id = (self.cleaned_data.get("student_id") or "").strip()
        if not student_id or not self.user:
            return student_id
        if UserProfile.objects.exclude(user=self.user).filter(student_id__iexact=student_id).exists():
            raise ValidationError("This student ID is already used by another user.")
        return student_id

    def clean_faculty_id(self):
        faculty_id = (self.cleaned_data.get("faculty_id") or "").strip()
        if not faculty_id or not self.user:
            return faculty_id
        if UserProfile.objects.exclude(user=self.user).filter(faculty_id__iexact=faculty_id).exists():
            raise ValidationError("This faculty ID is already used by another user.")
        return faculty_id

    def clean(self):
        cleaned_data = super().clean()

        allowed_role = (cleaned_data.get("allowed_type") or "").strip().lower()
        supervisor_type = (cleaned_data.get("supervisor_type") or "").strip().lower()

        if allowed_role == "supervisor":
            if supervisor_type not in {"chairperson", "dean"}:
                supervisor_type = "chairperson"
            cleaned_data["supervisor_type"] = supervisor_type
        else:
            cleaned_data["supervisor_type"] = ""

        if not self.user:
            if allowed_role in self.PROVISIONABLE_ROLES:
                username = (cleaned_data.get("username") or "").strip()
                if not username and "username" not in self.errors:
                    self.add_error("username", "Username is required to create a user account.")
            if allowed_role == "student":
                return cleaned_data

        college = cleaned_data.get("college")
        department = cleaned_data.get("department")
        course = cleaned_data.get("course")

        if allowed_role == "student":
            if not college:
                self.add_error("college", "College is required for student accounts.")
            if not department:
                self.add_error("department", "Department is required for student accounts.")
            if not course:
                self.add_error("course", "Course is required for student accounts.")

        if college and department and department.college_id != college.id:
            self.add_error("department", "Selected department is not under the selected college.")
        if department and course and course.department_id != department.id:
            self.add_error("course", "Selected course is not under the selected department.")
        if self.restricted_college and college and college.id != self.restricted_college.id:
            self.add_error("college", "You can only assign users to your own college.")

        return cleaned_data

    def save(self):
        with transaction.atomic():
            self.allowed.email = self.cleaned_data["email"]
            self.allowed.allowed_type = self.cleaned_data["allowed_type"]
            self.allowed.save(update_fields=["email", "allowed_type"])

            if self.user:
                self.user.email = self.cleaned_data["email"]
                self.user.username = self.cleaned_data["username"]
                self.user.first_name = (self.cleaned_data.get("first_name") or "").strip()
                self.user.last_name = (self.cleaned_data.get("last_name") or "").strip()
                self.user.save(update_fields=["email", "username", "first_name", "last_name"])

                profile, _ = UserProfile.objects.get_or_create(user=self.user)
                profile.middle_name = (self.cleaned_data.get("middle_name") or "").strip()
                selected_role = (self.cleaned_data.get("allowed_type") or "").strip().lower()
                profile.student_id = self.cleaned_data.get("student_id", "") if selected_role == "student" else None
                profile.faculty_id = self.cleaned_data.get("faculty_id", "") if selected_role in {"teacher", "supervisor"} else None
                profile.supervisor_type = self.cleaned_data.get("supervisor_type", "") if selected_role == "supervisor" else ""
                profile.faculty_rank = self.cleaned_data.get("faculty_rank", "") if selected_role in {"teacher", "supervisor"} else ""
                set_user_roles(
                    self.user,
                    [selected_role],
                    supervisor_type=profile.supervisor_type,
                )

                if selected_role in self.ACADEMIC_ASSIGNABLE_ROLES:
                    college = self.cleaned_data.get("college")
                    department = self.cleaned_data.get("department")
                    course = self.cleaned_data.get("course")
                    profile.college = college
                    profile.department = department
                    profile.course = course
                else:
                    profile.college = None
                    profile.department = None
                    profile.course = None
                profile.save(update_fields=["middle_name", "student_id", "faculty_id", "supervisor_type", "college", "department", "course", "faculty_rank"])
            else:
                role = (self.cleaned_data.get("allowed_type") or "").strip().lower()
                if role in self.PROVISIONABLE_ROLES:
                    temporary_password = make_temporary_password()
                    new_user = User.objects.create(
                        username=self.cleaned_data["username"],
                        email=self.cleaned_data["email"],
                        first_name=(self.cleaned_data.get("first_name") or "").strip(),
                        last_name=(self.cleaned_data.get("last_name") or "").strip(),
                    )
                    new_user.set_password(temporary_password)
                    new_user.save(update_fields=["password"])

                    profile, _ = UserProfile.objects.get_or_create(user=new_user)
                    profile.middle_name = (self.cleaned_data.get("middle_name") or "").strip()
                    profile.student_id = None
                    profile.faculty_id = self.cleaned_data.get("faculty_id", "") if role in {"teacher", "supervisor"} else None
                    profile.supervisor_type = self.cleaned_data.get("supervisor_type", "") if role == "supervisor" else ""
                    profile.faculty_rank = self.cleaned_data.get("faculty_rank", "") if role in {"teacher", "supervisor"} else ""
                    set_user_roles(
                        new_user,
                        [role],
                        supervisor_type=profile.supervisor_type,
                    )
                    if role in self.ACADEMIC_ASSIGNABLE_ROLES:
                        college = self.cleaned_data.get("college")
                        department = self.cleaned_data.get("department")
                        course = self.cleaned_data.get("course")
                        profile.college = college
                        profile.department = department
                        profile.course = course
                    else:
                        profile.college = None
                        profile.department = None
                        profile.course = None
                    profile.save(update_fields=["middle_name", "student_id", "faculty_id", "supervisor_type", "college", "department", "course", "faculty_rank"])

                    self.allowed.is_registered = True
                    self.allowed.save(update_fields=["is_registered"])
                    self.user = new_user
                    self.created_user = new_user
                    self.created_temporary_password = temporary_password

        return self.allowed

class AllowedEmailUploadForm(forms.Form):
    file = forms.FileField()

    def clean_file(self):
        return validate_csv_upload(self.cleaned_data["file"])


class AcademicCollegeForm(forms.ModelForm):
    class Meta:
        model = AcademicCollege
        fields = ("name", "code")
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. College of Technology"}),
            "code": forms.TextInput(attrs={"placeholder": "e.g. COT"}),
        }


class AcademicDepartmentForm(forms.ModelForm):
    class Meta:
        model = AcademicDepartment
        fields = ("college", "name", "code")
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. Information Technology"}),
            "code": forms.TextInput(attrs={"placeholder": "e.g. IT"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["college"].queryset = AcademicCollege.objects.all().order_by("name")


class AcademicCourseForm(forms.ModelForm):
    class Meta:
        model = AcademicCourse
        fields = ("department", "name", "code")
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "e.g. BS Information Technology"}),
            "code": forms.TextInput(attrs={"placeholder": "e.g. BSIT"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["department"].queryset = AcademicDepartment.objects.select_related("college").order_by(
            "college__name",
            "name",
        )


class AcademicCurriculumForm(forms.ModelForm):
    class Meta:
        model = AcademicCurriculum
        fields = ("course", "curriculum_name")
        widgets = {
            "curriculum_name": forms.TextInput(attrs={"placeholder": "e.g. BS Computer Science 2023 Curriculum"}),
        }
        labels = {
            "course": "Course",
            "curriculum_name": "Curriculum Name",
        }

    def __init__(self, *args, course_scope=None, **kwargs):
        super().__init__(*args, **kwargs)
        queryset = AcademicCourse.objects.select_related(
            "department",
            "department__college",
        )
        if course_scope:
            queryset = queryset.filter(id=course_scope.id)
            self.initial.setdefault("course", course_scope)
        self.fields["course"].queryset = queryset.order_by(
            "department__college__name",
            "department__name",
            "name",
        )
        if course_scope:
            self.fields["course"].disabled = True


class SubjectCatalogForm(forms.ModelForm):
    class Meta:
        model = AcademicSubject
        fields = (
            "curriculum",
            "year_level",
            "semester",
            "subject_code",
            "subject_title",
        )
        widgets = {
            "curriculum": forms.Select(),
            "year_level": forms.TextInput(attrs={"placeholder": "e.g. 1"}),
            "semester": forms.TextInput(attrs={"placeholder": "e.g. 1"}),
            "subject_code": forms.TextInput(attrs={"placeholder": "e.g. CC101"}),
            "subject_title": forms.TextInput(attrs={"placeholder": "e.g. Introduction to Computing"}),
        }
        labels = {
            "curriculum": "Curriculum",
            "year_level": "Year Level",
            "semester": "Semester",
            "subject_code": "Subject Code",
            "subject_title": "Subject Title",
        }

    def __init__(self, *args, course_scope=None, **kwargs):
        self.course_scope = course_scope
        super().__init__(*args, **kwargs)
        queryset = AcademicCurriculum.objects.select_related(
            "course",
            "course__department",
            "course__department__college",
        )
        if course_scope:
            queryset = queryset.filter(course=course_scope)
        self.fields["curriculum"].queryset = queryset.order_by(
            "course__department__college__name",
            "course__department__name",
            "course__name",
            "curriculum_name",
        )
        self.fields["curriculum"].required = True
        self.fields["year_level"].required = True
        self.fields["semester"].required = True

    def clean_curriculum(self):
        curriculum = self.cleaned_data.get("curriculum")
        if self.course_scope and curriculum and curriculum.course_id != self.course_scope.id:
            raise ValidationError("Selected curriculum is outside your assigned course.")
        return curriculum


class SubjectCatalogUploadForm(forms.Form):
    file = forms.FileField()

    def clean_file(self):
        return validate_csv_upload(self.cleaned_data["file"])


class StudentEnrollmentUploadForm(forms.Form):
    file = forms.FileField(
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".csv"}),
        help_text=(
            "CSV columns: student_id, name. Use ISMIS name format, for example: Kennedy, John."
        )
    )

    def clean_file(self):
        return validate_csv_upload(self.cleaned_data["file"])


class UsernameOrEmailAuthenticationForm(AuthenticationForm):
    username = forms.CharField(
        label="Username or Email",
        widget=forms.TextInput(
            attrs={
                "autofocus": True,
                "autocapitalize": "none",
                "autocomplete": "username",
                "placeholder": "Enter your username or email",
            }
        ),
    )

    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": (
            "Please enter a correct username/email and password. Note that both "
            "fields may be case-sensitive."
        ),
    }

    def clean(self):
        identifier = (self.cleaned_data.get("username") or "").strip()
        if "@" in identifier:
            matches = list(
                User.objects.filter(email__iexact=identifier, is_active=True)
                .order_by("id")
                .values_list("username", flat=True)[:2]
            )
            if len(matches) == 1:
                self.cleaned_data["username"] = matches[0]
        return super().clean()


class FacultyWorkloadUploadForm(forms.Form):
    file = forms.FileField(
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".csv"}),
        help_text="CSV columns: subject_code, course/program, year_level, section."
    )

    def clean_file(self):
        return validate_csv_upload(self.cleaned_data["file"])


class CourseOfferingForm(forms.ModelForm):
    YEAR_LEVEL_CHOICES = (
        ("1", "1"),
        ("2", "2"),
        ("3", "3"),
        ("4", "4"),
    )
    SECTION_CHOICES = (
        ("A", "A"),
        ("B", "B"),
        ("C", "C"),
        ("D", "D"),
        ("E", "E"),
    )

    college = forms.ModelChoiceField(
        queryset=AcademicCollege.objects.all().order_by("name"),
        required=False,
        empty_label="Select College",
    )
    department = forms.ModelChoiceField(
        queryset=AcademicDepartment.objects.none(),
        required=False,
        empty_label="Select Department",
    )
    subject = forms.ModelChoiceField(
        queryset=AcademicSubject.objects.none(),
        required=True,
        empty_label="Select Subject",
    )
    curriculum = forms.ModelChoiceField(
        queryset=AcademicCurriculum.objects.none(),
        required=False,
        empty_label="Select Curriculum",
    )
    academic_year = forms.CharField(
        required=True,
        max_length=9,
        widget=forms.TextInput(attrs={"placeholder": "e.g. 2025-2026"}),
    )
    semester = forms.ChoiceField(
        choices=CourseOffering.SEMESTER_CHOICES,
        required=True,
    )
    year_level = forms.ChoiceField(
        choices=YEAR_LEVEL_CHOICES,
        required=True,
    )
    section = forms.ChoiceField(
        choices=SECTION_CHOICES,
        required=True,
    )

    class Meta:
        model = CourseOffering
        fields = (
            "teacher",
            "course",
            "curriculum",
            "subject",
            "year_level",
            "section",
            "academic_year",
            "semester",
        )
        labels = {
            "teacher": "Instructor",
            "course": "Course",
            "curriculum": "Curriculum",
            "subject": "Curriculum Subject",
            "year_level": "Year Level",
            "section": "Section",
            "academic_year": "Academic Year",
            "semester": "Semester",
        }

    def __init__(self, *args, actor_college=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor_college = actor_college
        self.fields["teacher"].queryset = User.objects.filter(
            role_assignments__role__role_name__in=("teacher", "supervisor"),
        ).distinct().order_by("last_name", "first_name", "username")
        self.fields["course"].required = True
        self.fields["curriculum"].required = False
        self.fields["course"].queryset = AcademicCourse.objects.none()
        self.fields["subject"].widget.attrs["required"] = True

        if self.actor_college:
            self.fields["college"].queryset = AcademicCollege.objects.filter(id=self.actor_college.id)
            self.initial.setdefault("college", self.actor_college)
        else:
            self.fields["college"].queryset = AcademicCollege.objects.all().order_by("name")

        curriculum_queryset = AcademicCurriculum.objects.select_related(
            "course",
            "course__department",
            "course__department__college",
        )
        if self.actor_college:
            curriculum_queryset = curriculum_queryset.filter(course__department__college=self.actor_college)
        self.fields["curriculum"].queryset = curriculum_queryset.order_by(
            "course__department__college__name",
            "course__department__name",
            "course__name",
            "curriculum_name",
        )

        subject_queryset = AcademicSubject.objects.select_related(
            "curriculum",
            "course",
            "course__department",
            "course__department__college",
        )
        if self.actor_college:
            subject_queryset = subject_queryset.filter(course__department__college=self.actor_college)

        selected_college = None
        selected_department = None
        selected_course = None
        selected_curriculum = None
        selected_subject = None

        if getattr(self.instance, "pk", None) and self.instance.course_id:
            selected_course = self.instance.course
            selected_department = selected_course.department
            selected_college = selected_department.college
            self.initial.setdefault("college", selected_college)
            self.initial.setdefault("department", selected_department)
            self.initial.setdefault("course", selected_course)
            self.initial.setdefault("year_level", self.instance.year_level)
            self.initial.setdefault("section", self.instance.section)
            self.initial.setdefault("academic_year", self.instance.academic_year)
            self.initial.setdefault("semester", self.instance.semester)
        if getattr(self.instance, "pk", None) and self.instance.subject_id:
            selected_subject = self.instance.subject
            self.initial.setdefault("subject", selected_subject)
            if selected_subject.curriculum_id:
                selected_curriculum = selected_subject.curriculum
                self.initial.setdefault("curriculum", selected_curriculum)

        if self.actor_college and selected_college is None:
            selected_college = self.actor_college

        college_id = (self.data.get("college") if self.is_bound else None) or (
            str(selected_college.id) if selected_college else ""
        )
        if college_id and str(college_id).isdigit():
            department_queryset = AcademicDepartment.objects.filter(college_id=int(college_id))
            if self.actor_college:
                department_queryset = department_queryset.filter(college_id=self.actor_college.id)
            self.fields["department"].queryset = department_queryset.order_by("name")
        else:
            self.fields["department"].queryset = AcademicDepartment.objects.none()

        department_id = (self.data.get("department") if self.is_bound else None) or (
            str(selected_department.id) if selected_department else ""
        )
        if department_id and str(department_id).isdigit():
            course_queryset = AcademicCourse.objects.filter(department_id=int(department_id))
            if self.actor_college:
                course_queryset = course_queryset.filter(department__college=self.actor_college)
            self.fields["course"].queryset = course_queryset.order_by("name")
        elif selected_course:
            course_queryset = AcademicCourse.objects.filter(id=selected_course.id)
            if self.actor_college:
                course_queryset = course_queryset.filter(department__college=self.actor_college)
            self.fields["course"].queryset = course_queryset

        course_id = (self.data.get("course") if self.is_bound else None) or (
            str(selected_course.id) if selected_course else ""
        )
        curriculum_id = (self.data.get("curriculum") if self.is_bound else None) or (
            str(selected_curriculum.id) if selected_curriculum else ""
        )

        scoped_subject_queryset = subject_queryset
        if course_id and str(course_id).isdigit():
            scoped_subject_queryset = scoped_subject_queryset.filter(course_id=int(course_id))
        if curriculum_id and str(curriculum_id).isdigit():
            scoped_subject_queryset = scoped_subject_queryset.filter(curriculum_id=int(curriculum_id))

        self.fields["subject"].queryset = scoped_subject_queryset.order_by(
            "course__department__college__name",
            "course__department__name",
            "course__name",
            "curriculum__curriculum_name",
            "subject_code",
            "subject_title",
        )

        if selected_subject:
            subject_exists = self.fields["subject"].queryset.filter(id=selected_subject.id).exists()
            if not subject_exists:
                self.fields["subject"].queryset = (
                    self.fields["subject"].queryset
                    | AcademicSubject.objects.filter(id=selected_subject.id)
                )

    def clean_academic_year(self):
        value = (self.cleaned_data.get("academic_year") or "").strip()
        if not value:
            raise ValidationError("Academic year is required (e.g. 2025-2026).")

        if not re.fullmatch(r"\d{4}-\d{4}", value):
            raise ValidationError("Academic year must be in YYYY-YYYY format (e.g. 2025-2026).")

        start_year, end_year = value.split("-")
        if int(end_year) != int(start_year) + 1:
            raise ValidationError("Academic year must contain consecutive years (e.g. 2025-2026).")

        return value

    def clean(self):
        cleaned_data = super().clean()
        college = cleaned_data.get("college")
        department = cleaned_data.get("department")
        course = cleaned_data.get("course")
        curriculum = cleaned_data.get("curriculum")
        subject = cleaned_data.get("subject")

        if not course:
            self.add_error("course", "Course is required.")
        if course and not curriculum:
            has_curricula = AcademicCurriculum.objects.filter(course=course).exists()
            if has_curricula:
                self.add_error("curriculum", "Select the curriculum for this offering.")
        if curriculum and course and curriculum.course_id != course.id:
            self.add_error("curriculum", "Selected curriculum is not under the selected course.")
        if not subject:
            self.add_error("subject", "Subject is required.")
        teacher = cleaned_data.get("teacher")
        year_level = (cleaned_data.get("year_level") or "").strip()
        section = (cleaned_data.get("section") or "").strip().upper()
        semester = (cleaned_data.get("semester") or "").strip()
        academic_year = (cleaned_data.get("academic_year") or "").strip()
        cleaned_data["subject"] = subject
        cleaned_data["year_level"] = year_level
        cleaned_data["section"] = section
        cleaned_data["semester"] = semester
        cleaned_data["academic_year"] = academic_year
        if not year_level:
            self.add_error("year_level", "Year level is required.")
        if not section:
            self.add_error("section", "Section is required.")
        if not semester:
            self.add_error("semester", "Semester is required.")
        if year_level and year_level not in dict(self.YEAR_LEVEL_CHOICES):
            self.add_error("year_level", "Year level must be 1, 2, 3, or 4.")
        if section and section not in dict(self.SECTION_CHOICES):
            self.add_error("section", "Section must be A, B, C, D, or E.")
        if semester and semester not in dict(CourseOffering.SEMESTER_CHOICES):
            self.add_error("semester", "Only 1st and 2nd semester offerings are allowed.")

        if department and college and department.college_id != college.id:
            self.add_error("department", "Selected department is not under the selected college.")
        if course and department and course.department_id != department.id:
            self.add_error("course", "Selected course is not under the selected department.")
        if subject and not subject.course_id:
            self.add_error("subject", "Selected subject is not linked to any course curriculum.")
        subject_course_id = subject.course_id if subject else None
        if subject and not subject_course_id and subject.curriculum_id and subject.curriculum:
            subject_course_id = subject.curriculum.course_id
        if subject and course and subject_course_id and subject_course_id != course.id:
            self.add_error("subject", "Selected subject is not part of the selected course curriculum.")
        if subject and curriculum and subject.curriculum_id and subject.curriculum_id != curriculum.id:
            self.add_error("subject", "Selected subject is not part of the selected curriculum.")
        if self.actor_college and college and college.id != self.actor_college.id:
            self.add_error("college", "You can only manage course offerings under your own college.")
        if self.actor_college and course and course.department.college_id != self.actor_college.id:
            self.add_error("course", "Selected course is outside your assigned college.")
        if self.actor_college and curriculum and curriculum.course.department.college_id != self.actor_college.id:
            self.add_error("curriculum", "Selected curriculum is outside your assigned college.")
        if self.actor_college and subject and subject_course_id:
            if course and subject_course_id != course.id:
                self.add_error("subject", "Selected subject is not part of the selected course.")
            subject_college_id = None
            if subject.course_id and subject.course and subject.course.department_id:
                subject_college_id = subject.course.department.college_id
            elif subject.curriculum_id and subject.curriculum and subject.curriculum.course_id:
                subject_college_id = subject.curriculum.course.department.college_id
            if subject_college_id and subject_college_id != self.actor_college.id:
                self.add_error("subject", "Selected subject is outside your assigned college.")

        if subject and course and teacher and year_level and section and semester and academic_year:
            duplicate_qs = CourseOffering.objects.filter(
                subject=subject,
                course=course,
                teacher=teacher,
                year_level=year_level,
                section__iexact=section,
                academic_year_ref__ay_name=academic_year,
                semester_ref__semester_name=semester,
            )
            if self.instance and self.instance.pk:
                duplicate_qs = duplicate_qs.exclude(pk=self.instance.pk)
            if duplicate_qs.exists():
                teacher_name = teacher.get_full_name() or teacher.username
                subject_label = f"{subject.subject_code} - {subject.subject_title}".strip(" -")
                self.add_error(
                    "section",
                    (
                        f"Duplicate assignment: {teacher_name} is already assigned to "
                        f"{subject_label}, {course}, Year {year_level}, Section {section}, "
                        f"{dict(CourseOffering.SEMESTER_CHOICES).get(semester, semester)} "
                        f"AY {academic_year}."
                    ),
                )

        return cleaned_data

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.subject = self.cleaned_data.get("subject")
        obj.year_level = (self.cleaned_data.get("year_level") or "").strip()
        obj.section = (self.cleaned_data.get("section") or "").strip().upper()
        obj.academic_year = (self.cleaned_data.get("academic_year") or "").strip()
        obj.semester = (self.cleaned_data.get("semester") or "").strip()

        if commit:
            obj.save()
        return obj


class QuestionnaireVersionSelect(forms.Select):
    def create_option(self, *args, **kwargs):
        option = super().create_option(*args, **kwargs)
        if option["value"] == "":
            option["attrs"].update({"disabled": True, "hidden": True})
        return option


class EvaluationPeriodForm(forms.ModelForm):
    student_questionnaire = forms.ModelChoiceField(
        queryset=QuestionnaireVersion.objects.none(), label="Student Questionnaire (SET)",
        widget=QuestionnaireVersionSelect(attrs={"class": "form-select js-questionnaire-select", "data-type": "student"}),
        empty_label="Select a published SET version",
    )
    supervisor_questionnaire = forms.ModelChoiceField(
        queryset=QuestionnaireVersion.objects.none(), label="Supervisor Questionnaire (SEF)",
        widget=QuestionnaireVersionSelect(attrs={"class": "form-select js-questionnaire-select", "data-type": "supervisor"}),
        empty_label="Select a published SEF version",
    )

    ALLOWED_SEMESTER_CHOICES = (
        ("1st", "1st Semester"),
        ("2nd", "2nd Semester"),
    )

    semester = forms.ChoiceField(
        choices=ALLOWED_SEMESTER_CHOICES,
        required=True,
    )
    academic_year = forms.CharField(
        required=True,
        max_length=9,
        widget=forms.TextInput(attrs={
            "placeholder": "e.g. 2026-2027", "pattern": "[0-9]{4}-[0-9]{4}",
            "minlength": 9, "maxlength": 9, "autocomplete": "off",
            "class": "form-control js-academic-year",
            "title": "Enter consecutive years, for example 2026-2027.",
        }),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name not in ("academic_year", "student_questionnaire", "supervisor_questionnaire"):
                field.widget.attrs["class"] = "form-check-input" if name == "is_open" else ("form-select" if name == "semester" else "form-control")
        assignments = list(self.instance.questionnaire_assignments.select_related("questionnaire_version")) if self.instance.pk else []
        self.assignment_by_type = {a.evaluator_type: a for a in assignments}
        self.questionnaires_locked = bool(self.instance.pk and (
            self.instance.is_open or Feedback.objects.filter(period=self.instance).exists()
        ))
        for kind in ("student", "supervisor"):
            field_name = f"{kind}_questionnaire"
            assignment = self.assignment_by_type.get(kind)
            field = self.fields[field_name]
            field.label_from_instance = lambda version: version.title
            if self.questionnaires_locked:
                field.queryset = QuestionnaireVersion.objects.filter(pk=assignment.questionnaire_version_id) if assignment else QuestionnaireVersion.objects.none()
                field.disabled = True
                field.required = False
            else:
                field.queryset = QuestionnaireVersion.objects.filter(evaluator_type=kind, status="published").order_by("-version_number")
            if assignment:
                self.initial[field_name] = assignment.questionnaire_version_id
        # Evaluation periods are strictly semester-end cycles.
        self.fields["semester"].choices = self.ALLOWED_SEMESTER_CHOICES
        if getattr(self.instance, "pk", None):
            self.initial.setdefault("semester", self.instance.semester)
            self.initial.setdefault("academic_year", self.instance.academic_year)

    @staticmethod
    def _generated_period_name(semester, academic_year):
        semester_label = dict(EvaluationPeriodForm.ALLOWED_SEMESTER_CHOICES).get(semester, semester or "")
        parts = [part for part in [semester_label, f"AY {academic_year}" if academic_year else ""] if part]
        return " | ".join(parts) or "Evaluation Period"

    class Meta:
        model = EvaluationPeriod
        fields = (
            "semester",
            "academic_year",
            "start_date",
            "end_date",
            "is_open",
            "description",
        )
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
            "description": forms.Textarea(
                attrs={
                    "rows": 4,
                    "placeholder": "Optional notes for this period (coverage, reminders, etc.)",
                }
            ),
        }

    def clean_academic_year(self):
        value = (self.cleaned_data.get("academic_year") or "").strip()
        if not value:
            return value

        if not re.fullmatch(r"[0-9]{4}-[0-9]{4}", value):
            raise ValidationError("Academic year must be in YYYY-YYYY format (e.g. 2025-2026).")

        start_year, end_year = value.split("-")
        if int(start_year) < 1000 or int(end_year) != int(start_year) + 1:
            raise ValidationError("Academic year must be consecutive (e.g. 2025-2026).")

        return value

    def clean(self):
        cleaned_data = super().clean()
        start_date = cleaned_data.get("start_date")
        end_date = cleaned_data.get("end_date")
        semester = (cleaned_data.get("semester") or "").strip()
        academic_year = (cleaned_data.get("academic_year") or "").strip()

        if start_date and end_date and end_date < start_date:
            self.add_error("end_date", "End date cannot be earlier than start date.")

        if semester and semester not in dict(self.ALLOWED_SEMESTER_CHOICES):
            self.add_error("semester", "Only 1st and 2nd semester periods are allowed.")

        if not academic_year and "academic_year" not in self.errors:
            self.add_error("academic_year", "Academic year is required (e.g. 2026-2027).")

        if academic_year and semester in dict(self.ALLOWED_SEMESTER_CHOICES):
            duplicate_qs = EvaluationPeriod.objects.filter(
                academic_year_ref__ay_name=academic_year,
                semester_ref__semester_name=semester,
            )
            if self.instance and self.instance.pk:
                duplicate_qs = duplicate_qs.exclude(pk=self.instance.pk)
            if duplicate_qs.exists():
                semester_label = dict(self.ALLOWED_SEMESTER_CHOICES).get(semester, semester)
                self.add_error(
                    "semester",
                    f"{semester_label} period for AY {academic_year} already exists.",
                )

        from .view_helpers.questionnaires import questionnaire_version_errors
        for kind in ("student", "supervisor"):
            name = f"{kind}_questionnaire"
            selected = cleaned_data.get(name)
            if self.questionnaires_locked and name in self.data:
                original = self.initial.get(name)
                if str(self.data.get(name) or "") != str(original or ""):
                    self.add_error(name, "Questionnaires cannot change while the period is open or after submissions exist.")
            if selected and (not self.questionnaires_locked or cleaned_data.get("is_open")):
                for error in questionnaire_version_errors(selected, kind):
                    self.add_error(name, error)
            if cleaned_data.get("is_open") and not selected and name not in self.errors:
                self.add_error(name, "Select a published questionnaire before opening this period.")
        return cleaned_data

    @transaction.atomic
    def save(self, commit=True, actor=None):
        if not commit:
            raise ValueError("Save the period and questionnaire assignments together with commit=True.")
        if self.instance.pk:
            current = EvaluationPeriod.objects.select_for_update().get(pk=self.instance.pk)
            locked = current.is_open or Feedback.objects.filter(period=current).exists()
            if locked:
                current_ids = dict(current.questionnaire_assignments.values_list("evaluator_type", "questionnaire_version_id"))
                for kind in ("student", "supervisor"):
                    chosen = self.cleaned_data.get(f"{kind}_questionnaire")
                    if (chosen.pk if chosen else None) != current_ids.get(kind):
                        raise ValidationError("Questionnaire selections are locked. Reload the period and try again.")
        obj = super().save(commit=False)
        semester = (self.cleaned_data.get("semester") or "").strip()
        academic_year = (self.cleaned_data.get("academic_year") or "").strip()
        obj.academic_year = academic_year
        obj.semester = semester
        obj.name = self._generated_period_name(semester, academic_year)
        if commit:
            obj.save()
        for kind in ("student", "supervisor"):
            version = self.cleaned_data.get(f"{kind}_questionnaire")
            if version:
                assignment = EvaluationPeriodQuestionnaire.objects.filter(evaluation_period=obj, evaluator_type=kind).first()
                if not assignment:
                    EvaluationPeriodQuestionnaire.objects.create(evaluation_period=obj, evaluator_type=kind,
                        questionnaire_version=version, assigned_by=actor)
                elif assignment.questionnaire_version_id != version.pk:
                    assignment.questionnaire_version = version
                    assignment.assigned_by = actor
                    assignment.assigned_at = timezone.now()
                    assignment.save(update_fields=["questionnaire_version", "assigned_by", "assigned_at"])
        from .view_helpers.questionnaires import ensure_period_questionnaire_assignments
        ensure_period_questionnaire_assignments(obj, actor)
        return obj


class ProfilePhotoUpdateForm(forms.Form):
    profile_photo = forms.ImageField(
        required=True,
        widget=forms.FileInput(
            attrs={
                "accept": "image/jpeg,image/png,image/webp",
                "class": "visually-hidden",
                "id": "id_profile_photo_modal",
            }
        ),
    )

    def clean_profile_photo(self):
        return validate_profile_photo_upload(self.cleaned_data.get("profile_photo"))

    def save(self, profile):
        profile.profile_photo = self.cleaned_data["profile_photo"]
        profile.save(update_fields=["profile_photo"])
        return profile


class UserProfileUpdateForm(forms.Form):
    username = forms.CharField(
        required=True,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "Username"}),
    )
    role = forms.CharField(disabled=True, required=False)
    first_name = forms.CharField(
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "First name"}),
    )
    middle_name = forms.CharField(
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "Middle name"}),
    )
    last_name = forms.CharField(
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "Last name"}),
    )
    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(attrs={"placeholder": "you@bisu.edu.ph"}),
    )

    def __init__(self, *args, user=None, profile=None, role_display=None, **kwargs):
        self.user = user
        self.profile = profile
        initial = kwargs.get("initial", {})
        if user:
            initial.setdefault("username", user.username)
            initial.setdefault("first_name", user.first_name)
            initial.setdefault("last_name", user.last_name)
            initial.setdefault("email", user.email)
        if profile:
            initial.setdefault("middle_name", (profile.middle_name or "").strip())
        if role_display:
            initial["role"] = role_display
        elif user:
            resolved_role = primary_role_for_user(user)
            resolved_role_label = role_label(resolved_role)
            if resolved_role == "supervisor":
                supervisor_assignment = (
                    user.role_assignments.filter(role__role_name="supervisor")
                    .select_related("role")
                    .first()
                )
                supervisor_type = (getattr(supervisor_assignment, "supervisor_type", "") or "").strip().lower()
                supervisor_type_label = dict(UserProfile.SUPERVISOR_TYPE_CHOICES).get(
                    supervisor_type,
                    supervisor_type.title(),
                )
                if supervisor_type:
                    resolved_role_label = f"{resolved_role_label} ({supervisor_type_label})"
            initial.setdefault("role", resolved_role_label)
        kwargs["initial"] = initial
        super().__init__(*args, **kwargs)

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip().lower()
        exists = User.objects.exclude(id=getattr(self.user, "id", None)).filter(email__iexact=email).exists()
        if exists:
            raise ValidationError("Email is already used by another account.")
        return email

    def clean_username(self):
        username = (self.cleaned_data.get("username") or "").strip()
        if not username:
            raise ValidationError("Username is required.")
        exists = User.objects.exclude(id=getattr(self.user, "id", None)).filter(username__iexact=username).exists()
        if exists:
            raise ValidationError("Username is already used by another account.")
        return username

    def save(self):
        self.user.first_name = (self.cleaned_data.get("first_name") or "").strip()
        self.user.last_name = (self.cleaned_data.get("last_name") or "").strip()
        self.user.username = self.cleaned_data.get("username")
        self.user.email = self.cleaned_data.get("email")
        self.user.save(update_fields=["first_name", "last_name", "username", "email"])
        if self.profile:
            self.profile.middle_name = (self.cleaned_data.get("middle_name") or "").strip()
            self.profile.save(update_fields=["middle_name"])
        return self.user


class QuestionnaireQuestionForm(forms.ModelForm):
    class Meta:
        model = QuestionnaireQuestion
        fields = (
            "evaluator_type",
            "section",
            "section_description",
            "text",
            "verification_guide",
            "order",
            "is_active",
        )
        widgets = {
            "section": forms.TextInput(attrs={"placeholder": "Example: A. Management of Teaching and Learning"}),
            "section_description": forms.Textarea(attrs={"rows": 4, "placeholder": "Optional section description"}),
            "text": forms.Textarea(
                attrs={
                    "rows": 3,
                    "placeholder": "Example: The instructor explained the lesson clearly.",
                }
            ),
            "verification_guide": forms.Textarea(
                attrs={
                    "rows": 4,
                    "placeholder": "Optional for student instrument. For supervisor, add suggested means for verification.",
                }
            ),
            "order": forms.NumberInput(attrs={"min": 1}),
        }


class FacultyDevelopmentPlanForm(forms.ModelForm):
    class Meta:
        model = FacultyDevelopmentPlan
        fields = (
            "areas_for_improvement",
            "development_activities",
            "action_plan",
        )
        labels = {
            "areas_for_improvement": "Areas for Improvement",
            "development_activities": "Proposed Learning and Development Activities",
            "action_plan": "Action Plan",
        }
        widgets = {
            "areas_for_improvement": forms.Textarea(
                attrs={
                    "rows": 5,
                    "placeholder": "Describe the faculty member's priority areas for improvement.",
                }
            ),
            "development_activities": forms.Textarea(
                attrs={
                    "rows": 5,
                    "placeholder": "List recommended learning and development activities.",
                }
            ),
            "action_plan": forms.Textarea(
                attrs={
                    "rows": 5,
                    "placeholder": "State the action plan, target support, and follow-up activities.",
                }
            ),
        }

    def clean(self):
        cleaned_data = super().clean()
        for field_name in ("areas_for_improvement", "development_activities", "action_plan"):
            value = (cleaned_data.get(field_name) or "").strip()
            if not value:
                self.add_error(field_name, "This field is required before submitting the development plan.")
            cleaned_data[field_name] = value
        return cleaned_data


class FeedbackForm(forms.Form):
    teacher = forms.ModelChoiceField(queryset=User.objects.none())
    text = forms.CharField(widget=forms.Textarea(attrs={"rows": 5, "placeholder": "Write your feedback here..."}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["teacher"].queryset = User.objects.filter(
            role_assignments__role__role_name="teacher"
        ).distinct().order_by("username")


class SignUpForm(forms.ModelForm):
    first_name = forms.CharField(
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Juan"}),
    )
    middle_name = forms.CharField(
        required=False,
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Santos"}),
    )
    last_name = forms.CharField(
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Dela Cruz"}),
    )
    password1 = forms.CharField(
        label="Password",
        widget=forms.PasswordInput(attrs={"placeholder": "Create password"}),
    )
    password2 = forms.CharField(
        label="Confirm Password",
        widget=forms.PasswordInput(attrs={"placeholder": "Confirm password"}),
    )
    college = forms.ModelChoiceField(
        queryset=AcademicCollege.objects.none(),
        required=False,
        empty_label="Select College",
    )
    department = forms.ModelChoiceField(
        queryset=AcademicDepartment.objects.none(),
        required=False,
        empty_label="Select Department",
    )
    course = forms.ModelChoiceField(
        queryset=AcademicCourse.objects.none(),
        required=False,
        empty_label="Select Course",
    )

    class Meta:
        model = User
        fields = ("first_name", "last_name", "username", "email")
        help_texts = {"username": "", "email": ""}
        widgets = {
            "username": forms.TextInput(attrs={"placeholder": "Choose username"}),
            "email": forms.EmailInput(attrs={"placeholder": "you@bisu.edu.ph"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "student_id" not in self.fields:
            self.fields["student_id"] = forms.CharField(
                max_length=50,
                required=False,
                widget=forms.TextInput(attrs={"placeholder": "Enter student ID"}),
            )
        self.fields["college"].queryset = AcademicCollege.objects.all().order_by("name")
        self.fields["department"].queryset = AcademicDepartment.objects.none()
        self.fields["course"].queryset = AcademicCourse.objects.none()

        college_id = self.data.get("college") if hasattr(self, "data") else None
        department_id = self.data.get("department") if hasattr(self, "data") else None

        if college_id:
            try:
                college_pk = int(college_id)
                self.fields["department"].queryset = AcademicDepartment.objects.filter(
                    college_id=college_pk
                ).order_by("name")
            except (TypeError, ValueError):
                self.fields["department"].queryset = AcademicDepartment.objects.none()

        if department_id:
            try:
                department_pk = int(department_id)
                self.fields["course"].queryset = AcademicCourse.objects.filter(
                    department_id=department_pk
                ).order_by("name")
            except (TypeError, ValueError):
                self.fields["course"].queryset = AcademicCourse.objects.none()

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip().lower()

        allowed = AllowedEmail.objects.filter(email__iexact=email).first()
        if not allowed:
            raise ValidationError("This email is not authorized. Please contact the secretary.")
        if allowed.is_registered:
            raise ValidationError("This email is already registered. Please login instead.")

        self._allowed_role = allowed.allowed_type
        return email

    def clean_student_id(self):
        student_id = (self.cleaned_data.get("student_id") or "").strip()
        email = (self.cleaned_data.get("email") or self.data.get("email") or "").strip().lower()
        allowed_role = (getattr(self, "_allowed_role", "") or "").strip().lower()
        if not allowed_role and email:
            allowed = AllowedEmail.objects.filter(email__iexact=email).first()
            allowed_role = (allowed.allowed_type or "").strip().lower() if allowed else ""

        if allowed_role == "student" and not student_id:
            raise ValidationError("Student ID is required for student signup.")
        if student_id and UserProfile.objects.filter(student_id__iexact=student_id).exists():
            raise ValidationError("This student ID is already used by another user.")
        return student_id

    def clean(self):
        cleaned_data = super().clean()
        password1 = cleaned_data.get("password1")
        password2 = cleaned_data.get("password2")
        if password1 and password2 and password1 != password2:
            self.add_error("password2", "Passwords do not match.")

        allowed_role = (getattr(self, "_allowed_role", "") or "").strip().lower()
        college = cleaned_data.get("college")
        department = cleaned_data.get("department")
        course = cleaned_data.get("course")

        if allowed_role == "student":
            required_student_fields = (
                ("college", "College"),
                ("department", "Department"),
                ("course", "Course"),
            )
            for field_name, label in required_student_fields:
                value = cleaned_data.get(field_name)
                if not value:
                    self.add_error(field_name, f"{label} is required for student signup.")
        elif allowed_role == "teacher":
            required_teacher_fields = (
                ("college", "College"),
                ("department", "Department"),
                ("course", "Course"),
            )
            for field_name, label in required_teacher_fields:
                value = cleaned_data.get(field_name)
                if not value:
                    self.add_error(field_name, f"{label} is required for instructor signup.")

        if college and department and department.college_id != college.id:
            self.add_error("department", "Selected department is not under the chosen college.")
        if department and course and course.department_id != department.id:
            self.add_error("course", "Selected course is not under the chosen department.")
        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data["email"].strip().lower()
        user.first_name = (self.cleaned_data.get("first_name") or "").strip()
        user.last_name = (self.cleaned_data.get("last_name") or "").strip()
        user.set_password(self.cleaned_data["password1"])

        if commit:
            user.save()

            allowed = AllowedEmail.objects.get(email__iexact=user.email)

            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.middle_name = (self.cleaned_data.get("middle_name") or "").strip()
            assigned_role = (allowed.allowed_type or "").strip().lower()
            profile.supervisor_type = ""
            if assigned_role == "student":
                selected_college = self.cleaned_data.get("college")
                selected_department = self.cleaned_data.get("department")
                selected_course = self.cleaned_data.get("course")
                profile.student_id = (self.cleaned_data.get("student_id") or "").strip()
                profile.college = selected_college
                profile.department = selected_department
                profile.course = selected_course
            elif assigned_role == "teacher":
                profile.student_id = None
                selected_college = self.cleaned_data.get("college")
                selected_department = self.cleaned_data.get("department")
                selected_course = self.cleaned_data.get("course")
                profile.college = selected_college
                profile.department = selected_department
                profile.course = selected_course
            elif assigned_role in {"admin", "supervisor"}:
                profile.student_id = None
                selected_college = self.cleaned_data.get("college")
                selected_department = self.cleaned_data.get("department")
                selected_course = self.cleaned_data.get("course")
                profile.college = selected_college
                profile.department = selected_department
                profile.course = selected_course
                if assigned_role == "supervisor":
                    profile.supervisor_type = "chairperson"
            else:
                profile.student_id = None
                profile.college = None
                profile.department = None
                profile.course = None
                profile.supervisor_type = ""
            profile.save()
            set_user_roles(
                user,
                [assigned_role],
                supervisor_type=profile.supervisor_type,
            )

            allowed.is_registered = True
            allowed.save()

        return user
