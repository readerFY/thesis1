import csv
import html
import io
import os
import random
import textwrap
from datetime import datetime
from functools import wraps
from urllib.parse import parse_qs, urlencode, urlparse

import re

from django.conf import settings
from django.contrib import messages
from django.contrib.messages import get_messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.views import LoginView
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Q
from django.db.models.deletion import ProtectedError
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone

try:
    from PIL import Image
except Exception:  # pragma: no cover - export still has text-only fallback.
    Image = None

from .questionnaire_defaults import (
    DEFAULT_STUDENT_SET_QUESTIONS,
    DEFAULT_SUPERVISOR_SEF_QUESTIONS,
    STUDENT_SET_SECTIONS,
)
from .sentiment import configured_sentiment_backend_name, predict_sentiment, sentiment_backend_name
from .forms import (
    AcademicCurriculumForm,
    AcademicCollegeForm,
    AcademicCourseForm,
    AcademicDepartmentForm,
    AllowedEmailAdminEditForm,
    AllowedEmailForm,
    AllowedEmailUploadForm,
    CourseOfferingForm,
    EvaluationPeriodForm,
    FacultyDevelopmentPlanForm,
    FacultyWorkloadUploadForm,
    FeedbackForm,
    QuestionnaireQuestionForm,
    SignUpForm,
    StudentEnrollmentUploadForm,
    SubjectCatalogForm,
    SubjectCatalogUploadForm,
    UserProfileUpdateForm,
)
from .models import (
    AcademicCurriculum,
    AcademicCollege,
    AcademicCourse,
    AcademicDepartment,
    AcademicSubject,
    AcademicYear,
    AllowedEmail,
    CourseOffering,
    EvaluationCode,
    EvaluationPeriod,
    EvaluationPeriodCurriculum,
    EvaluationReportApproval,
    EvaluationReportRelease,
    FacultyDevelopmentPlan,
    Feedback,
    normalize_role_name,
    QuestionnaireQuestion,
    QuestionnaireResponse,
    UserRole,
    StudentEnrollment,
    UserProfile,
    primary_role_for_user,
    role_label,
    role_names_for_user,
    set_user_roles,
    user_has_role,
)
from .report_docx_exports import build_annex_docx_context, render_annex_docx


# Temporary toggle: keep this False while keyword/aspect extraction is disabled.
ENABLE_ASPECT_EXTRACTION = False
# Kept for compatibility with older helper signatures; the active model is binary.
SENTIMENT_MIXED_CONFIDENCE_THRESHOLD = 0.65
SENTIMENT_PENDING_LABEL = "pending"
DEFAULT_PAGE_SIZE = 20
PLACEHOLDER_COMMENT_TEXTS = {"no additional comments.", "none", "n/a", "na"}


def _pending_sentiment_filter():
    return Q(predicted_label__isnull=True) | Q(predicted_label__exact="") | Q(predicted_label__iexact=SENTIMENT_PENDING_LABEL)


def _analyzed_sentiment_filter():
    return Q(predicted_label__iexact="positive") | Q(predicted_label__iexact="negative")


def _normalize_comment_text(value):
    return " ".join((value or "").split())


def _is_placeholder_comment(value):
    return _normalize_comment_text(value).lower() in PLACEHOLDER_COMMENT_TEXTS


def _paginate(request, rows, per_page=DEFAULT_PAGE_SIZE, page_param="page"):
    paginator = Paginator(rows, per_page)
    page_obj = paginator.get_page(request.GET.get(page_param))
    pagination_params = request.GET.copy()
    pagination_params.pop(page_param, None)
    if page_param != "page":
        pagination_params.pop("page", None)
    return {
        "rows": list(page_obj.object_list),
        "page_obj": page_obj,
        "paginator": paginator,
        "pagination_query": pagination_params.urlencode(),
        "pagination_page_param": page_param,
        "total_rows": paginator.count,
    }


def _prefixed_pagination_context(pagination, prefix):
    return {
        f"{prefix}_page_obj": pagination["page_obj"],
        f"{prefix}_paginator": pagination["paginator"],
        f"{prefix}_pagination_query": pagination["pagination_query"],
        f"{prefix}_pagination_page_param": pagination["pagination_page_param"],
        f"{prefix}_total_rows": pagination["total_rows"],
    }


def role_of(user):
    if not getattr(user, "is_authenticated", False):
        return "student"

    existing_roles = role_names_for_user(user)
    if not existing_roles:
        default_role = "superadmin" if user.is_superuser else "admin" if user.is_staff else "student"
        set_user_roles(user, [default_role])
    return primary_role_for_user(user)


def _logout_expired_session(request):
    queued_messages = get_messages(request)
    for _message in queued_messages:
        pass
    queued_messages.used = True
    logout(request)
    messages.warning(request, "Your session has expired. Please log in again.")
    return redirect("login")


def role_required(*allowed_roles):
    allowed_role_names = {normalize_role_name(role_name) for role_name in allowed_roles if role_name}

    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect("login")

            primary_role = role_of(request.user)
            has_allowed_role = primary_role in allowed_role_names or any(
                user_has_role(request.user, role_name)
                for role_name in allowed_role_names
            )
            if not has_allowed_role:
                return _logout_expired_session(request)
            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator


def access_required(check_func):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect("login")
            if not check_func(request.user):
                return _logout_expired_session(request)
            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator


class RoleAwareLoginView(LoginView):
    template_name = "registration/login.html"
    redirect_authenticated_user = True

    def get_success_url(self):
        redirect_to = self.get_redirect_url()
        if redirect_to:
            return redirect_to
        return reverse("home")


def _base_template_for_role(role):
    mapping = {
        "student": "student/base_student.html",
        "teacher": "teacher/base_teacher.html",
        "supervisor": "supervisor/base_supervisor.html",
        "admin": "admin/base_admin.html",
        "superadmin": "superadmin/base_superadmin.html",
    }
    return mapping.get(role, "student/base_student.html")


def _profile_role_display(user, preferred_role=None):
    assigned_roles = role_names_for_user(user)
    ordered_roles = []

    preferred = (preferred_role or "").strip().lower()
    if preferred and preferred in assigned_roles:
        ordered_roles.append(preferred)

    for role_name in ("superadmin", "admin", "supervisor", "teacher", "student"):
        if role_name in assigned_roles and role_name not in ordered_roles:
            ordered_roles.append(role_name)

    if not ordered_roles:
        ordered_roles.append(primary_role_for_user(user))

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

    labels = []
    for role_name in ordered_roles:
        label = role_label(role_name)
        if role_name == "supervisor" and supervisor_type:
            label = f"{label} ({supervisor_type_label})"
        labels.append(label)
    return " | ".join(labels)


def _person_display_name(user):
    if not user:
        return ""
    full_name = (user.get_full_name() or "").strip()
    return full_name or (user.username or "").strip()


def _form_error_summary(form, limit=4):
    errors = []
    for field_errors in form.errors.values():
        errors.extend(str(error) for error in field_errors)
    return " | ".join(errors[:limit]) if errors else "Please check the form values."


def _is_admin_role(user):
    return role_of(user) in {"admin", "superadmin"}


def _is_superadmin_role(user):
    return role_of(user) == "superadmin"


def _is_secretary_role(user):
    return role_of(user) == "admin"


def _allowed_email_role_choices_for_actor(user):
    actor_role = role_of(user)
    if actor_role == "superadmin":
        return list(AllowedEmail.ROLE_CHOICES)
    return [choice for choice in AllowedEmail.ROLE_CHOICES if choice[0] not in {"admin", "superadmin"}]


def _allowed_email_role_values_for_actor(user):
    return {value for value, _ in _allowed_email_role_choices_for_actor(user)}


def _admin_actor_college(user):
    if role_of(user) != "admin":
        return None
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile.college


def _teacher_assignment_option_label(teacher):
    name = teacher.get_full_name() or teacher.username
    college = getattr(getattr(teacher, "userprofile", None), "college", None)
    college_name = (getattr(college, "name", "") or "").strip() or "No college assigned"
    return f"{name} ({teacher.username}) - {college_name}"


def _teacher_home_college_label(teacher):
    college = getattr(getattr(teacher, "userprofile", None), "college", None)
    return (getattr(college, "name", "") or "").strip() or "instructor's home college"


def _offering_belongs_to_college(offering, college):
    if college is None:
        return True
    if not offering or not getattr(offering, "course_id", None):
        return False
    course = getattr(offering, "course", None)
    if course is None or not getattr(course, "department_id", None):
        return False
    department = getattr(course, "department", None)
    if department is None:
        return False
    return department.college_id == college.id


def _year_level_sort_value(year_label):
    normalized = (year_label or "").strip().lower()
    match = re.search(r"\d+", normalized)
    if match:
        return (0, int(match.group()), normalized)
    if not normalized:
        return (2, 999, "")
    return (1, 999, normalized)


def _semester_sort_value(semester_label):
    normalized = (semester_label or "").strip().lower()
    if normalized in {"1", "1st", "first", "first semester"}:
        return (0, 1, normalized)
    if normalized in {"2", "2nd", "second", "second semester"}:
        return (0, 2, normalized)
    if normalized == "summer":
        return (0, 3, normalized)
    if not normalized:
        return (2, 999, "")
    return (1, 999, normalized)


def _academic_year_sort_value(year_label):
    normalized = (year_label or "").strip()
    year_numbers = [int(value) for value in re.findall(r"\d{4}", normalized)]
    if year_numbers:
        start_year = year_numbers[0]
        end_year = year_numbers[1] if len(year_numbers) > 1 else start_year
        return (1, start_year, end_year, normalized.lower())
    return (0, 0, 0, normalized.lower())


def _semester_filter_sort_value(semester_label):
    normalized = (semester_label or "").strip().lower()
    if normalized in {"2", "2nd", "second", "second semester"}:
        return (0, 0, normalized)
    if normalized in {"1", "1st", "first", "first semester"}:
        return (0, 1, normalized)
    if normalized in {"summer"}:
        return (0, 2, normalized)
    if not normalized:
        return (2, 0, "")
    return (1, 0, normalized)


def _period_semester_rank(semester_label):
    normalized = (semester_label or "").strip().lower()
    if normalized in {"2", "2nd", "second", "second semester"}:
        return 3
    if normalized in {"1", "1st", "first", "first semester"}:
        return 2
    if normalized in {"summer"}:
        return 1
    return 0


def _period_sort_value(period):
    return (
        _academic_year_sort_value(getattr(period, "academic_year", "")),
        _period_semester_rank(getattr(period, "semester", "")),
        getattr(period, "start_date", None) or datetime.min.date(),
        getattr(period, "id", 0) or 0,
    )


def _sort_periods(periods):
    return sorted(list(periods), key=_period_sort_value, reverse=True)


def _admin_template_for_request(request, template_name):
    role = role_of(request.user)
    if role == "superadmin":
        if template_name == "admin_dashboard.html":
            template_name = "superadmin_dashboard.html"
        return f"superadmin/{template_name}"
    return f"admin/{template_name}"


def _redirect_to_next_or_default(request, default_name):
    next_url = request.GET.get("next")
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(default_name)


def _supervisor_type(profile):
    user = getattr(profile, "user", None)
    if user:
        supervisor_assignment = (
            UserRole.objects.filter(
                user=user,
                role__role_name="supervisor",
            )
            .select_related("role")
            .first()
        )
        raw_value = (getattr(supervisor_assignment, "supervisor_type", "") or "").strip().lower()
        if raw_value in {"chairperson", "dean"}:
            return raw_value
    raw_value = (getattr(profile, "supervisor_type", "") or "").strip().lower()
    if raw_value in {"chairperson", "dean"}:
        return raw_value
    return "chairperson"


DEAN_VIEWED_REPORTS_SESSION_KEY = "dean_viewed_report_keys"


def _dean_report_view_key(period_id, teacher_id):
    return f"{int(period_id)}:{int(teacher_id)}"


def _dean_viewed_report_keys(request):
    raw_value = request.session.get(DEAN_VIEWED_REPORTS_SESSION_KEY, [])
    if not isinstance(raw_value, list):
        return set()
    return {str(item) for item in raw_value if isinstance(item, str)}


def _mark_dean_report_viewed(request, period_id, teacher_id):
    key = _dean_report_view_key(period_id, teacher_id)
    viewed_keys = _dean_viewed_report_keys(request)
    if key in viewed_keys:
        return
    viewed_keys.add(key)
    request.session[DEAN_VIEWED_REPORTS_SESSION_KEY] = sorted(viewed_keys)
    request.session.modified = True


def _scope_label(profile):
    scope_parts = []
    college_name = (getattr(profile.college, "name", "") or "").strip() if profile.college else ""
    department_name = (getattr(profile.department, "name", "") or "").strip() if profile.department else ""
    course_name = (getattr(profile.course, "name", "") or "").strip() if profile.course else ""
    if college_name:
        scope_parts.append(f"College: {college_name}")
    if department_name:
        scope_parts.append(f"Department: {department_name}")
    if course_name:
        scope_parts.append(f"Course: {course_name}")
    return " | ".join(scope_parts), bool(scope_parts)


def _apply_user_scope(users_qs, profile):
    if profile.college_id:
        users_qs = users_qs.filter(userprofile__college_id=profile.college_id)
    if profile.department_id:
        users_qs = users_qs.filter(userprofile__department_id=profile.department_id)
    if profile.course_id:
        users_qs = users_qs.filter(userprofile__course_id=profile.course_id)
    return users_qs


def _teaching_user_ids_for_period(period):
    offerings = _filter_offerings_to_period_term(CourseOffering.objects.all(), period)
    return offerings.values_list("teacher_id", flat=True).distinct()


def _dean_approvable_teachers(dean_user, period):
    profile, _ = UserProfile.objects.get_or_create(user=dean_user)
    if _supervisor_type(profile) != "dean":
        return User.objects.none()

    teaching_user_ids = _teaching_user_ids_for_period(period)
    teachers = (
        User.objects.filter(id__in=teaching_user_ids)
        .exclude(id=dean_user.id)
        .select_related("userprofile")
        .distinct()
    )
    teachers = _apply_user_scope(teachers, profile)
    return teachers.order_by("last_name", "first_name", "username")


def _chairperson_development_plan_teachers(chairperson_user, period):
    profile, _ = UserProfile.objects.get_or_create(user=chairperson_user)
    if _supervisor_type(profile) != "chairperson":
        return User.objects.none()

    teaching_user_ids = _teaching_user_ids_for_period(period)
    teachers = (
        User.objects.filter(
            Q(role_assignments__role__role_name="teacher")
            | Q(role_assignments__role__role_name="supervisor"),
            id__in=teaching_user_ids,
        )
        .exclude(id=chairperson_user.id)
        .select_related("userprofile")
        .distinct()
    )
    teachers = _apply_user_scope(teachers, profile)
    return teachers.order_by("last_name", "first_name", "username")


def _deans_for_teacher(teacher):
    teacher_profile, _ = UserProfile.objects.get_or_create(
        user=teacher,
    )
    if not teacher_profile.college_id:
        return User.objects.none()

    dean_qs = (
        User.objects.filter(
            role_assignments__role__role_name="supervisor",
            role_assignments__supervisor_type="dean",
        )
        .exclude(id=teacher.id)
        .select_related("userprofile")
        .distinct()
    )
    dean_qs = dean_qs.filter(
        Q(userprofile__college__isnull=True) | Q(userprofile__college_id=teacher_profile.college_id)
    )
    if teacher_profile.department_id:
        dean_qs = dean_qs.filter(
            Q(userprofile__department__isnull=True) | Q(userprofile__department_id=teacher_profile.department_id)
        )
    if teacher_profile.course_id:
        dean_qs = dean_qs.filter(
            Q(userprofile__course__isnull=True) | Q(userprofile__course_id=teacher_profile.course_id)
        )
    return dean_qs


def _teacher_requires_dean_approval(teacher, period=None, teaching_user_ids=None):
    if period:
        if teaching_user_ids is None:
            teaching_user_ids = set(_teaching_user_ids_for_period(period))
        if teacher.id not in teaching_user_ids:
            return False

    if not period and teacher.id not in set(CourseOffering.objects.values_list("teacher_id", flat=True).distinct()):
        return False
    return _deans_for_teacher(teacher).exists()


def _supervisor_assigned_teachers(supervisor_user, period=None):
    profile, _ = UserProfile.objects.get_or_create(
        user=supervisor_user,
    )
    supervisor_type = _supervisor_type(profile)
    teaching_user_ids = _teaching_user_ids_for_period(period)

    users_qs = (
        User.objects.exclude(id=supervisor_user.id)
        .select_related("userprofile")
        .distinct()
    )

    if supervisor_type == "dean":
        users_qs = _apply_user_scope(users_qs, profile)
        teachers = users_qs.filter(
            role_assignments__role__role_name="supervisor",
            role_assignments__supervisor_type="chairperson",
            id__in=teaching_user_ids,
        )
    else:
        scoped_offerings = _filter_offerings_to_period_term(CourseOffering.objects.all(), period)
        if profile.course_id:
            scoped_offerings = scoped_offerings.filter(course_id=profile.course_id)
        elif profile.department_id:
            scoped_offerings = scoped_offerings.filter(course__department_id=profile.department_id)
        elif profile.college_id:
            scoped_offerings = scoped_offerings.filter(course__department__college_id=profile.college_id)
        else:
            scoped_offerings = scoped_offerings.none()
        scoped_teacher_ids = scoped_offerings.values_list("teacher_id", flat=True).distinct()
        teachers = users_qs.filter(
            Q(role_assignments__role__role_name="teacher")
            | Q(
                role_assignments__role__role_name="supervisor",
                role_assignments__supervisor_type="dean",
                id__in=teaching_user_ids,
            )
        ).filter(
            id__in=teaching_user_ids,
        ).filter(
            Q(id__in=scoped_teacher_ids)
        )

    teachers = teachers.order_by("last_name", "first_name", "username")
    scope_label, is_scoped = _scope_label(profile)
    if not scope_label:
        scope_label = "All faculty (no scope assigned yet)"
    scope_label = f"Type: {supervisor_type.title()} | {scope_label}"

    return teachers, scope_label, is_scoped, supervisor_type


def _can_access_teacher_panel(user):
    if user_has_role(user, "teacher"):
        return True
    return CourseOffering.objects.filter(teacher=user).exists()


def _filter_offerings_to_period_term(offerings_qs, period):
    if not period:
        return offerings_qs

    period_semester = (getattr(period, "semester", "") or "").strip()
    period_academic_year = (getattr(period, "academic_year", "") or "").strip()

    if period_semester:
        offerings_qs = offerings_qs.filter(semester_ref__semester_name=period_semester)
    if period_academic_year:
        offerings_qs = offerings_qs.filter(academic_year_ref__ay_name=period_academic_year)
    return offerings_qs


def _subject_semester_q(semester_label):
    normalized = (semester_label or "").strip().lower()
    if normalized in {"1", "1st", "first", "first semester"}:
        return (
            Q(semester__iexact="1")
            | Q(semester__iexact="1st")
            | Q(semester__iexact="first")
            | Q(semester__iexact="first semester")
        )
    if normalized in {"2", "2nd", "second", "second semester"}:
        return (
            Q(semester__iexact="2")
            | Q(semester__iexact="2nd")
            | Q(semester__iexact="second")
            | Q(semester__iexact="second semester")
        )
    if normalized == "summer":
        return Q(semester__iexact="summer")
    return Q()


def _filter_offerings_to_actor_college(offerings_qs, actor_college):
    if actor_college is None:
        return offerings_qs
    return offerings_qs.filter(course__department__college=actor_college)


def _course_for_offering(offering):
    return getattr(offering, "course", None)


def _supervisor_evaluation_course_for_teacher(supervisor_user, teacher, period):
    profile, _ = UserProfile.objects.get_or_create(user=supervisor_user)
    if profile.course_id:
        return profile.course

    scoped_offerings = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=teacher),
        period,
    )
    if profile.department_id:
        scoped_offerings = scoped_offerings.filter(course__department_id=profile.department_id)
    elif profile.college_id:
        scoped_offerings = scoped_offerings.filter(course__department__college_id=profile.college_id)
    else:
        return None

    course_ids = list(
        scoped_offerings.exclude(course_id__isnull=True)
        .values_list("course_id", flat=True)
        .distinct()[:2]
    )
    if len(course_ids) != 1:
        return None
    return AcademicCourse.objects.filter(id=course_ids[0]).first()


def _faculty_report_offerings_qs(period=None, actor_college=None):
    return _filter_offerings_to_actor_college(
        _filter_offerings_to_period_term(CourseOffering.objects.all(), period),
        actor_college,
    )


def _faculty_report_teachers_qs(period=None, actor_college=None):
    scoped_offerings = _faculty_report_offerings_qs(period=period, actor_college=actor_college)
    teaching_user_ids = scoped_offerings.values_list("teacher_id", flat=True).distinct()
    teachers_qs = User.objects.filter(
        Q(role_assignments__role__role_name="teacher") | Q(id__in=teaching_user_ids),
    )
    if actor_college:
        teachers_qs = teachers_qs.filter(userprofile__college=actor_college)
    return teachers_qs.distinct()


def _offering_course_ids_for_teacher(teacher, period):
    if not teacher or not period:
        return set()
    return set(
        _filter_offerings_to_period_term(
            CourseOffering.objects.filter(teacher=teacher),
            period,
        )
        .exclude(course_id__isnull=True)
        .values_list("course_id", flat=True)
        .distinct()
    )


def _feedback_evaluation_course_id(feedback):
    if getattr(feedback, "evaluation_course_id", None):
        return feedback.evaluation_course_id
    if getattr(feedback, "offering_id", None):
        course_id = getattr(feedback.offering, "course_id", None)
        if course_id:
            return course_id
    evaluator_profile = getattr(getattr(feedback, "student", None), "userprofile", None)
    return getattr(evaluator_profile, "course_id", None)


def _submitted_supervisor_course_ids_for_teacher(teacher, period):
    if not teacher or not period:
        return set()
    course_ids = set()
    feedback_qs = (
        Feedback.objects.filter(
            teacher=teacher,
            period=period,
            evaluator_role="supervisor",
            computed_rating__gt=0,
        )
        .select_related(
            "evaluation_course",
            "offering__course",
            "student__userprofile",
        )
    )
    for feedback in feedback_qs:
        course_id = _feedback_evaluation_course_id(feedback)
        if course_id:
            course_ids.add(course_id)
    return course_ids


def _teacher_supervisor_evaluation_status(teacher, period):
    required_ids = _offering_course_ids_for_teacher(teacher, period)
    submitted_ids = _submitted_supervisor_course_ids_for_teacher(teacher, period)
    missing_ids = required_ids - submitted_ids
    return {
        "required_course_ids": required_ids,
        "submitted_course_ids": submitted_ids,
        "missing_course_ids": missing_ids,
        "is_complete": bool(required_ids and not missing_ids),
    }


def _course_names_by_id(course_ids):
    if not course_ids:
        return {}
    return {
        course.id: str(course)
        for course in AcademicCourse.objects.filter(id__in=course_ids).select_related("department__college")
    }


def _sentiment_feedback_qs(period=None, actor_college=None, teacher=None):
    qs = Feedback.objects.all()
    if period:
        qs = qs.filter(period=period)
    if teacher:
        qs = qs.filter(teacher=teacher)
    if actor_college:
        qs = qs.filter(
            Q(evaluation_course__department__college=actor_college)
            | Q(offering__course__department__college=actor_college)
            | Q(offering__isnull=True, teacher__userprofile__college=actor_college)
        )
    return qs


def _sentiment_analysis_counts(period=None, actor_college=None, teacher=None):
    qs = _sentiment_feedback_qs(period=period, actor_college=actor_college, teacher=teacher)
    total = qs.count()
    pending = qs.filter(_pending_sentiment_filter()).count()
    analyzed = qs.filter(_analyzed_sentiment_filter()).count()
    return {
        "total": total,
        "pending": pending,
        "analyzed": analyzed,
        "is_complete": bool(total and pending == 0),
    }


def _teacher_sentiment_analysis_complete(teacher, period, actor_college=None):
    return _sentiment_analysis_counts(period=period, actor_college=actor_college, teacher=teacher)["is_complete"]


def _teacher_has_supervisor_evaluation(teacher, period):
    return _teacher_supervisor_evaluation_status(teacher, period)["is_complete"]


def _development_plan_for_teacher(teacher, period):
    if not teacher or not period:
        return None
    return (
        FacultyDevelopmentPlan.objects.filter(
            teacher=teacher,
            period=period,
        )
        .select_related("chairperson")
        .first()
    )


def _teacher_has_submitted_development_plan(teacher, period):
    plan = _development_plan_for_teacher(teacher, period)
    return bool(plan and plan.status == "submitted")


def _development_plan_rows_for_chairperson(chairperson_user, period):
    if not period:
        return []

    development_plan_teachers = list(_chairperson_development_plan_teachers(chairperson_user, period))
    development_plans_by_teacher = {
        plan.teacher_id: plan
        for plan in FacultyDevelopmentPlan.objects.filter(
            period=period,
            teacher__in=development_plan_teachers,
        ).select_related("chairperson")
    }

    rows = []
    for teacher in development_plan_teachers:
        profile = getattr(teacher, "userprofile", None)
        development_plan = development_plans_by_teacher.get(teacher.id)
        is_collection_complete = _teacher_evaluation_collection_complete(teacher, period)
        has_supervisor_evaluation = _teacher_has_supervisor_evaluation(teacher, period)
        is_sentiment_analyzed = _teacher_sentiment_analysis_complete(teacher, period)
        is_set_ready = _teacher_set_ready_for_report(teacher, period)
        is_submitted = bool(development_plan and development_plan.status == "submitted")
        can_create = bool(
            is_set_ready
            and has_supervisor_evaluation
            and is_sentiment_analyzed
        )
        if not is_sentiment_analyzed:
            status_note = "Waiting for the secretary to run sentiment analysis."
        elif not has_supervisor_evaluation:
            status_note = "Waiting for all required chairperson SEF evaluations."
        elif is_submitted:
            status_note = "The faculty evaluation and development plan has been submitted."
        else:
            status_note = "Ready for faculty evaluation and development plan."
        rows.append(
            {
                "teacher": teacher,
                "development_plan": development_plan,
                "is_collection_complete": is_collection_complete,
                "is_set_ready": is_set_ready,
                "has_supervisor_evaluation": has_supervisor_evaluation,
                "is_sentiment_analyzed": is_sentiment_analyzed,
                "is_submitted": is_submitted,
                "can_create": can_create,
                "status_note": status_note,
                "college": (getattr(getattr(profile, "college", None), "name", "") or "").strip(),
                "department": (getattr(getattr(profile, "department", None), "name", "") or "").strip(),
                "course": (getattr(getattr(profile, "course", None), "name", "") or "").strip(),
            }
        )
    return rows


def _teacher_evaluation_collection_complete(teacher, period):
    if not teacher or not period:
        return False

    offerings_qs = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=teacher),
        period,
    )
    offering_ids = list(offerings_qs.values_list("id", flat=True))
    if not offering_ids:
        return False

    stats = StudentEnrollment.objects.filter(
        period=period,
        offering_id__in=offering_ids,
    ).aggregate(
        total=Count("id"),
        pending=Count("id", filter=Q(is_submitted=False)),
    )
    return bool(int(stats.get("total") or 0) and int(stats.get("pending") or 0) == 0)


def _teacher_set_ready_for_report(teacher, period, actor_college=None):
    if _teacher_evaluation_collection_complete(teacher, period):
        return True
    return _teacher_sentiment_analysis_complete(teacher, period, actor_college=actor_college)


def _secretary_can_access_report_output(teacher, period, teaching_user_ids=None, actor_college=None):
    if not period or not teacher:
        return False
    if not _teacher_sentiment_analysis_complete(teacher, period, actor_college=actor_college):
        return False
    if not _teacher_has_supervisor_evaluation(teacher, period):
        return False
    if not _teacher_has_submitted_development_plan(teacher, period):
        return False
    if not _teacher_requires_dean_approval(teacher, period=period, teaching_user_ids=teaching_user_ids):
        return True
    return EvaluationReportApproval.objects.filter(
        teacher=teacher,
        period=period,
        status="approved",
    ).exists()


def _invalidate_finalized_report_for_new_feedback(teacher, period):
    if not teacher or not period:
        return {"approvals": 0, "releases": 0}

    # New feedback changes teacher-period report totals; stale approvals/releases
    # must be cleared so analysis, dean approval, and sending happen again.
    deleted_releases, _ = EvaluationReportRelease.objects.filter(
        teacher=teacher,
        period=period,
    ).delete()
    deleted_approvals, _ = EvaluationReportApproval.objects.filter(
        teacher=teacher,
        period=period,
    ).delete()
    return {
        "approvals": deleted_approvals,
        "releases": deleted_releases,
    }


def _release_evaluation_report(teacher, period, sent_by):
    release, created = EvaluationReportRelease.objects.get_or_create(
        teacher=teacher,
        period=period,
        defaults={
            "sent_by": sent_by,
            "sent_at": timezone.now(),
        },
    )
    if not created:
        release.sent_by = sent_by
        release.sent_at = timezone.now()
        release.save(update_fields=["sent_by", "sent_at"])
    return release, created


def _build_subject_progress_rows(
    period,
    actor_college=None,
    q="",
    teacher_id="",
    year_level="",
    section="",
    status="all",
    course_id="",
    evaluation_type="all",
):
    if not period:
        return []

    offerings_qs = (
        _faculty_report_offerings_qs(period=period, actor_college=actor_college)
        .select_related("teacher", "subject", "course", "academic_year_ref", "semester_ref")
        .order_by("subject__subject_code", "year_level", "section", "teacher__last_name", "teacher__first_name", "id")
    )

    q = (q or "").strip()
    if q:
        name_filter = (
            Q(subject__subject_code__icontains=q)
            | Q(subject__subject_title__icontains=q)
            | Q(course__name__icontains=q)
            | Q(course__code__icontains=q)
            | Q(teacher__username__icontains=q)
            | Q(teacher__first_name__icontains=q)
            | Q(teacher__last_name__icontains=q)
            | Q(section__icontains=q)
            | Q(year_level__icontains=q)
        )
        for token in q.split():
            name_filter |= Q(teacher__first_name__icontains=token) | Q(teacher__last_name__icontains=token)
        offerings_qs = offerings_qs.filter(name_filter)
    if teacher_id and str(teacher_id).isdigit():
        offerings_qs = offerings_qs.filter(teacher_id=int(teacher_id))
    if course_id and str(course_id).isdigit():
        offerings_qs = offerings_qs.filter(course_id=int(course_id))
    if year_level:
        offerings_qs = offerings_qs.filter(year_level__iexact=year_level)
    if section:
        offerings_qs = offerings_qs.filter(section__iexact=section)

    offerings = list(offerings_qs)
    if not offerings:
        return []

    offering_ids = [offering.id for offering in offerings]
    enrollment_stats = {
        row["offering_id"]: row
        for row in (
            StudentEnrollment.objects.filter(period=period, offering_id__in=offering_ids)
            .values("offering_id")
            .annotate(
                total=Count("id"),
                submitted=Count("id", filter=Q(is_submitted=True)),
            )
        )
    }
    feedback_stats = {
        row["offering_id"]: row
        for row in (
            Feedback.objects.filter(
                period=period,
                offering_id__in=offering_ids,
                evaluator_role="student",
            )
            .values("offering_id")
            .annotate(
                total=Count("id"),
                pending=Count("id", filter=_pending_sentiment_filter()),
                analyzed=Count("id", filter=_analyzed_sentiment_filter()),
            )
        )
    }
    pending_enrollments_by_offering = {}
    for enrollment in (
        StudentEnrollment.objects.filter(
            period=period,
            offering_id__in=offering_ids,
            is_submitted=False,
        )
        .select_related("student", "student__userprofile")
        .order_by("student__last_name", "student__first_name", "student__username")
    ):
        profile = getattr(enrollment.student, "userprofile", None)
        pending_enrollments_by_offering.setdefault(enrollment.offering_id, []).append(
            {
                "identifier": getattr(profile, "student_id", "") or enrollment.student.username,
                "name": _person_display_name(enrollment.student),
            }
        )
    teacher_ids = {offering.teacher_id for offering in offerings if offering.teacher_id}
    teacher_analysis_stats = {
        row["teacher_id"]: row
        for row in (
            _sentiment_feedback_qs(period=period, actor_college=actor_college)
            .filter(teacher_id__in=teacher_ids)
            .values("teacher_id")
            .annotate(
                total=Count("id"),
                pending=Count("id", filter=_pending_sentiment_filter()),
            )
        )
    }
    valid_statuses = {
        "collecting",
        "ready",
        "ready_sef",
        "analyzed",
        "waiting_sef",
        "waiting_plan",
        "waiting_dean",
        "ready_send",
        "sent",
    }
    status = status if status in valid_statuses else "all"
    valid_types = {"all", "set", "sef"}
    evaluation_type = evaluation_type if evaluation_type in valid_types else "all"

    rows = []
    if evaluation_type in {"all", "set"}:
        for offering in offerings:
            enrollment = enrollment_stats.get(offering.id, {})
            feedback = feedback_stats.get(offering.id, {})
            total = int(enrollment.get("total") or 0)
            submitted = int(enrollment.get("submitted") or 0)
            pending_students = max(total - submitted, 0)
            percentage = round((submitted / total) * 100, 2) if total else 0.0
            feedback_total = int(feedback.get("total") or 0)
            pending_analysis = int(feedback.get("pending") or 0)
            analyzed = int(feedback.get("analyzed") or 0)
            is_complete = bool(total and pending_students == 0)
            is_analyzed = bool(feedback_total and pending_analysis == 0)
            can_analyze_subject = bool(feedback_total and pending_analysis > 0)
            requires_incomplete_confirmation = bool(period.is_open and can_analyze_subject and not is_complete)
            release = EvaluationReportRelease.objects.filter(
                teacher=offering.teacher,
                period=period,
            ).exists()

            if release:
                row_status = "sent"
                status_label = "Sent"
            elif is_analyzed:
                row_status = "analyzed"
                status_label = "Analyzed"
            elif can_analyze_subject and (is_complete or not period.is_open):
                row_status = "ready"
                status_label = "Ready to Analyze"
            else:
                row_status = "collecting"
                status_label = "Collecting"

            if status != "all" and row_status != status:
                continue
            pending_details = pending_enrollments_by_offering.get(offering.id, [])

            rows.append(
                {
                    "row_type": "SET",
                    "row_type_key": "set",
                    "offering": offering,
                    "teacher": offering.teacher,
                    "subject_code": offering.course_code,
                    "subject_title": offering.course_name,
                    "scope_label": str(offering.course) if offering.course_id else "-",
                    "teacher_name": _person_display_name(offering.teacher),
                    "year_level": (offering.year_level or "").strip(),
                    "section": (offering.section or "").strip(),
                    "submitted": submitted,
                    "pending_students": pending_students,
                    "total": total,
                    "percentage": percentage,
                    "completion_label": f"{submitted} / {total} submitted",
                    "pending_details_title": f"Pending Student Submissions - {offering.course_code}",
                    "pending_details_empty": "No pending student submissions for this class.",
                    "pending_details_columns": ("Student ID", "Name"),
                    "pending_details": pending_details,
                    "feedback_total": feedback_total,
                    "analyzed": analyzed,
                    "pending_analysis": pending_analysis,
                    "can_analyze": can_analyze_subject,
                    "requires_incomplete_confirmation": requires_incomplete_confirmation,
                    "analysis_target": "subject",
                    "status": row_status,
                    "status_label": status_label,
                }
            )

    if evaluation_type in {"all", "sef"}:
        offerings_by_teacher = {}
        for offering in offerings:
            if offering.teacher_id and offering.course_id:
                offerings_by_teacher.setdefault(offering.teacher_id, {})[offering.course_id] = offering

        sef_feedback_stats = {
            (row["teacher_id"], row["evaluation_course_id"]): row
            for row in (
                _sentiment_feedback_qs(period=period, actor_college=actor_college)
                .filter(teacher_id__in=teacher_ids, evaluator_role="supervisor")
                .values("teacher_id", "evaluation_course_id")
                .annotate(
                    total=Count("id"),
                    pending=Count("id", filter=_pending_sentiment_filter()),
                    analyzed=Count("id", filter=_analyzed_sentiment_filter()),
                )
            )
        }
        required_course_ids = {
            row_course_id
            for course_map in offerings_by_teacher.values()
            for row_course_id in course_map.keys()
        }
        course_names = _course_names_by_id(required_course_ids)
        chairpersons_by_course = {}
        for chairperson in (
            User.objects.filter(
                Q(role_assignments__role__role_name="supervisor", role_assignments__supervisor_type="chairperson")
                | Q(userprofile__supervisor_type="chairperson"),
                userprofile__course_id__in=required_course_ids,
            )
            .select_related("userprofile", "userprofile__course")
            .distinct()
            .order_by("last_name", "first_name", "username")
        ):
            profile = getattr(chairperson, "userprofile", None)
            if profile and profile.course_id:
                chairpersons_by_course.setdefault(profile.course_id, []).append(_person_display_name(chairperson))

        for row_teacher_id, course_map in offerings_by_teacher.items():
            sample_offering = next(iter(course_map.values()))
            teacher = sample_offering.teacher
            teacher_stats = teacher_analysis_stats.get(row_teacher_id, {})
            teacher_feedback_total = int(teacher_stats.get("total") or 0)
            teacher_pending_analysis = int(teacher_stats.get("pending") or 0)
            is_teacher_analyzed = bool(teacher_feedback_total and teacher_pending_analysis == 0)
            required_ids_for_teacher = set(course_map.keys())
            sorted_required_ids = sorted(
                required_ids_for_teacher,
                key=lambda value: course_names.get(value, "").lower(),
            )
            submitted_ids = {
                row_course_id
                for row_course_id in required_ids_for_teacher
                if int(sef_feedback_stats.get((row_teacher_id, row_course_id), {}).get("total") or 0) > 0
            }
            missing_ids = required_ids_for_teacher - submitted_ids
            submitted_count = len(submitted_ids)
            required_count = len(required_ids_for_teacher)
            sef_total = sum(
                int(sef_feedback_stats.get((row_teacher_id, row_course_id), {}).get("total") or 0)
                for row_course_id in required_ids_for_teacher
            )
            sef_pending = sum(
                int(sef_feedback_stats.get((row_teacher_id, row_course_id), {}).get("pending") or 0)
                for row_course_id in required_ids_for_teacher
            )
            sef_analyzed = sum(
                int(sef_feedback_stats.get((row_teacher_id, row_course_id), {}).get("analyzed") or 0)
                for row_course_id in required_ids_for_teacher
            )
            has_supervisor_evaluation = submitted_count > 0
            all_supervisor_evaluations_submitted = bool(required_count and submitted_count >= required_count)
            is_sef_analyzed = bool(all_supervisor_evaluations_submitted and sef_pending == 0)
            can_analyze_sef = bool(sef_pending > 0)
            approval = EvaluationReportApproval.objects.filter(
                teacher=teacher,
                period=period,
                status="approved",
            ).exists()
            has_development_plan = _teacher_has_submitted_development_plan(teacher, period)
            release = EvaluationReportRelease.objects.filter(
                teacher=teacher,
                period=period,
            ).exists()

            if release:
                row_status = "sent"
                status_label = "Sent"
            elif is_teacher_analyzed and approval:
                row_status = "ready_send"
                status_label = "Ready to Send"
            elif is_teacher_analyzed and all_supervisor_evaluations_submitted:
                if has_development_plan:
                    row_status = "waiting_dean"
                    status_label = "Waiting for Dean"
                else:
                    row_status = "waiting_plan"
                    status_label = "Waiting for Development Plan"
            elif can_analyze_sef:
                row_status = "ready_sef"
                status_label = "Ready to Analyze SEF"
            elif is_sef_analyzed:
                row_status = "analyzed"
                status_label = "Analyzed"
            else:
                row_status = "waiting_sef"
                status_label = "Waiting for SEF"

            if status != "all" and row_status != status:
                continue
            pending_details = []
            for missing_id in sorted(
                missing_ids,
                key=lambda value: course_names.get(value, "").lower(),
            ):
                pending_details.append(
                    {
                        "identifier": course_names.get(missing_id, str(course_map[missing_id].course)),
                        "name": ", ".join(chairpersons_by_course.get(missing_id, [])) or "No chairperson assigned",
                    }
                )

            rows.append(
                {
                    "row_type": "SEF",
                    "row_type_key": "sef",
                    "offering": None,
                    "teacher": teacher,
                    "analysis_teacher": teacher,
                    "evaluation_course_id": "",
                    "subject_code": "Chairperson Evaluation",
                    "subject_title": ", ".join(
                        course_names.get(row_course_id, str(course_map[row_course_id].course))
                        for row_course_id in sorted_required_ids
                    ),
                    "scope_label": ", ".join(
                        course_names.get(row_course_id, str(course_map[row_course_id].course))
                        for row_course_id in sorted_required_ids
                    ),
                    "teacher_name": _person_display_name(teacher),
                    "year_level": "",
                    "section": "",
                    "submitted": submitted_count,
                    "pending_students": max(required_count - submitted_count, 0),
                    "total": required_count,
                    "percentage": round((submitted_count / required_count) * 100, 2) if required_count else 0.0,
                    "completion_label": f"{submitted_count} / {required_count} submitted",
                    "pending_details_title": f"Pending Chairperson Evaluations - {_person_display_name(teacher)}",
                    "pending_details_empty": "No pending chairperson evaluations for this instructor.",
                    "pending_details_columns": ("Scope", "Chairperson"),
                    "pending_details": pending_details,
                    "feedback_total": sef_total,
                    "analyzed": sef_analyzed,
                    "pending_analysis": sef_pending,
                    "can_analyze": can_analyze_sef,
                    "requires_incomplete_confirmation": False,
                    "analysis_target": "sef",
                    "status": row_status,
                    "status_label": status_label,
                }
            )

    return sorted(
        rows,
        key=lambda row: (
            row["teacher_name"].lower(),
            row["row_type_key"],
            row["subject_code"].lower(),
            row["subject_title"].lower(),
        ),
    )


def _teacher_code_overview(user, period=None, course_id="", year_level=""):
    if period is None:
        period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
    offerings_qs = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=user),
        period,
    )
    course_id = (course_id or "").strip()
    year_level = (year_level or "").strip()
    if course_id.isdigit():
        offerings_qs = offerings_qs.filter(course_id=int(course_id))
    if year_level:
        offerings_qs = offerings_qs.filter(year_level=year_level)
    offerings = list(
        offerings_qs.order_by(
            "subject__subject_code",
            "academic_year_ref__ay_name",
            "semester_ref__semester_name",
            "id",
        )
    )
    active_codes_by_offering = {}
    enrollment_stats_by_offering = {}
    enrolled_students_by_offering = {}
    feedback_stats_by_offering = {}

    if period and offerings:
        offering_ids = [offering.id for offering in offerings]
        active_codes = EvaluationCode.objects.filter(
            offering_id__in=offering_ids,
            period=period,
            is_active=True,
        )
        active_codes_by_offering = {code.offering_id: code for code in active_codes}
        enrollment_stats = (
            StudentEnrollment.objects.filter(
                offering_id__in=offering_ids,
                period=period,
            )
            .values("offering_id")
            .annotate(
                joined_students=Count("id"),
                submitted_students=Count("id", filter=Q(is_submitted=True)),
            )
        )
        enrollment_stats_by_offering = {row["offering_id"]: row for row in enrollment_stats}
        enrollments = (
            StudentEnrollment.objects.filter(
                offering_id__in=offering_ids,
                period=period,
            )
            .select_related("student", "student__userprofile")
            .order_by(
                "student__userprofile__student_id",
                "student__last_name",
                "student__first_name",
                "student__username",
            )
        )
        for enrollment in enrollments:
            enrolled_students_by_offering.setdefault(enrollment.offering_id, []).append(enrollment)
        feedback_stats = (
            Feedback.objects.filter(
                teacher=user,
                evaluator_role="student",
                period=period,
                offering_id__in=offering_ids,
                computed_rating__gt=0,
            )
            .values("offering_id")
            .annotate(
                avg_set_rating=Avg("computed_rating"),
                set_responses=Count("id"),
            )
        )
        feedback_stats_by_offering = {row["offering_id"]: row for row in feedback_stats}

    rows = []
    for offering in offerings:
        enrollment_stats = enrollment_stats_by_offering.get(offering.id) or {}
        feedback_stats = feedback_stats_by_offering.get(offering.id) or {}
        joined_students = int(enrollment_stats.get("joined_students") or 0)
        submitted_students = int(enrollment_stats.get("submitted_students") or 0)
        avg_set_rating = float(feedback_stats.get("avg_set_rating") or 0.0)
        set_responses = int(feedback_stats.get("set_responses") or 0)
        rows.append(
            {
                "offering": offering,
                "code": active_codes_by_offering.get(offering.id),
                "joined_students": joined_students,
                "submitted_students": submitted_students,
                "pending_students": max(joined_students - submitted_students, 0),
                "enrollments": enrolled_students_by_offering.get(offering.id, []),
                "avg_set_rating": avg_set_rating,
                "set_responses": set_responses,
            }
        )

    section_chart_rows = []
    for row in rows:
        offering = row["offering"]
        year_level = (getattr(offering, "year_level", "") or "").strip()
        section = (getattr(offering, "section", "") or "").strip()
        class_section = f"{year_level}{section}" if (year_level or section) else ""
        class_label = class_section or offering.get_semester_display() or "-"
        section_chart_rows.append(
            {
                "section_label": f"{offering.course_code} - {offering.course_name} ({class_label})",
                "joined_students": row["joined_students"],
                "submitted_students": row["submitted_students"],
                "pending_students": row["pending_students"],
                "avg_set_rating": row["avg_set_rating"],
                "set_responses": row["set_responses"],
            }
        )

    return {
        "rows": rows,
        "period": period,
        "total_offerings": len(offerings),
        "total_codes": len(active_codes_by_offering),
        "total_joined_students": sum(row["joined_students"] for row in rows),
        "total_submitted_students": sum(row["submitted_students"] for row in rows),
        "section_chart_rows": section_chart_rows,
        "section_chart_labels": [row["section_label"] for row in section_chart_rows],
        "section_chart_submitted": [row["submitted_students"] for row in section_chart_rows],
        "section_chart_joined": [row["joined_students"] for row in section_chart_rows],
        "class_rating_chart_labels": [row["section_label"] for row in section_chart_rows],
        "class_rating_chart_values": [round(row["avg_set_rating"], 2) for row in section_chart_rows],
        "class_rating_chart_responses": [row["set_responses"] for row in section_chart_rows],
    }


def _csv_row_value(row, *keys):
    for key in keys:
        value = (row.get(key) or "").strip()
        if value:
            return value
    return ""


def _student_import_period_for_request(request, teacher):
    available_periods = _teacher_available_periods(teacher)
    period_id = ((request.POST.get("period_id") or "").strip() or (request.GET.get("period") or "").strip())
    if period_id.isdigit():
        for period in available_periods:
            if period.id == int(period_id):
                return period
    selected_period, _, _ = _select_period_from_list(available_periods, request)
    return selected_period


def _teacher_faculty_ranking(period, teacher, chart_limit=8):
    if not period:
        return {
            "total_faculty": 0,
            "teacher_rank": None,
            "highest_rank_faculty": None,
            "chart_labels": [],
            "chart_values": [],
            "chart_ranks": [],
            "chart_highlights": [],
        }

    teaching_user_ids = CourseOffering.objects.values_list("teacher_id", flat=True)
    ranking_qs = (
        Feedback.objects.filter(
            evaluator_role="student",
            computed_rating__gt=0,
            period=period,
        )
        .filter(Q(teacher__role_assignments__role__role_name="teacher") | Q(teacher_id__in=teaching_user_ids))
    )
    ranking_rows = list(
        ranking_qs.values(
            "teacher_id",
            "teacher__username",
            "teacher__first_name",
            "teacher__last_name",
        )
        .annotate(avg_rating=Avg("computed_rating"), responses=Count("id"))
        .order_by("-avg_rating", "-responses", "teacher__last_name", "teacher__first_name", "teacher__username")
    )

    normalized_rows = []
    teacher_rank = None
    teacher_row = None
    for idx, row in enumerate(ranking_rows, start=1):
        first_name = (row.get("teacher__first_name") or "").strip()
        last_name = (row.get("teacher__last_name") or "").strip()
        full_name = f"{first_name} {last_name}".strip()
        teacher_id = row.get("teacher_id")
        display_name = full_name or row.get("teacher__username") or f"Instructor #{teacher_id}"
        avg_rating = round(float(row.get("avg_rating") or 0.0), 2)
        normalized = {
            "rank": idx,
            "teacher_id": teacher_id,
            "display_name": display_name,
            "avg_rating": avg_rating,
        }
        normalized_rows.append(normalized)

        if teacher_id == teacher.id:
            teacher_rank = idx
            teacher_row = normalized

    chart_rows = normalized_rows[:chart_limit]
    if teacher_row and teacher_rank and teacher_rank > chart_limit:
        chart_rows.append(teacher_row)

    chart_labels = []
    for row in chart_rows:
        suffix = " (You)" if row["teacher_id"] == teacher.id else ""
        chart_labels.append(f"#{row['rank']} {row['display_name']}{suffix}")

    return {
        "total_faculty": len(normalized_rows),
        "teacher_rank": teacher_rank,
        "highest_rank_faculty": normalized_rows[0] if normalized_rows else None,
        "chart_labels": chart_labels,
        "chart_values": [row["avg_rating"] for row in chart_rows],
        "chart_ranks": [row["rank"] for row in chart_rows],
        "chart_highlights": [row["teacher_id"] == teacher.id for row in chart_rows],
    }


def _group_questionnaire(questions):
    grouped = []
    seen = {}
    for question in questions:
        key = (question.section or "General", question.section_description or "")
        if key not in seen:
            seen[key] = {"section": key[0], "section_description": key[1], "items": []}
            grouped.append(seen[key])
        seen[key]["items"].append(question)
    return grouped


def _compute_score(questionnaire_answers):
    total_score = sum(rating for _, rating in questionnaire_answers)
    max_score = len(questionnaire_answers) * 5
    computed_rating = (total_score / max_score * 100) if max_score else 0.0
    return total_score, computed_rating, max_score


def _descriptive_rating_for_score(score):
    score = float(score or 0.0)
    if score >= 93:
        return "Outstanding"
    if score >= 75:
        return "Very Satisfactory"
    if score >= 50:
        return "Satisfactory"
    if score >= 30:
        return "Fair"
    if score >= 20:
        return "Unsatisfactory"
    return "No Rating Yet"


def _build_ifer_data(teacher, period, actor_college=None):
    offerings = _filter_offerings_to_actor_college(
        _filter_offerings_to_period_term(
            CourseOffering.objects.filter(teacher=teacher),
            period,
        ),
        actor_college,
    ).order_by(
        "subject__subject_code",
        "academic_year_ref__ay_name",
        "semester_ref__semester_name",
        "id",
    )
    rows = []
    total_students = 0
    total_weighted_set_score = 0.0

    for idx, offering in enumerate(offerings, start=1):
        feedbacks = Feedback.objects.filter(
            teacher=teacher,
            evaluator_role="student",
            offering=offering,
            period=period,
            computed_rating__gt=0,
        )
        num_students = feedbacks.count()
        avg_set_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
        weighted_set_score = avg_set_rating * num_students

        total_students += num_students
        total_weighted_set_score += weighted_set_score

        rows.append(
            {
                "seq": idx,
                "offering": offering,
                "num_students": num_students,
                "avg_set_rating": avg_set_rating,
                "weighted_set_score": weighted_set_score,
            }
        )

    overall_set_rating = (total_weighted_set_score / total_students) if total_students else 0.0
    sef_rating = (
        Feedback.objects.filter(
            teacher=teacher,
            evaluator_role="supervisor",
            period=period,
            computed_rating__gt=0,
        ).aggregate(avg=Avg("computed_rating"))["avg"]
        or 0.0
    )
    numerical_rating = (overall_set_rating * 0.60) + (sef_rating * 0.40)
    descriptive_rating = _descriptive_rating_for_score(numerical_rating)
    feedback_base_qs = Feedback.objects.filter(teacher=teacher, period=period)
    student_feedback_qs = feedback_base_qs.filter(evaluator_role="student")
    if actor_college:
        student_feedback_qs = student_feedback_qs.filter(
            offering__course__department__college=actor_college,
        )
    supervisor_feedback_qs = feedback_base_qs.filter(evaluator_role="supervisor")
    overall_feedback_qs = feedback_base_qs
    if actor_college:
        overall_feedback_qs = feedback_base_qs.filter(
            Q(evaluator_role="supervisor")
            | Q(
                evaluator_role="student",
                offering__course__department__college=actor_college,
            )
        )
    sentiment_summary = {
        "student": _build_sentiment_summary(student_feedback_qs),
        "supervisor": _build_sentiment_summary(supervisor_feedback_qs),
        "overall": _build_sentiment_summary(overall_feedback_qs),
    }
    aspect_summary = _build_aspect_summary(student_feedback_qs)
    comments_qs = feedback_base_qs
    if actor_college:
        comments_qs = feedback_base_qs.filter(
            Q(evaluator_role="supervisor")
            | Q(
                evaluator_role="student",
                offering__course__department__college=actor_college,
            )
        )
    anonymous_random_comments = _collect_random_anonymous_comments(
        teacher=teacher,
        period=period,
        limit=None,
        feedback_qs=comments_qs,
    )
    anonymous_comment_groups = _collect_anonymous_comments_by_sentiment(
        teacher=teacher,
        period=period,
        feedback_qs=comments_qs,
        limit_per_bucket=None,
        mixed_confidence_threshold=SENTIMENT_MIXED_CONFIDENCE_THRESHOLD,
    )
    comments_by_subject = _collect_comments_by_subject(comments_qs)
    anonymous_comments = _collect_all_anonymous_comments(comments_qs)
    anonymous_comments_with_sentiment = _collect_all_anonymous_comments_with_sentiment(comments_qs)
    student_comments = _collect_all_anonymous_comments(student_feedback_qs)
    supervisor_comments = _collect_all_anonymous_comments(supervisor_feedback_qs)

    return {
        "rows": rows,
        "total_students": total_students,
        "total_weighted_set_score": total_weighted_set_score,
        "overall_set_rating": overall_set_rating,
        "sef_rating": sef_rating,
        "numerical_rating": numerical_rating,
        "descriptive_rating": descriptive_rating,
        "sentiment_summary": sentiment_summary,
        "aspect_summary": aspect_summary,
        "anonymous_random_comments": anonymous_random_comments,
        "anonymous_comments": anonymous_comments,
        "anonymous_comments_with_sentiment": anonymous_comments_with_sentiment,
        "student_comments": student_comments,
        "supervisor_comments": supervisor_comments,
        "anonymous_comment_groups": anonymous_comment_groups,
        "comments_by_subject": comments_by_subject,
    }


def _selected_period_from_request(request):
    periods = _sort_periods(EvaluationPeriod.objects.all())
    selected_period, _, _ = _select_period_from_list(periods, request)
    return selected_period


def _teacher_available_periods(teacher):
    teacher_semesters = set()
    teacher_term_pairs = set()
    for academic_year_value, semester_value in (
        CourseOffering.objects.filter(teacher=teacher)
        .values_list("academic_year_ref__ay_name", "semester_ref__semester_name")
        .distinct()
    ):
        semester_clean = (semester_value or "").strip()
        academic_year_clean = (academic_year_value or "").strip()
        if semester_clean:
            teacher_semesters.add(semester_clean)
        if academic_year_clean and semester_clean:
            teacher_term_pairs.add((academic_year_clean, semester_clean))

    period_filters = Q(pk__in=[])
    if teacher_term_pairs:
        term_filters = Q()
        for academic_year_value, semester_value in teacher_term_pairs:
            term_filters |= Q(
                academic_year_ref__ay_name=academic_year_value,
                semester_ref__semester_name=semester_value,
            )
        period_filters |= term_filters

    periods = _sort_periods(EvaluationPeriod.objects.filter(period_filters).distinct()) if teacher_term_pairs else []

    open_period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
    open_semester = (getattr(open_period, "semester", "") or "").strip() if open_period else ""
    open_academic_year = (getattr(open_period, "academic_year", "") or "").strip() if open_period else ""
    if teacher_term_pairs and open_academic_year and open_semester:
        can_include_open = (open_academic_year, open_semester) in teacher_term_pairs
    else:
        can_include_open = False
    if open_period and can_include_open and all(period.id != open_period.id for period in periods):
        periods.insert(0, open_period)

    return _sort_periods(periods)


def _period_filter_options(periods):
    year_options = []
    semester_values = []
    for period in periods:
        academic_year = (period.academic_year or "").strip()
        if academic_year and academic_year not in year_options:
            year_options.append(academic_year)

        semester = (period.semester or "").strip()
        if semester and semester not in semester_values:
            semester_values.append(semester)

    year_options = sorted(year_options, key=_academic_year_sort_value, reverse=True)
    semester_values = sorted(semester_values, key=_semester_filter_sort_value)
    semester_labels = dict(EvaluationPeriod.SEMESTER_CHOICES)
    semester_options = [(value, semester_labels.get(value, value)) for value in semester_values]
    return year_options, semester_options


def _select_period_from_list(periods, request):
    selected_period = None

    period_id = (request.GET.get("period") or "").strip()
    selected_year = (request.GET.get("academic_year") or "").strip()
    selected_semester = (request.GET.get("semester") or "").strip()
    has_explicit_filters = bool(period_id or selected_year or selected_semester)

    open_period = None
    for period in periods:
        if getattr(period, "is_open", False):
            open_period = period
            break

    if period_id.isdigit():
        target_id = int(period_id)
        for period in periods:
            if period.id == target_id:
                selected_period = period
                break

    if not selected_period:
        filtered = list(periods)
        if selected_year:
            filtered = [period for period in filtered if (period.academic_year or "").strip() == selected_year]
        if selected_semester:
            filtered = [period for period in filtered if (period.semester or "").strip() == selected_semester]
        if filtered:
            if not has_explicit_filters and open_period:
                selected_period = next((period for period in filtered if period.id == open_period.id), None)
            if not selected_period:
                selected_period = filtered[0]

    if not selected_period and periods:
        if not has_explicit_filters and open_period:
            selected_period = open_period
        if not selected_period:
            selected_period = periods[0]

    if selected_period:
        selected_year = selected_year or (selected_period.academic_year or "").strip()
        selected_semester = selected_semester or (selected_period.semester or "").strip()

    return selected_period, selected_year, selected_semester


def _released_reports_for_teacher(teacher):
    return list(
        EvaluationReportRelease.objects.filter(teacher=teacher)
        .select_related("period", "sent_by")
        .order_by("-period__start_date", "-period__id", "-sent_at", "-id")
    )


def _selected_released_report(request, teacher):
    releases = _released_reports_for_teacher(teacher)
    if not releases:
        return None, None, [], []

    periods = []
    seen_period_ids = set()
    for release in releases:
        if release.period_id in seen_period_ids:
            continue
        seen_period_ids.add(release.period_id)
        periods.append(release.period)

    periods = _sort_periods(periods)
    selected_period = None
    period_id = (request.GET.get("period") or "").strip()
    if period_id.isdigit():
        target_id = int(period_id)
        selected_period = next((period for period in periods if period.id == target_id), None)
    if not selected_period and periods:
        selected_period = periods[0]

    selected_release = None
    if selected_period:
        for release in releases:
            if release.period_id == selected_period.id:
                selected_release = release
                break

    return (
        selected_period,
        selected_release,
        releases,
        periods,
    )


def _build_student_completion_chart_data(period, actor_college=None):
    if not period:
        return {
            "rows": [],
            "course_rows": [],
            "college_rows": [],
            "labels": [],
            "percentages": [],
            "submitted_counts": [],
            "pending_counts": [],
            "college_labels": [],
            "college_percentages": [],
            "college_submitted_counts": [],
            "college_pending_counts": [],
            "overall_total": 0,
            "overall_submitted": 0,
            "overall_pending": 0,
            "overall_percentage": 0.0,
        }

    course_qs = AcademicCourse.objects.all()
    if actor_college:
        course_qs = course_qs.filter(department__college=actor_college)
    course_qs = course_qs.order_by("name", "code", "id")

    rows_by_course_id = {}
    ordered_course_ids = []

    for course in course_qs.values("id", "name", "code"):
        course_id = course.get("id")
        if not course_id:
            continue
        course_name = (course.get("name") or "").strip()
        course_code = (course.get("code") or "").strip()
        if course_code and course_name:
            course_label = f"{course_code} - {course_name}"
        elif course_name:
            course_label = course_name
        elif course_code:
            course_label = course_code
        else:
            course_label = "Unassigned course"
        rows_by_course_id[course_id] = {
            "label": course_label,
            "course_label": course_label,
            "total": 0,
            "submitted": 0,
            "pending": 0,
            "percentage": 0.0,
        }
        ordered_course_ids.append(course_id)

    college_qs = AcademicCollege.objects.all()
    if actor_college:
        college_qs = college_qs.filter(pk=actor_college.pk)
    college_qs = college_qs.order_by("name", "code", "id")

    rows_by_college_id = {}
    ordered_college_ids = []
    for college in college_qs.values("id", "name", "code"):
        college_id = college.get("id")
        if not college_id:
            continue
        college_name = (college.get("name") or "").strip()
        college_code = (college.get("code") or "").strip()
        if college_code and college_name:
            college_label = f"{college_code} - {college_name}"
        elif college_name:
            college_label = college_name
        elif college_code:
            college_label = college_code
        else:
            college_label = "Unassigned college"
        rows_by_college_id[college_id] = {
            "label": college_label,
            "college_label": college_label,
            "total": 0,
            "submitted": 0,
            "pending": 0,
            "percentage": 0.0,
        }
        ordered_college_ids.append(college_id)

    enrollment_qs = StudentEnrollment.objects.filter(period=period)
    if actor_college:
        enrollment_qs = enrollment_qs.filter(
            offering__course__department__college=actor_college,
        )

    grouped_rows = (
        enrollment_qs
        .values(
            "offering__course_id",
            "offering__course__name",
            "offering__course__code",
            "offering__course__department__college_id",
            "offering__course__department__college__name",
            "offering__course__department__college__code",
        )
        .annotate(
            total=Count("id"),
            submitted=Count("id", filter=Q(is_submitted=True)),
        )
        .order_by("offering__course__name")
    )

    rows = []
    labels = []
    percentages = []
    submitted_counts = []
    pending_counts = []

    overall_total = 0
    overall_submitted = 0
    unassigned_total = 0
    unassigned_submitted = 0
    unassigned_college_total = 0
    unassigned_college_submitted = 0

    for row in grouped_rows:
        course_id = row.get("offering__course_id")
        course_name = (row.get("offering__course__name") or "").strip()
        course_code = (row.get("offering__course__code") or "").strip()
        college_id = row.get("offering__course__department__college_id")
        college_name = (row.get("offering__course__department__college__name") or "").strip()
        college_code = (row.get("offering__course__department__college__code") or "").strip()
        if course_code and course_name:
            course_label = f"{course_code} - {course_name}"
        elif course_name:
            course_label = course_name
        elif course_code:
            course_label = course_code
        else:
            course_label = "Unassigned course"

        total = int(row.get("total") or 0)
        submitted = int(row.get("submitted") or 0)
        overall_total += total
        overall_submitted += submitted

        if college_code and college_name:
            college_label = f"{college_code} - {college_name}"
        elif college_name:
            college_label = college_name
        elif college_code:
            college_label = college_code
        else:
            college_label = "Unassigned college"

        if not college_id:
            unassigned_college_total += total
            unassigned_college_submitted += submitted
        else:
            if college_id not in rows_by_college_id:
                rows_by_college_id[college_id] = {
                    "label": college_label,
                    "college_label": college_label,
                    "total": 0,
                    "submitted": 0,
                    "pending": 0,
                    "percentage": 0.0,
                }
                ordered_college_ids.append(college_id)
            college_row = rows_by_college_id[college_id]
            college_row["total"] += total
            college_row["submitted"] += submitted
            college_row["pending"] = max(college_row["total"] - college_row["submitted"], 0)
            college_row["percentage"] = (
                round((college_row["submitted"] / college_row["total"]) * 100, 2)
                if college_row["total"]
                else 0.0
            )

        if not course_id:
            unassigned_total += total
            unassigned_submitted += submitted
            continue

        if course_id not in rows_by_course_id:
            rows_by_course_id[course_id] = {
                "label": course_label,
                "course_label": course_label,
                "total": 0,
                "submitted": 0,
                "pending": 0,
                "percentage": 0.0,
            }
            ordered_course_ids.append(course_id)

        row_data = rows_by_course_id[course_id]
        row_data["total"] += total
        row_data["submitted"] += submitted
        row_data["pending"] = max(row_data["total"] - row_data["submitted"], 0)
        row_data["percentage"] = (
            round((row_data["submitted"] / row_data["total"]) * 100, 2)
            if row_data["total"]
            else 0.0
        )

    for course_id in ordered_course_ids:
        row_data = rows_by_course_id.get(course_id)
        if not row_data:
            continue
        rows.append(row_data)
        labels.append(row_data["label"])
        percentages.append(row_data["percentage"])
        submitted_counts.append(row_data["submitted"])
        pending_counts.append(row_data["pending"])

    if unassigned_total > 0:
        unassigned_pending = max(unassigned_total - unassigned_submitted, 0)
        unassigned_percentage = (
            round((unassigned_submitted / unassigned_total) * 100, 2)
            if unassigned_total
            else 0.0
        )
        unassigned_row = {
            "label": "Unassigned course",
            "course_label": "Unassigned course",
            "total": unassigned_total,
            "submitted": unassigned_submitted,
            "pending": unassigned_pending,
            "percentage": unassigned_percentage,
        }
        rows.append(unassigned_row)
        labels.append(unassigned_row["label"])
        percentages.append(unassigned_row["percentage"])
        submitted_counts.append(unassigned_row["submitted"])
        pending_counts.append(unassigned_row["pending"])

    college_rows = []
    college_labels = []
    college_percentages = []
    college_submitted_counts = []
    college_pending_counts = []

    for college_id in ordered_college_ids:
        row_data = rows_by_college_id.get(college_id)
        if not row_data:
            continue
        college_rows.append(row_data)
        college_labels.append(row_data["label"])
        college_percentages.append(row_data["percentage"])
        college_submitted_counts.append(row_data["submitted"])
        college_pending_counts.append(row_data["pending"])

    if unassigned_college_total > 0:
        unassigned_college_pending = max(unassigned_college_total - unassigned_college_submitted, 0)
        unassigned_college_percentage = (
            round((unassigned_college_submitted / unassigned_college_total) * 100, 2)
            if unassigned_college_total
            else 0.0
        )
        unassigned_college_row = {
            "label": "Unassigned college",
            "college_label": "Unassigned college",
            "total": unassigned_college_total,
            "submitted": unassigned_college_submitted,
            "pending": unassigned_college_pending,
            "percentage": unassigned_college_percentage,
        }
        college_rows.append(unassigned_college_row)
        college_labels.append(unassigned_college_row["label"])
        college_percentages.append(unassigned_college_row["percentage"])
        college_submitted_counts.append(unassigned_college_row["submitted"])
        college_pending_counts.append(unassigned_college_row["pending"])

    overall_pending = max(overall_total - overall_submitted, 0)
    overall_percentage = round((overall_submitted / overall_total) * 100, 2) if overall_total else 0.0

    return {
        "rows": rows,
        "course_rows": rows,
        "college_rows": college_rows,
        "labels": labels,
        "percentages": percentages,
        "submitted_counts": submitted_counts,
        "pending_counts": pending_counts,
        "college_labels": college_labels,
        "college_percentages": college_percentages,
        "college_submitted_counts": college_submitted_counts,
        "college_pending_counts": college_pending_counts,
        "overall_total": overall_total,
        "overall_submitted": overall_submitted,
        "overall_pending": overall_pending,
        "overall_percentage": overall_percentage,
    }


def _build_faculty_report_rows(period, faculty_query="", actor_college=None):
    teachers = _faculty_report_teachers_qs(period=period, actor_college=actor_college)
    faculty_query = (faculty_query or "").strip()
    if faculty_query:
        name_filter = (
            Q(username__icontains=faculty_query)
            | Q(first_name__icontains=faculty_query)
            | Q(last_name__icontains=faculty_query)
        )
        for token in faculty_query.split():
            name_filter |= Q(first_name__icontains=token) | Q(last_name__icontains=token)
        teachers = teachers.filter(name_filter)

    teachers = teachers.order_by("last_name", "first_name", "username")
    rows = []
    for teacher in teachers:
        ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else None
        rows.append(
            {
                "teacher": teacher,
                "teacher_id": teacher.id,
                "overall_set_rating": ifer["overall_set_rating"] if ifer else 0.0,
                "sef_rating": ifer["sef_rating"] if ifer else 0.0,
                "total_students": ifer["total_students"] if ifer else 0,
            }
        )
    return rows


def _filter_faculty_report_rows_for_export(request, rows):
    teacher_id = (request.GET.get("teacher") or "").strip()
    if not teacher_id:
        return rows, ""
    if not teacher_id.isdigit():
        return [], "Selected faculty member is invalid."

    selected_teacher_id = int(teacher_id)
    filtered_rows = [row for row in rows if row["teacher"].id == selected_teacher_id]
    if not filtered_rows:
        return [], "Selected faculty member is not available for this evaluation period."
    return filtered_rows, ""


def _build_teacher_subject_rows(teacher, period, actor_college=None):
    offerings = _filter_offerings_to_period_term(
        _filter_offerings_to_actor_college(
            CourseOffering.objects.filter(teacher=teacher),
            actor_college,
        ),
        period,
    ).order_by(
        "subject__subject_code", "semester_ref__semester_name", "id"
    )
    rows = []
    for offering in offerings:
        feedbacks = Feedback.objects.filter(
            teacher=teacher,
            evaluator_role="student",
            offering=offering,
        )
        if period:
            feedbacks = feedbacks.filter(period=period)
        aspect_summary = _build_aspect_summary(feedbacks)
        top_strength = aspect_summary["top_strengths"][0]["aspect"] if aspect_summary["top_strengths"] else "-"
        top_concern = aspect_summary["top_concerns"][0]["aspect"] if aspect_summary["top_concerns"] else "-"

        rows.append(
            {
                "offering": offering,
                "set_respondents": feedbacks.count(),
                "avg_set_rating": feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0,
                "positive_count": feedbacks.filter(predicted_label__iexact="positive").count(),
                "negative_count": feedbacks.filter(predicted_label__iexact="negative").count(),
                "latest_submission": feedbacks.order_by("-created_at").first(),
                "aspect_summary": aspect_summary,
                "top_strength": top_strength,
                "top_concern": top_concern,
            }
        )
    return rows


def _report_filename(prefix, period, extension):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    period_part = f"period_{period.id}" if period else "no_period"
    return f"{prefix}_{period_part}_{stamp}.{extension}"


def _period_label(period):
    if not period:
        return "N/A"
    return period.display_label or period.name


ASPECT_KEYWORDS = {
    "Explanation": [
        "explain",
        "explains",
        "explained",
        "explanation",
        "clarity",
        "clear",
        "understand",
        "understandable",
        "examples",
        "concept",
        "concepts",
    ],
    "Engagement": [
        "engage",
        "engaging",
        "interactive",
        "interaction",
        "participate",
        "participation",
        "discussion",
        "activities",
        "motivating",
        "interest",
    ],
    "Grading": [
        "grade",
        "grading",
        "score",
        "scores",
        "rubric",
        "fair",
        "feedback",
        "assessment",
        "marking",
        "marks",
    ],
    "Pacing": [
        "pace",
        "pacing",
        "fast",
        "slow",
        "rushed",
        "too fast",
        "too slow",
        "time",
        "timing",
        "deadline",
    ],
    "Helpfulness": [
        "helpful",
        "helpfulness",
        "support",
        "approachable",
        "guidance",
        "assist",
        "available",
        "responsive",
        "patient",
        "kind",
    ],
    "Organization": [
        "organized",
        "organization",
        "structure",
        "structured",
        "prepared",
        "planning",
        "syllabus",
        "materials",
        "instructions",
        "arranged",
    ],
}


def _empty_aspect_summary():
    return {
        "rows": [],
        "top_strengths": [],
        "top_concerns": [],
        "total_comments": 0,
        "categorized_comments": 0,
        "uncategorized_comments": 0,
    }


def _extract_comment_aspects(text):
    normalized = " ".join((text or "").lower().split())
    if not normalized:
        return set()

    words = set(re.findall(r"[a-z]+(?:'[a-z]+)?", normalized))
    matched = set()

    for aspect, keywords in ASPECT_KEYWORDS.items():
        for keyword in keywords:
            key = keyword.lower().strip()
            if not key:
                continue
            if " " in key:
                if key in normalized:
                    matched.add(aspect)
                    break
            elif key in words:
                matched.add(aspect)
                break

    return matched


def _build_aspect_summary(feedback_qs, top_n=3):
    if not ENABLE_ASPECT_EXTRACTION:
        return _empty_aspect_summary()

    counts_by_aspect = {
        aspect: {"aspect": aspect, "total": 0, "positive": 0, "negative": 0}
        for aspect in ASPECT_KEYWORDS
    }
    uncategorized_total = 0
    total_comments = 0
    categorized_comments = 0

    for text, predicted_label in feedback_qs.values_list("text", "predicted_label"):
        normalized_text = (text or "").strip()
        if not normalized_text or normalized_text.lower() == "no additional comments.":
            continue

        total_comments += 1
        sentiment = (predicted_label or "").strip().lower()
        is_positive = sentiment == "positive"
        is_negative = sentiment == "negative"

        matched_aspects = _extract_comment_aspects(normalized_text)
        if matched_aspects:
            categorized_comments += 1
            for aspect in matched_aspects:
                row = counts_by_aspect[aspect]
                row["total"] += 1
                if is_positive:
                    row["positive"] += 1
                elif is_negative:
                    row["negative"] += 1
        else:
            uncategorized_total += 1

    rows = [row for row in counts_by_aspect.values() if row["total"] > 0]
    rows.sort(key=lambda row: (-row["total"], row["aspect"]))

    strengths = [row for row in rows if row["positive"] > 0]
    strengths.sort(
        key=lambda row: (-(row["positive"] - row["negative"]), -row["positive"], -row["total"], row["aspect"])
    )

    concerns = [row for row in rows if row["negative"] > 0]
    concerns.sort(
        key=lambda row: (-(row["negative"] - row["positive"]), -row["negative"], -row["total"], row["aspect"])
    )

    return {
        "rows": rows,
        "top_strengths": strengths[:top_n],
        "top_concerns": concerns[:top_n],
        "total_comments": total_comments,
        "categorized_comments": categorized_comments,
        "uncategorized_comments": uncategorized_total,
    }


def _append_pdf_aspect_summary(lines, aspect_summary, title="Keyword-Based Aspect Summary"):
    if not ENABLE_ASPECT_EXTRACTION or not aspect_summary:
        return

    lines.extend(
        [
            "",
            title,
            (
                "Comments analyzed: "
                f"{aspect_summary['total_comments']} | "
                f"Aspect-tagged: {aspect_summary['categorized_comments']} | "
                f"No aspect match: {aspect_summary['uncategorized_comments']}"
            ),
            "",
        ]
    )

    rows = [
        [row["aspect"], str(row["positive"]), str(row["negative"]), str(row["total"])]
        for row in aspect_summary["rows"]
    ]
    lines.extend(
        _build_pdf_table_lines(
            title="Aspect Counts",
            subtitle="",
            headers=["Aspect", "Positive", "Negative", "Total"],
            rows=rows,
            column_widths=[20, 10, 10, 8],
        )
    )

    if aspect_summary["top_strengths"]:
        strengths = ", ".join(row["aspect"] for row in aspect_summary["top_strengths"])
        lines.append(f"Top strengths: {strengths}")
    if aspect_summary["top_concerns"]:
        concerns = ", ".join(row["aspect"] for row in aspect_summary["top_concerns"])
        lines.append(f"Top concerns: {concerns}")


def _append_excel_aspect_summary(rows, aspect_summary, title="Keyword-Based Aspect Summary"):
    if not ENABLE_ASPECT_EXTRACTION or not aspect_summary:
        return

    rows.extend(
        [
            [],
            [title],
            ["Comments analyzed", aspect_summary["total_comments"]],
            ["Aspect-tagged comments", aspect_summary["categorized_comments"]],
            ["No aspect match", aspect_summary["uncategorized_comments"]],
            [],
            ["Aspect", "Positive", "Negative", "Total"],
        ]
    )

    if aspect_summary["rows"]:
        for row in aspect_summary["rows"]:
            rows.append([row["aspect"], row["positive"], row["negative"], row["total"]])
    else:
        rows.append(["No matched aspects", "", "", ""])

    if aspect_summary["top_strengths"]:
        rows.extend([[], ["Top strengths", ", ".join(row["aspect"] for row in aspect_summary["top_strengths"])]])
    if aspect_summary["top_concerns"]:
        rows.extend([["Top concerns", ", ".join(row["aspect"] for row in aspect_summary["top_concerns"])]])


def _sanitize_pdf_text(value):
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ")
    text = " ".join(text.split())
    text = text.encode("latin-1", "replace").decode("latin-1")
    text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return text


def _fit_pdf_cell(value, width):
    text = "" if value is None else str(value)
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if len(text) > width:
        if width > 3:
            text = text[: width - 3] + "..."
        else:
            text = text[:width]
    return text.ljust(width)


def _format_report_numeric(value, decimals=2, use_grouping=False, trim_trailing=False):
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        number = 0.0

    format_pattern = f"{{:,.{decimals}f}}" if use_grouping else f"{{:.{decimals}f}}"
    formatted = format_pattern.format(number)
    if trim_trailing and "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    if formatted in {"-0", "-0.0", "-0.00"}:
        return "0"
    return formatted


def _build_set_computation_text(total_weighted_set_score, total_students, set_rating):
    weighted_text = _format_report_numeric(
        total_weighted_set_score,
        decimals=2,
        use_grouping=True,
        trim_trailing=True,
    )
    if int(total_students or 0) <= 0:
        return (
            "Computation: Calculate the overall SET Rating by dividing the total Weighted SET Score "
            "by the total numbers of students. Total number of students is 0, so the overall SET "
            "rating is shown as 0.00."
        )
    return (
        "Computation: Calculate the overall SET Rating by dividing the total Weighted SET Score "
        "by the total numbers of students. "
        f"In the example above, the total weighted value is {weighted_text} while the total number of "
        f"students is {int(total_students):,}. Therefore, {weighted_text} \u00f7 {int(total_students):,} = "
        f"{float(set_rating or 0.0):.2f}"
    )


def _build_label_value_pdf_line(label, value, width=34):
    return f"{_fit_pdf_cell(label, width)} : {value}"


def _build_pdf_table_lines(title, subtitle, headers, rows, column_widths):
    lines = [title]
    if subtitle:
        lines.append(subtitle)
    lines.append(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")

    header_line = " | ".join(_fit_pdf_cell(h, w) for h, w in zip(headers, column_widths))
    separator = "-+-".join("-" * w for w in column_widths)
    lines.append(header_line)
    lines.append(separator)

    if rows:
        for row in rows:
            lines.append(" | ".join(_fit_pdf_cell(value, width) for value, width in zip(row, column_widths)))
    else:
        lines.append("(No rows available)")

    return lines


def _build_pdf_compact_table_lines(headers, rows, column_widths):
    header_line = " | ".join(_fit_pdf_cell(h, w) for h, w in zip(headers, column_widths))
    separator = "-+-".join("-" * w for w in column_widths)
    lines = [header_line, separator]

    if rows:
        for row in rows:
            lines.append(" | ".join(_fit_pdf_cell(value, width) for value, width in zip(row, column_widths)))
    else:
        lines.append("(No rows available)")
    return lines


def _collect_report_comments(teacher, period, evaluator_role, limit=5):
    feedback_qs = Feedback.objects.filter(
        teacher=teacher,
        evaluator_role=evaluator_role,
    ).order_by("-created_at", "-id")
    if period:
        feedback_qs = feedback_qs.filter(period=period)

    comments = []
    seen = set()
    for raw_text in feedback_qs.values_list("text", flat=True):
        clean_text = " ".join((raw_text or "").split())
        if not clean_text:
            continue
        if _is_placeholder_comment(clean_text):
            continue
        dedupe_key = clean_text.lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        comments.append(clean_text)
        if len(comments) >= limit:
            break

    if not comments:
        comments.append("No comments submitted.")
    return comments


def _collect_random_anonymous_comments(teacher, period, limit=5, feedback_qs=None):
    if feedback_qs is None:
        feedback_qs = Feedback.objects.filter(teacher=teacher)
        if period:
            feedback_qs = feedback_qs.filter(period=period)

    comments = []
    seen = set()
    for raw_text in feedback_qs.values_list("text", flat=True):
        clean_text = " ".join((raw_text or "").split())
        if not clean_text:
            continue
        if _is_placeholder_comment(clean_text):
            continue
        dedupe_key = clean_text.lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        comments.append(clean_text)

    if not comments:
        return []

    if limit is None:
        return comments

    random.shuffle(comments)
    return comments[: max(1, int(limit or 5))]


def _collect_all_anonymous_comments(feedback_qs):
    comments = []
    for raw_text in feedback_qs.order_by("created_at", "id").values_list("text", flat=True):
        clean_text = " ".join((raw_text or "").split())
        if not clean_text:
            continue
        if _is_placeholder_comment(clean_text):
            continue
        comments.append(clean_text)
    return comments


def _collect_all_anonymous_comments_with_sentiment(feedback_qs):
    comments = []
    for raw_text, predicted_label in feedback_qs.order_by("created_at", "id").values_list("text", "predicted_label"):
        clean_text = " ".join((raw_text or "").split())
        if not clean_text:
            continue
        if _is_placeholder_comment(clean_text):
            continue
        label = (predicted_label or "").strip().lower()
        if label not in {"positive", "negative"}:
            label = "other"
        comments.append({"text": clean_text, "sentiment": label})
    return comments


def _collect_anonymous_comments_by_sentiment(
    teacher,
    period,
    feedback_qs=None,
    limit_per_bucket=3,
    mixed_confidence_threshold=SENTIMENT_MIXED_CONFIDENCE_THRESHOLD,
):
    """
    Split anonymous comments by predicted sentiment using existing label/confidence.
    The active sentiment model is binary, so analyzed comments remain under their
    predicted positive/negative label. The other bucket is kept only as a fallback
    for unlabeled or pending legacy rows.
    """
    if feedback_qs is None:
        feedback_qs = Feedback.objects.filter(teacher=teacher)
        if period:
            feedback_qs = feedback_qs.filter(period=period)

    bucket_all = {"positive": [], "negative": [], "other": []}
    seen = set()
    for raw_text, predicted_label, confidence in feedback_qs.values_list("text", "predicted_label", "confidence"):
        clean_text = " ".join((raw_text or "").split())
        if not clean_text:
            continue
        if _is_placeholder_comment(clean_text):
            continue

        dedupe_key = clean_text.lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)

        label = (predicted_label or "").strip().lower()
        if label in {"positive", "negative"}:
            bucket = label
        else:
            bucket = "other"
        bucket_all[bucket].append(clean_text)

    bucket_counts = {key: len(value) for key, value in bucket_all.items()}
    bucket_sample = {}
    max_take = None if limit_per_bucket is None else max(1, int(limit_per_bucket or 3))
    for key, comments in bucket_all.items():
        sampled = list(comments)
        if max_take is not None:
            random.shuffle(sampled)
            sampled = sampled[:max_take]
        bucket_sample[key] = sampled

    return {
        "positive_comments": bucket_sample["positive"],
        "negative_comments": bucket_sample["negative"],
        "other_comments": bucket_sample["other"],
        "positive_count": bucket_counts["positive"],
        "negative_count": bucket_counts["negative"],
        "other_count": bucket_counts["other"],
        "mixed_confidence_threshold": float(mixed_confidence_threshold or 0.0),
    }


def _collect_comments_by_subject(feedback_qs):
    groups = {}
    ordered_keys = []

    feedback_qs = feedback_qs.select_related("offering", "offering__subject").order_by(
        "offering__subject__subject_code",
        "offering__year_level",
        "offering__section",
        "evaluator_role",
        "created_at",
        "id",
    )

    for feedback in feedback_qs:
        clean_text = " ".join((feedback.text or "").split())
        if not clean_text:
            continue
        if _is_placeholder_comment(clean_text):
            continue

        offering = feedback.offering
        if offering:
            subject_code = offering.course_code or "-"
            subject_name = offering.course_name or "Subject"
            section_parts = [
                (offering.year_level or "").strip(),
                (offering.section or "").strip(),
            ]
            section_label = "".join(part for part in section_parts if part) or "-"
            key = f"offering-{offering.id}"
            title = f"{subject_code} - {subject_name}"
            subtitle = f"Section: {section_label}"
        else:
            key = "supervisor"
            title = "Supervisor Evaluation"
            subtitle = "SEF comments and suggestions"

        if key not in groups:
            groups[key] = {
                "title": title,
                "subtitle": subtitle,
                "comments": [],
                "_seen": set(),
            }
            ordered_keys.append(key)

        dedupe_key = clean_text.lower()
        if dedupe_key in groups[key]["_seen"]:
            continue
        groups[key]["_seen"].add(dedupe_key)
        groups[key]["comments"].append(clean_text)

    result = []
    display_keys = [key for key in ordered_keys if key != "supervisor"]
    if "supervisor" in groups:
        display_keys.append("supervisor")

    for key in display_keys:
        group = groups[key]
        if group["comments"]:
            result.append(
                {
                    "title": group["title"],
                    "subtitle": group["subtitle"],
                    "comments": group["comments"],
                }
            )
    return result


def _flatten_comment_groups(comment_groups):
    comments = []
    seen = set()
    for group in comment_groups or []:
        for comment in group.get("comments") or []:
            clean_text = " ".join(str(comment or "").split())
            if not clean_text:
                continue
            dedupe_key = clean_text.lower()
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            comments.append(clean_text)
    return comments


def _build_sentiment_summary(feedback_qs):
    labeled_qs = feedback_qs.filter(_analyzed_sentiment_filter())
    total = labeled_qs.count()
    positive = labeled_qs.filter(predicted_label__iexact="positive").count()
    negative = labeled_qs.filter(predicted_label__iexact="negative").count()
    other = max(total - positive - negative, 0)
    avg_confidence = float(labeled_qs.aggregate(avg=Avg("confidence")).get("avg") or 0.0)
    positive_rate = (positive / total * 100.0) if total else 0.0
    negative_rate = (negative / total * 100.0) if total else 0.0
    other_rate = (other / total * 100.0) if total else 0.0
    return {
        "total": total,
        "positive": positive,
        "negative": negative,
        "other": other,
        "avg_confidence": avg_confidence,
        "positive_rate": positive_rate,
        "negative_rate": negative_rate,
        "other_rate": other_rate,
    }


def _append_excel_sentiment_summary(rows, sentiment_summary, title="Sentiment Summary"):
    if not sentiment_summary:
        return

    student_sentiment = sentiment_summary.get("student") or {}
    supervisor_sentiment = sentiment_summary.get("supervisor") or {}
    overall_sentiment = sentiment_summary.get("overall") or {}
    rows.extend(
        [
            [],
            [title],
            ["Source", "Total", "Positive", "Negative", "Positivity Rate"],
            [
                "Student (SET)",
                int(student_sentiment.get("total") or 0),
                int(student_sentiment.get("positive") or 0),
                int(student_sentiment.get("negative") or 0),
                f"{float(student_sentiment.get('positive_rate') or 0.0):.2f}%",
            ],
            [
                "Supervisor (SEF)",
                int(supervisor_sentiment.get("total") or 0),
                int(supervisor_sentiment.get("positive") or 0),
                int(supervisor_sentiment.get("negative") or 0),
                f"{float(supervisor_sentiment.get('positive_rate') or 0.0):.2f}%",
            ],
            [
                "Overall",
                int(overall_sentiment.get("total") or 0),
                int(overall_sentiment.get("positive") or 0),
                int(overall_sentiment.get("negative") or 0),
                f"{float(overall_sentiment.get('positive_rate') or 0.0):.2f}%",
            ],
            ["Average sentiment confidence", f"{float(overall_sentiment.get('avg_confidence') or 0.0):.2f}"],
        ]
    )


def _append_excel_grouped_comments(rows, comment_groups, title="Comments and Suggestions"):
    rows.extend([[], [title]])
    if not comment_groups:
        rows.append(["No comments available."])
        return

    for group in comment_groups:
        rows.append([])
        rows.append([group.get("title") or "Subject"])
        rows.append([group.get("subtitle") or ""])
        for idx, comment in enumerate(group.get("comments") or [], start=1):
            rows.append([idx, comment])


def _append_excel_comments(rows, comments, title="Comments and Suggestions"):
    rows.extend([[], [title]])
    if not comments:
        rows.append(["No comments available."])
        return

    for idx, comment in enumerate(comments, start=1):
        rows.append([idx, comment])


def _append_wrapped_numbered_lines(lines, items, wrap_width=92):
    for idx, item in enumerate(items, start=1):
        wrapped = textwrap.wrap(str(item), width=max(20, wrap_width - 4)) or ["-"]
        lines.append(f"{idx}. {wrapped[0]}")
        for continuation in wrapped[1:]:
            lines.append(f"   {continuation}")


def _build_individual_faculty_report_pdf_lines(teacher, period, ifer):
    ifer = ifer or {}
    teacher_name = teacher.get_full_name() or teacher.username
    period_semester = period.get_semester_display() if period else "N/A"
    period_academic_year = (getattr(period, "academic_year", "") or "").strip() if period else ""
    period_label = f"{period_semester} / {period_academic_year}" if period_academic_year else period_semester

    profile, _ = UserProfile.objects.get_or_create(user=teacher)
    department_name = (getattr(profile.department, "name", "") or "").strip()
    college_name = (getattr(profile.college, "name", "") or "").strip()
    department_college = " / ".join(part for part in [department_name, college_name] if part) or "N/A"
    faculty_rank = profile.get_faculty_rank_display() if getattr(profile, "faculty_rank", "") else "N/A"

    total_students = int(ifer.get("total_students") or 0)
    total_weighted_set_score = float(ifer.get("total_weighted_set_score") or 0.0)
    set_rating = float(ifer.get("overall_set_rating") or 0.0)
    sef_rating = float(ifer.get("sef_rating") or 0.0)
    development_plan = _development_plan_for_teacher(teacher, period)
    areas_for_improvement = (
        development_plan.areas_for_improvement if development_plan and development_plan.status == "submitted" else ""
    )
    development_activities = (
        development_plan.development_activities if development_plan and development_plan.status == "submitted" else ""
    )
    action_plan = development_plan.action_plan if development_plan and development_plan.status == "submitted" else ""
    chairperson_name = ""
    if development_plan and development_plan.chairperson:
        chairperson_name = development_plan.chairperson.get_full_name() or development_plan.chairperson.username
    submitted_date = (
        development_plan.submitted_at.strftime("%Y-%m-%d")
        if development_plan and development_plan.submitted_at
        else ""
    )
    lines = [
        "A. Faculty Information",
        _build_label_value_pdf_line("Name of Faculty Evaluated", teacher_name),
        _build_label_value_pdf_line("Department/College", department_college),
        _build_label_value_pdf_line("Current Faculty Rank", faculty_rank),
        _build_label_value_pdf_line("Semester/Term & Academic Year", period_label),
        "",
        "B. Summary of Average SET Rating",
        "Computation Steps:",
        "1. Get average SET rating per class.",
        "2. Multiply by number of students.",
        "3. Sum all weighted scores.",
        "",
    ]

    summary_rows = []
    for row in ifer.get("rows") or []:
        offering = row.get("offering")
        year_level = (getattr(offering, "year_level", "") or "").strip()
        section = (getattr(offering, "section", "") or "").strip()
        year_section = f"{year_level}{section}" if (year_level or section) else "-"
        summary_rows.append(
            [
                str(row.get("seq", "")),
                getattr(offering, "course_code", ""),
                year_section,
                str(int(row.get("num_students") or 0)),
                _format_report_numeric(
                    row.get("avg_set_rating"),
                    decimals=2,
                    trim_trailing=True,
                ),
                _format_report_numeric(
                    row.get("weighted_set_score"),
                    decimals=2,
                    use_grouping=True,
                    trim_trailing=True,
                ),
            ]
        )
    summary_rows.append(
        [
            "",
            "",
            "",
            "",
            "TOTAL",
            _format_report_numeric(
                total_weighted_set_score,
                decimals=2,
                use_grouping=True,
                trim_trailing=True,
            ),
        ]
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=[
                "Seq",
                "Course Code",
                "Year/Section",
                "No. of Students",
                "Average SET Rating",
                "Weighted SET Score",
            ],
            rows=summary_rows,
            column_widths=[8, 14, 14, 15, 22, 22],
        )
    )

    lines.extend(["", "C. SET and SEF Ratings", ""])
    lines.append(
        "Computation: Calculate the overall SET Rating by dividing the total Weighted SET Score "
        "by the total number of students."
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["SET Rating", "*SEF Rating", "Overall Rating"],
            rows=[[f"{set_rating:.2f}", f"{sef_rating:.2f}", f"{((set_rating + sef_rating) / 2.0):.2f}"]],
            column_widths=[20, 20, 20],
        )
    )

    feedback_base_qs = Feedback.objects.filter(teacher=teacher)
    if period:
        feedback_base_qs = feedback_base_qs.filter(period=period)
    student_feedback_qs = feedback_base_qs.filter(evaluator_role="student")
    supervisor_feedback_qs = feedback_base_qs.filter(evaluator_role="supervisor")

    student_sentiment = _build_sentiment_summary(student_feedback_qs)
    supervisor_sentiment = _build_sentiment_summary(supervisor_feedback_qs)
    overall_sentiment = _build_sentiment_summary(feedback_base_qs)

    comments = _collect_all_anonymous_comments(feedback_base_qs)

    lines.extend(
        [
            "",
            "D. Sentiment Summary",
            "",
        ]
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["Source", "Total", "Positive", "Negative", "Positivity Rate"],
            rows=[
                [
                    "Student (SET)",
                    str(student_sentiment["total"]),
                    str(student_sentiment["positive"]),
                    str(student_sentiment["negative"]),
                    f"{student_sentiment['positive_rate']:.2f}%",
                ],
                [
                    "Supervisor (SEF)",
                    str(supervisor_sentiment["total"]),
                    str(supervisor_sentiment["positive"]),
                    str(supervisor_sentiment["negative"]),
                    f"{supervisor_sentiment['positive_rate']:.2f}%",
                ],
                [
                    "Overall",
                    str(overall_sentiment["total"]),
                    str(overall_sentiment["positive"]),
                    str(overall_sentiment["negative"]),
                    f"{overall_sentiment['positive_rate']:.2f}%",
                ],
            ],
            column_widths=[20, 10, 10, 10, 16],
        )
    )
    lines.append(f"Average sentiment confidence: {overall_sentiment['avg_confidence']:.2f}")

    lines.extend(["", "E. Summary of Qualitative Comments and Suggestions", ""])
    if comments:
        for idx, comment in enumerate(comments, start=1):
            wrapped = textwrap.wrap(str(comment), width=88) or ["-"]
            lines.append(f"{idx}. {wrapped[0]}")
            for continuation in wrapped[1:]:
                lines.append(f"   {continuation}")
    else:
        lines.append("No comments available.")

    lines.extend(
        [
            "",
            "Prepared by:",
        ]
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["Signature of Staff", ""],
            rows=[
                ["Name of Staff", ""],
                ["Date", ""],
            ],
            column_widths=[47, 48],
        )
    )
    lines.extend(
        [
            "",
            "Reviewed by:",
        ]
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["Signature of Authorized Official", ""],
            rows=[
                ["Name of Authorized Official", ""],
                ["Date", ""],
            ],
            column_widths=[47, 48],
        )
    )
    lines.extend(
        [
            "",
            "\f",
            "FACULTY EVALUATION AND DEVELOPMENT ACKNOWLEDMENT FORM",
            "",
            "A.FACULTY MEMBER INFORMATION",
            _build_label_value_pdf_line("Name of Faculty", teacher_name),
            _build_label_value_pdf_line("Department/College", department_college),
            _build_label_value_pdf_line("Current Faculty Rank", faculty_rank),
            _build_label_value_pdf_line("Semester/Term & Academic Year", period_label),
            "",
            "B. FACULTY EVALUATION SUMMARY",
        ]
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["Overall Rating"],
            rows=[[""]],
            column_widths=[95],
        )
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["Student Evaluation of Instructors (SEI)", "Supervisor's Evaluation of Faculty (SAF)"],
            rows=[[f"{set_rating:.2f}", f"{sef_rating:.2f}"]],
            column_widths=[47, 48],
        )
    )
    lines.extend(
        [
            "",
            "C. Development Plan (to be jointly accomplished by the Supervisor and Faculty)",
        ]
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["Areas for Improvement"],
            rows=[
                [areas_for_improvement or "-"],
                ["Proposed Learning and Development Activities"],
                [development_activities or "-"],
                ["Action Plan"],
                [action_plan or "-"],
            ],
            column_widths=[95],
        )
    )
    acknowledgement_text = (
        "I acknowledge that I have received and reviewed the faculty evaluation conducted for the period "
        "mentioned above. I understand that my signature below does not necessarily indicate agreement with "
        "the evaluation but confirms that I have been given the opportunity to discuss it with my supervisor."
    )
    lines.extend([""] + textwrap.wrap(acknowledgement_text, width=95))
    lines.extend([""])
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["SUPERVISOR"],
            rows=[[""]],
            column_widths=[95],
        )
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["Signature", ":", ""],
            rows=[
                ["Name", ":", chairperson_name],
                ["Date Signed", ":", submitted_date],
            ],
            column_widths=[16, 3, 76],
        )
    )
    lines.extend([""])
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["FACULTY"],
            rows=[[""]],
            column_widths=[95],
        )
    )
    lines.extend(
        _build_pdf_compact_table_lines(
            headers=["Signature", ":", ""],
            rows=[
                ["Name", ":", ""],
                ["Date Signed", ":", ""],
            ],
            column_widths=[16, 3, 76],
        )
    )

    return lines


def _build_pdf_from_commands(pages_commands, image_resources=None):
    normalized_pages = []
    for page in pages_commands:
        page_cmds = [cmd for cmd in (page or []) if str(cmd).strip()]
        if page_cmds:
            normalized_pages.append(page_cmds)
    if not normalized_pages:
        normalized_pages = [["BT /F1 11 Tf 42 760 Td (No data available) Tj ET"]]
    image_resources = list(image_resources or [])

    objects = {}
    next_obj_id = 1
    catalog_id = next_obj_id
    next_obj_id += 1
    pages_id = next_obj_id
    next_obj_id += 1
    font_regular_id = next_obj_id
    next_obj_id += 1
    font_bold_id = next_obj_id
    next_obj_id += 1

    objects[font_regular_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    objects[font_bold_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"

    image_object_ids = {}
    for image in image_resources:
        image_name = image.get("name")
        image_data = image.get("data")
        image_width = int(image.get("width") or 0)
        image_height = int(image.get("height") or 0)
        if not image_name or not image_data or image_width <= 0 or image_height <= 0:
            continue
        image_id = next_obj_id
        next_obj_id += 1
        image_object_ids[image_name] = image_id
        objects[image_id] = (
            (
                f"<< /Type /XObject /Subtype /Image /Width {image_width} /Height {image_height} "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length {len(image_data)} >>\n"
                "stream\n"
            ).encode("ascii")
            + image_data
            + b"\nendstream"
        )

    xobject_resources = ""
    if image_object_ids:
        xobject_refs = " ".join(f"/{name} {object_id} 0 R" for name, object_id in image_object_ids.items())
        xobject_resources = f" /XObject << {xobject_refs} >>"

    page_ids = []
    for page_cmds in normalized_pages:
        content_stream = "\n".join(page_cmds).encode("latin-1", "replace")
        content_id = next_obj_id
        next_obj_id += 1
        objects[content_id] = (
            b"<< /Length "
            + str(len(content_stream)).encode("ascii")
            + b" >>\nstream\n"
            + content_stream
            + b"\nendstream"
        )

        page_id = next_obj_id
        next_obj_id += 1
        page_ids.append(page_id)
        objects[page_id] = (
            f"<< /Type /Page /Parent {pages_id} 0 R "
            f"/MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_regular_id} 0 R /F2 {font_bold_id} 0 R >>{xobject_resources} >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")

    pages_kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[pages_id] = f"<< /Type /Pages /Kids [{pages_kids}] /Count {len(page_ids)} >>".encode("ascii")
    objects[catalog_id] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")

    output = io.BytesIO()
    output.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

    offsets = {}
    for object_id in sorted(objects):
        offsets[object_id] = output.tell()
        output.write(f"{object_id} 0 obj\n".encode("ascii"))
        output.write(objects[object_id])
        output.write(b"\nendobj\n")

    xref_start = output.tell()
    object_count = max(objects)
    output.write(f"xref\n0 {object_count + 1}\n".encode("ascii"))
    output.write(b"0000000000 65535 f \n")
    for object_id in range(1, object_count + 1):
        offset = offsets.get(object_id, 0)
        output.write(f"{offset:010d} 00000 n \n".encode("ascii"))

    output.write(
        (
            "trailer\n"
            f"<< /Size {object_count + 1} /Root {catalog_id} 0 R >>\n"
            "startxref\n"
            f"{xref_start}\n"
            "%%EOF"
        ).encode("ascii")
    )
    return output.getvalue()


class _StyledPdfCanvas:
    PAGE_WIDTH = 612
    PAGE_HEIGHT = 792

    def __init__(self, left_margin=90, right_margin=90, top_y=720, bottom_margin=72, page_header=None):
        self.left_margin = float(left_margin)
        self.right_margin = float(right_margin)
        self.top_y = float(top_y)
        self.bottom_margin = float(bottom_margin)
        self.content_width = self.PAGE_WIDTH - self.left_margin - self.right_margin
        self.cursor_y = self.top_y
        self.page_header = page_header
        self._image_resources = {}
        self._pages = []
        self._commands = []
        self._set_stroke_color(0.0, 0.0, 0.0)
        self._commands.append("0.5 w")
        self._draw_page_header()

    def _append(self, command):
        self._commands.append(command)

    def _set_fill_color(self, red, green, blue):
        self._append(f"{red:.3f} {green:.3f} {blue:.3f} rg")

    def _set_stroke_color(self, red, green, blue):
        self._append(f"{red:.3f} {green:.3f} {blue:.3f} RG")

    def _new_page(self):
        self._pages.append(self._commands)
        self._commands = []
        self.cursor_y = self.top_y
        self._set_stroke_color(0.0, 0.0, 0.0)
        self._commands.append("0.5 w")
        self._draw_page_header()

    def _draw_page_header(self):
        if self.page_header:
            self.page_header(self)

    def _ensure_space(self, required_height):
        if self.cursor_y - required_height < self.bottom_margin:
            self._new_page()

    def _draw_text(self, text, x, y, size=10, bold=False):
        font_name = "/F2" if bold else "/F1"
        escaped_text = _sanitize_pdf_text(text)
        self._append(f"BT {font_name} {size:.2f} Tf {x:.2f} {y:.2f} Td ({escaped_text}) Tj ET")

    def draw_center_text(self, text, y, size=10, bold=False, color=(0.0, 0.0, 0.0)):
        text = str(text)
        approx_width = len(text) * size * 0.5
        x = max(self.left_margin, (self.PAGE_WIDTH - approx_width) / 2)
        self._set_fill_color(*color)
        self._draw_text(text, x, y, size=size, bold=bold)

    def draw_line_segment(self, x1, y1, x2, y2, width=0.5, color=(0.0, 0.0, 0.0)):
        self._set_stroke_color(*color)
        self._append(f"{float(width):.2f} w")
        self._append(f"{float(x1):.2f} {float(y1):.2f} m {float(x2):.2f} {float(y2):.2f} l S")

    def _register_image(self, path):
        if Image is None:
            return None
        normalized_path = os.path.abspath(str(path))
        if normalized_path in self._image_resources:
            return self._image_resources[normalized_path]["name"]
        if not os.path.exists(normalized_path):
            return None

        with Image.open(normalized_path) as source:
            if source.mode in {"RGBA", "LA"}:
                background = Image.new("RGB", source.size, (255, 255, 255))
                alpha = source.getchannel("A")
                background.paste(source.convert("RGBA"), mask=alpha)
                rendered = background
            else:
                rendered = source.convert("RGB")
            output = io.BytesIO()
            rendered.save(output, format="JPEG", quality=92)

        image_name = f"Im{len(self._image_resources) + 1}"
        self._image_resources[normalized_path] = {
            "name": image_name,
            "width": rendered.width,
            "height": rendered.height,
            "data": output.getvalue(),
        }
        return image_name

    def draw_image(self, path, x, y, width, height):
        image_name = self._register_image(path)
        if not image_name:
            return False
        self._append(
            f"q {float(width):.2f} 0 0 {float(height):.2f} {float(x):.2f} {float(y):.2f} cm /{image_name} Do Q"
        )
        return True

    def write_line(self, text, size=10, bold=False, indent=0, leading=None, color=(0.0, 0.0, 0.0)):
        line_height = float(leading if leading is not None else size + 4)
        self._ensure_space(line_height)
        x = self.left_margin + float(indent)
        y = self.cursor_y
        self._set_fill_color(*color)
        self._draw_text(str(text), x, y, size=size, bold=bold)
        self.cursor_y -= line_height

    def write_center_line(self, text, size=12, bold=True, leading=None, color=(0.0, 0.0, 0.0)):
        text = str(text)
        approx_width = len(text) * size * 0.5
        x = max(self.left_margin, (self.PAGE_WIDTH - approx_width) / 2)
        line_height = float(leading if leading is not None else size + 5)
        self._ensure_space(line_height)
        self._set_fill_color(*color)
        self._draw_text(text, x, self.cursor_y, size=size, bold=bold)
        self.cursor_y -= line_height

    def write_wrapped(self, text, size=10, bold=False, indent=0, width=None, leading=None, color=(0.0, 0.0, 0.0)):
        width = float(width if width is not None else (self.content_width - indent))
        max_chars = max(10, int(width / max(size * 0.52, 1)))
        paragraphs = str(text).split("\n")
        for para in paragraphs:
            wrapped_lines = textwrap.wrap(para, width=max_chars) if para else [""]
            for wrapped_line in wrapped_lines:
                self.write_line(wrapped_line, size=size, bold=bold, indent=indent, leading=leading, color=color)

    def write_label_value_line(
        self,
        label,
        value,
        size=10,
        leading=14,
        color=(0.0, 0.0, 0.0),
        indent=0,
        colon_offset=205,
        value_offset=222,
        bold_value=True,
    ):
        self._ensure_space(leading)
        self._set_fill_color(*color)
        y = self.cursor_y
        x = self.left_margin + float(indent)
        self._draw_text(str(label), x, y, size=size, bold=False)
        self._draw_text(":", x + float(colon_offset), y, size=size, bold=False)
        self._draw_text(str(value), x + float(value_offset), y, size=size, bold=bold_value)
        self.cursor_y -= float(leading)

    def add_space(self, points=8):
        points = float(points)
        self._ensure_space(points)
        self.cursor_y -= points

    def page_break(self):
        self._new_page()

    def draw_table(
        self,
        headers,
        rows,
        col_widths,
        x=None,
        font_size=9,
        repeat_header=True,
        header_bold=False,
        text_color=(0.0, 0.0, 0.0),
        border_color=(0.0, 0.0, 0.0),
        line_width=0.5,
        cell_padding=5.0,
        header_fill_color=None,
        row_fill_color=None,
        bold_rows=None,
    ):
        x = float(x if x is not None else self.left_margin)
        col_widths = [float(width) for width in col_widths]
        line_height = float(font_size + 2)
        has_header = bool(headers)
        bold_rows = set(bold_rows or [])

        def wrap_cell_text(value, cell_width, is_header=False):
            text = " " if value is None else str(value)
            effective_width = max(10.0, cell_width - (cell_padding * 2))
            cell_font_size = font_size
            max_chars = max(3, int(effective_width / max(cell_font_size * 0.52, 1)))
            return textwrap.wrap(text, width=max_chars) or [" "]

        def row_height_for(cells, is_header=False):
            wrapped_cells = [
                wrap_cell_text(cells[idx] if idx < len(cells) else "", col_widths[idx], is_header=is_header)
                for idx in range(len(col_widths))
            ]
            max_lines = max(len(lines) for lines in wrapped_cells) if wrapped_cells else 1
            return (max_lines * line_height) + (cell_padding * 2), wrapped_cells

        def draw_row(cells, is_header=False):
            row_height, wrapped_cells = row_height_for(cells, is_header=is_header)
            self._ensure_space(row_height + 2)
            top_y = self.cursor_y
            bottom_y = top_y - row_height

            current_x = x
            for idx, cell_width in enumerate(col_widths):
                fill_color = header_fill_color if is_header else row_fill_color
                if fill_color is not None:
                    self._set_fill_color(*fill_color)
                    self._append(f"{current_x:.2f} {bottom_y:.2f} {cell_width:.2f} {row_height:.2f} re f")

                self._set_stroke_color(*border_color)
                self._append(f"{line_width:.2f} w")
                self._append(f"{current_x:.2f} {bottom_y:.2f} {cell_width:.2f} {row_height:.2f} re S")

                lines = wrapped_cells[idx]
                text_y = top_y - cell_padding - font_size
                for line in lines:
                    self._set_fill_color(*text_color)
                    self._draw_text(
                        line,
                        current_x + cell_padding,
                        text_y,
                        size=font_size,
                        bold=(header_bold if is_header else False),
                    )
                    text_y -= line_height
                current_x += cell_width

            self.cursor_y = bottom_y

        if has_header:
            draw_row(headers, is_header=True)

        for row_index, row in enumerate(rows):
            next_row_height, _ = row_height_for(row, is_header=False)
            if self.cursor_y - next_row_height < self.bottom_margin:
                self._new_page()
                if repeat_header and has_header:
                    draw_row(headers, is_header=True)
            original_header_bold = header_bold
            if row_index in bold_rows:
                header_bold = True
                draw_row(row, is_header=True)
                header_bold = original_header_bold
            else:
                draw_row(row, is_header=False)

    def build(self):
        if self._commands or not self._pages:
            self._pages.append(self._commands)
        return _build_pdf_from_commands(self._pages, image_resources=self._image_resources.values())


def _report_header_asset_path(filename):
    return os.path.join(
        settings.BASE_DIR,
        "core",
        "static",
        "core",
        "images",
        "report",
        filename,
    )


def _draw_bisu_report_header(pdf):
    header_color = (0.42, 0.42, 0.42)
    text_x = 156

    pdf.draw_image(_report_header_asset_path("bisu_seal.png"), 72, 620, 70, 70)
    pdf.draw_image(_report_header_asset_path("bagong_pilipinas.png"), 390, 626, 58, 58)
    pdf.draw_image(_report_header_asset_path("tuv_certified.jpeg"), 456, 626, 98, 56)

    pdf._set_fill_color(*header_color)
    pdf._draw_text("Republic of the Philippines", text_x, 678, size=11.0, bold=False)
    pdf._draw_text("BOHOL ISLAND STATE UNIVERSITY", text_x, 664, size=12.0, bold=False)
    pdf._draw_text("Cogtong, Candijay, 6312, Bohol, Philippines", text_x, 650, size=10.2, bold=False)
    pdf._draw_text("Office of the College of Sciences", text_x, 636, size=10.8, bold=False)
    pdf._draw_text("Balance | Integrity | Stewardship | Uprightness", text_x, 622, size=10.0, bold=False)
    pdf.cursor_y = min(pdf.cursor_y, 552)


def _build_individual_faculty_report_styled_pdf(teacher, period, ifer):
    ifer = ifer or {}
    teacher_name = teacher.get_full_name() or teacher.username
    period_semester = period.get_semester_display() if period else "N/A"
    period_academic_year = (getattr(period, "academic_year", "") or "").strip() if period else ""
    period_label = f"{period_semester} / {period_academic_year}" if period_academic_year else period_semester

    profile, _ = UserProfile.objects.get_or_create(user=teacher)
    department_name = (getattr(profile.department, "name", "") or "").strip()
    college_name = (getattr(profile.college, "name", "") or "").strip()
    department_college = " / ".join(part for part in [department_name, college_name] if part) or "N/A"
    faculty_rank = profile.get_faculty_rank_display() if getattr(profile, "faculty_rank", "") else "N/A"

    total_students = int(ifer.get("total_students") or 0)
    total_weighted_set_score = float(ifer.get("total_weighted_set_score") or 0.0)
    set_rating = float(ifer.get("overall_set_rating") or 0.0)
    sef_rating = float(ifer.get("sef_rating") or 0.0)
    development_plan = _development_plan_for_teacher(teacher, period)
    areas_for_improvement = (
        development_plan.areas_for_improvement if development_plan and development_plan.status == "submitted" else ""
    )
    development_activities = (
        development_plan.development_activities if development_plan and development_plan.status == "submitted" else ""
    )
    action_plan = development_plan.action_plan if development_plan and development_plan.status == "submitted" else ""
    chairperson_name = ""
    if development_plan and development_plan.chairperson:
        chairperson_name = development_plan.chairperson.get_full_name() or development_plan.chairperson.username
    submitted_date = (
        development_plan.submitted_at.strftime("%Y-%m-%d")
        if development_plan and development_plan.submitted_at
        else ""
    )
    title_color = (0x17 / 255.0, 0x36 / 255.0, 0x5D / 255.0)
    heading_color = (0.0, 0.0, 0.0)
    text_color = (0.0, 0.0, 0.0)
    muted_color = (0x4B / 255.0, 0x55 / 255.0, 0x63 / 255.0)
    border_color = (0.0, 0.0, 0.0)
    report_font_size = 12.0
    section_font_size = 12.0
    table_font_size = 9.4
    weighted_set_text = _format_report_numeric(
        total_weighted_set_score,
        decimals=2,
        use_grouping=True,
        trim_trailing=True,
    )

    summary_rows = []
    for row in ifer.get("rows") or []:
        offering = row.get("offering")
        year_level = (getattr(offering, "year_level", "") or "").strip()
        section = (getattr(offering, "section", "") or "").strip()
        year_section = f"{year_level}{section}" if (year_level or section) else "-"
        summary_rows.append(
            [
                str(row.get("seq", "")),
                getattr(offering, "course_code", ""),
                year_section,
                str(int(row.get("num_students") or 0)),
                _format_report_numeric(
                    row.get("avg_set_rating"),
                    decimals=2,
                    trim_trailing=True,
                ),
                _format_report_numeric(
                    row.get("weighted_set_score"),
                    decimals=2,
                    use_grouping=True,
                    trim_trailing=True,
                ),
            ]
        )
    summary_rows.append(
        [
            "",
            "",
            "",
            "",
            "TOTAL",
            _format_report_numeric(
                total_weighted_set_score,
                decimals=2,
                use_grouping=True,
                trim_trailing=True,
            ),
        ]
    )

    feedback_base_qs = Feedback.objects.filter(teacher=teacher)
    if period:
        feedback_base_qs = feedback_base_qs.filter(period=period)
    student_feedback_qs = feedback_base_qs.filter(evaluator_role="student")
    supervisor_feedback_qs = feedback_base_qs.filter(evaluator_role="supervisor")
    student_sentiment = _build_sentiment_summary(student_feedback_qs)
    supervisor_sentiment = _build_sentiment_summary(supervisor_feedback_qs)
    overall_sentiment = _build_sentiment_summary(feedback_base_qs)
    comments = _collect_all_anonymous_comments(feedback_base_qs)

    pdf = _StyledPdfCanvas(
        left_margin=72,
        right_margin=72,
        top_y=756,
        bottom_margin=72,
        page_header=_draw_bisu_report_header,
    )
    full_width = pdf.content_width
    half_width = full_width / 2.0
    summary_widths = [38, 76, 74, 80, 96, 104]

    pdf.write_line("A. Faculty Information", size=section_font_size, bold=True, leading=18, color=heading_color)
    pdf.add_space(2)
    for label, value in [
        ("Name of Faculty Evaluated", teacher_name),
        ("Department/College", department_college),
        ("Current Faculty Rank", faculty_rank),
        ("Semester/Term & Academic Year", period_label),
    ]:
        pdf.write_label_value_line(
            label,
            value,
            size=report_font_size,
            leading=18,
            indent=5,
            colon_offset=186,
            value_offset=206,
            bold_value=False,
        )
    pdf.add_space(22)

    pdf.write_line("B. Summary of Average SET Rating", size=section_font_size, bold=True, leading=16, color=heading_color)
    pdf.add_space(3)
    pdf.write_wrapped(
        (
            "Computation:\n"
            "Step 1. Get the average SET rating for each class.\n"
            "Step 2. Multiply the number of students in each class with its average SET rating to get the Weighted SET Score per class.\n"
            "Step 3. Get the total number of students and the weighted SET score."
        ),
        size=report_font_size,
        leading=14,
        color=text_color,
    )
    pdf.add_space(5)
    pdf.draw_table(
        headers=[
            "(1)\nSeq",
            "(2)\nCourse Code",
            "(3)\nYear/Section",
            "(4)\nNo. of Students",
            "(5)\nAverage SET Rating",
            "(3x4)\nWeighted SET Score",
        ],
        rows=summary_rows,
        col_widths=summary_widths,
        font_size=table_font_size,
        header_bold=True,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
        bold_rows=[max(len(summary_rows) - 1, 0)],
    )
    pdf.add_space(8)

    pdf.write_line("C. SET and SEF Ratings", size=section_font_size, bold=True, leading=16, color=heading_color)
    pdf.add_space(3)
    pdf.write_wrapped(
        (
            "Computation: Calculate the overall SET Rating by dividing the total Weighted SET Score "
            f"by the total numbers of students. The total weighted value is {weighted_set_text} "
            f"while the total number of students is {total_students}. Therefore, "
            f"{weighted_set_text} / {total_students or 1} = {set_rating:.2f}"
        ),
        size=report_font_size,
        leading=13,
        color=text_color,
    )
    pdf.add_space(5)
    pdf.draw_table(
        headers=["", "SET Rating", "*SEF Rating"],
        rows=[["OVERALL RATING", f"{set_rating:.2f}", f"{sef_rating:.2f}"]],
        col_widths=[full_width / 3.0, full_width / 3.0, full_width / 3.0],
        font_size=report_font_size,
        header_bold=False,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
    )
    pdf.add_space(12)

    pdf.write_line("D. Sentiment Summary", size=section_font_size, bold=True, leading=16, color=heading_color)
    pdf.add_space(4)
    pdf.draw_table(
        headers=["Source", "Total", "Positive", "Negative", "Positivity Rate"],
        rows=[
            [
                "Student (SET)",
                str(student_sentiment["total"]),
                str(student_sentiment["positive"]),
                str(student_sentiment["negative"]),
                f"{student_sentiment['positive_rate']:.2f}%",
            ],
            [
                "Supervisor (SEF)",
                str(supervisor_sentiment["total"]),
                str(supervisor_sentiment["positive"]),
                str(supervisor_sentiment["negative"]),
                f"{supervisor_sentiment['positive_rate']:.2f}%",
            ],
            [
                "Overall",
                str(overall_sentiment["total"]),
                str(overall_sentiment["positive"]),
                str(overall_sentiment["negative"]),
                f"{overall_sentiment['positive_rate']:.2f}%",
            ],
        ],
        col_widths=[124, 55, 65, 65, 123],
        font_size=9.5,
        header_bold=True,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=4.5,
    )
    pdf.add_space(5)
    pdf.write_line(
        f"Average sentiment confidence: {overall_sentiment['avg_confidence']:.2f}",
        size=report_font_size,
        leading=14,
        color=text_color,
    )
    pdf.add_space(12)

    pdf.write_line("E. Summary of Qualitative Comments and Suggestions", size=section_font_size, bold=True, leading=16, color=heading_color)
    pdf.add_space(4)
    if comments:
        for idx, comment in enumerate(comments, start=1):
            pdf.write_wrapped(
                f"{idx}. {comment}",
                size=report_font_size,
                leading=13,
                color=text_color,
                indent=10,
            )
    else:
        pdf.write_line("No comments available.", size=report_font_size, leading=14, color=muted_color)
    pdf.add_space(10)

    pdf.write_line("Prepared by: ", size=report_font_size, leading=14, color=text_color)
    pdf.add_space(2)
    pdf.draw_table(
        headers=None,
        rows=[
            ["Signature of Staff", ":", ""],
            ["Name of Staff", ":", ""],
            ["Date", ":", ""],
        ],
        col_widths=[200, 18, full_width - 218],
        font_size=report_font_size,
        header_bold=True,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
        bold_rows=[0, 1, 2],
    )
    pdf.add_space(8)
    pdf.write_line("Reviewed by:", size=report_font_size, leading=14, color=text_color)
    pdf.add_space(2)
    pdf.draw_table(
        headers=None,
        rows=[
            ["Signature of Authorized Official", ":", ""],
            ["Name of Authorized Official", ":", ""],
            ["Date", ":", ""],
        ],
        col_widths=[200, 18, full_width - 218],
        font_size=report_font_size,
        header_bold=True,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
        bold_rows=[0, 1, 2],
    )
    pdf.add_space(14)

    pdf.page_break()
    pdf.write_center_line(
        "FACULTY EVALUATION AND DEVELOPMENT",
        size=14,
        bold=True,
        leading=17,
        color=title_color,
    )
    pdf.write_center_line(
        "ACKNOWLEDMENT FORM",
        size=14,
        bold=True,
        leading=18,
        color=title_color,
    )
    pdf.add_space(6)
    pdf.write_line("A.FACULTY MEMBER INFORMATION", size=section_font_size, bold=True, leading=16, color=heading_color)
    pdf.write_label_value_line("Name of Faculty", teacher_name, size=report_font_size, leading=14, color=text_color)
    pdf.write_label_value_line("Department/College", department_college, size=report_font_size, leading=14, color=text_color)
    pdf.write_label_value_line("Current Faculty Rank", faculty_rank, size=report_font_size, leading=14, color=text_color)
    pdf.write_label_value_line("Semester/Term & Academic Year", period_label, size=report_font_size, leading=14, color=text_color)
    pdf.add_space(8)
    pdf.write_line("B. FACULTY EVALUATION SUMMARY", size=section_font_size, bold=True, leading=16, color=heading_color)
    pdf.draw_table(
        headers=["Overall Rating"],
        rows=[[""]],
        col_widths=[full_width],
        font_size=report_font_size,
        header_bold=False,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
    )
    pdf.draw_table(
        headers=["Student Evaluation of Instructors (SEI)", "Supervisor's Evaluation of Faculty (SAF)"],
        rows=[[f"{set_rating:.2f}", f"{sef_rating:.2f}"]],
        col_widths=[half_width, half_width],
        font_size=report_font_size,
        header_bold=False,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
    )
    pdf.add_space(8)
    pdf.write_wrapped(
        "C. Development Plan (to be jointly accomplished by the Supervisor and Faculty)",
        size=section_font_size,
        bold=True,
        leading=16,
        color=heading_color,
    )
    pdf.add_space(2)
    pdf.draw_table(
        headers=["Areas for Improvement"],
        rows=[
            [areas_for_improvement or "-"],
            ["Proposed Learning and Development Activities"],
            [development_activities or "-"],
            ["Action Plan"],
            [action_plan or "-"],
        ],
        col_widths=[full_width],
        font_size=report_font_size,
        header_bold=False,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
    )
    pdf.add_space(8)
    pdf.write_wrapped(
        (
            "I acknowledge that I have received and reviewed the faculty evaluation conducted for the period "
            "mentioned above. I understand that my signature below does not necessarily indicate agreement with "
            "the evaluation but confirms that I have been given the opportunity to discuss it with my supervisor."
        ),
        size=report_font_size,
        leading=14,
        color=text_color,
    )
    pdf.add_space(10)
    pdf.draw_table(
        headers=["SUPERVISOR"],
        rows=[[""]],
        col_widths=[full_width],
        font_size=report_font_size,
        header_bold=True,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
    )
    pdf.draw_table(
        headers=["Signature", ":", ""],
        rows=[
            ["Name", ":", chairperson_name],
            ["Date Signed", ":", submitted_date],
        ],
        col_widths=[120, 24, full_width - 144],
        font_size=report_font_size,
        header_bold=False,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
    )
    pdf.add_space(6)
    pdf.draw_table(
        headers=["FACULTY"],
        rows=[[""]],
        col_widths=[full_width],
        font_size=report_font_size,
        header_bold=True,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
    )
    pdf.draw_table(
        headers=["Signature", ":", ""],
        rows=[
            ["Name", ":", ""],
            ["Date Signed", ":", ""],
        ],
        col_widths=[120, 24, full_width - 144],
        font_size=report_font_size,
        header_bold=False,
        text_color=text_color,
        border_color=border_color,
        line_width=0.5,
        cell_padding=5.0,
    )

    return pdf.build()


def _build_pdf_from_lines(lines, lines_per_page=50):
    logical_pages = []
    current_page = []
    for line in lines:
        if line == "\f":
            logical_pages.append(current_page)
            current_page = []
            continue
        current_page.append(line)
    logical_pages.append(current_page)

    pages = []
    for logical_page in logical_pages:
        if not logical_page:
            pages.append([""])
            continue
        pages.extend(
            [logical_page[i : i + lines_per_page] for i in range(0, len(logical_page), lines_per_page)]
        )
    if not pages:
        pages = [["No data available"]]

    objects = {}
    next_obj_id = 1
    catalog_id = next_obj_id
    next_obj_id += 1
    pages_id = next_obj_id
    next_obj_id += 1
    font_id = next_obj_id
    next_obj_id += 1

    objects[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>"

    page_ids = []
    for page_lines in pages:
        content_commands = ["BT", "/F1 9 Tf", "12 TL", "42 760 Td"]
        for index, line in enumerate(page_lines):
            escaped_line = _sanitize_pdf_text(line)
            if index == 0:
                content_commands.append(f"({escaped_line}) Tj")
            else:
                content_commands.append("T*")
                content_commands.append(f"({escaped_line}) Tj")
        content_commands.append("ET")

        content_stream = "\n".join(content_commands).encode("latin-1", "replace")
        content_id = next_obj_id
        next_obj_id += 1
        objects[content_id] = (
            b"<< /Length "
            + str(len(content_stream)).encode("ascii")
            + b" >>\nstream\n"
            + content_stream
            + b"\nendstream"
        )

        page_id = next_obj_id
        next_obj_id += 1
        page_ids.append(page_id)
        objects[page_id] = (
            f"<< /Type /Page /Parent {pages_id} 0 R "
            f"/MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")

    pages_kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
    objects[pages_id] = f"<< /Type /Pages /Kids [{pages_kids}] /Count {len(page_ids)} >>".encode("ascii")
    objects[catalog_id] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")

    output = io.BytesIO()
    output.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

    offsets = [0]
    for obj_id in range(1, next_obj_id):
        offsets.append(output.tell())
        output.write(f"{obj_id} 0 obj\n".encode("ascii"))
        output.write(objects[obj_id])
        output.write(b"\nendobj\n")

    xref_start = output.tell()
    output.write(f"xref\n0 {next_obj_id}\n".encode("ascii"))
    output.write(b"0000000000 65535 f \n")
    for obj_id in range(1, next_obj_id):
        output.write(f"{offsets[obj_id]:010d} 00000 n \n".encode("ascii"))

    output.write(
        (
            f"trailer\n<< /Size {next_obj_id} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{xref_start}\n%%EOF"
        ).encode("ascii")
    )
    return output.getvalue()


def _excel_cell_xml(value, style_id=None, merge_across=0):
    attrs = []
    if style_id:
        attrs.append(f'ss:StyleID="{html.escape(str(style_id))}"')
    if merge_across:
        attrs.append(f'ss:MergeAcross="{int(merge_across)}"')
    attr_text = f" {' '.join(attrs)}" if attrs else ""
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, (int, float)):
        return f"<Cell{attr_text}><Data ss:Type=\"Number\">{value}</Data></Cell>"
    return f"<Cell{attr_text}><Data ss:Type=\"String\">{html.escape(str(value) if value is not None else '')}</Data></Cell>"


def _excel_column_widths(headers, rows):
    table_rows = [list(headers or [])] + [list(row or []) for row in (rows or [])]
    column_count = max((len(row) for row in table_rows), default=1)
    widths = []
    for column_index in range(column_count):
        values = [
            str(row[column_index] if column_index < len(row) and row[column_index] is not None else "")
            for row in table_rows
        ]
        max_len = max((len(value) for value in values), default=8)
        has_long_text = any(len(value) > 70 for value in values)
        if has_long_text and column_index == column_count - 1:
            width = 330
        else:
            width = min(max(max_len * 7, 58), 180)
        widths.append(width)
    return widths


def _build_excel_xml(sheet_name, title, subtitle, headers, rows):
    safe_sheet_name = "".join(ch for ch in sheet_name if ch not in "[]:*?/\\")[:31] or "Report"
    column_widths = _excel_column_widths(headers, rows)
    merge_count = max(len(column_widths) - 1, 0)
    parts = [
        "<?xml version=\"1.0\"?>",
        "<?mso-application progid=\"Excel.Sheet\"?>",
        "<Workbook xmlns=\"urn:schemas-microsoft-com:office:spreadsheet\"",
        " xmlns:o=\"urn:schemas-microsoft-com:office:office\"",
        " xmlns:x=\"urn:schemas-microsoft-com:office:excel\"",
        " xmlns:ss=\"urn:schemas-microsoft-com:office:spreadsheet\"",
        " xmlns:html=\"http://www.w3.org/TR/REC-html40\">",
        "<DocumentProperties xmlns=\"urn:schemas-microsoft-com:office:office\">",
        "<Author>BISU Instructor Evaluation System</Author>",
        f"<Created>{datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')}</Created>",
        "</DocumentProperties>",
        "<Styles>",
        '<Style ss:ID="Default" ss:Name="Normal">',
        '<Alignment ss:Vertical="Top" ss:WrapText="1"/>',
        '<Font ss:FontName="Calibri" ss:Size="11"/>',
        "</Style>",
        '<Style ss:ID="Title">',
        '<Alignment ss:Horizontal="Center" ss:Vertical="Center" ss:WrapText="1"/>',
        '<Font ss:FontName="Calibri" ss:Size="16" ss:Bold="1"/>',
        "</Style>",
        '<Style ss:ID="Subtitle">',
        '<Alignment ss:Horizontal="Center" ss:Vertical="Center" ss:WrapText="1"/>',
        '<Font ss:FontName="Calibri" ss:Size="11"/>',
        "</Style>",
        '<Style ss:ID="Generated">',
        '<Alignment ss:Horizontal="Center" ss:Vertical="Center" ss:WrapText="1"/>',
        '<Font ss:FontName="Calibri" ss:Size="9" ss:Color="#666666"/>',
        "</Style>",
        '<Style ss:ID="Header">',
        '<Alignment ss:Horizontal="Center" ss:Vertical="Center" ss:WrapText="1"/>',
        '<Font ss:FontName="Calibri" ss:Size="11" ss:Bold="1" ss:Color="#FFFFFF"/>',
        '<Interior ss:Color="#81007B" ss:Pattern="Solid"/>',
        '<Borders><Border ss:Position="Bottom" ss:LineStyle="Continuous" ss:Weight="1" ss:Color="#5B0057"/></Borders>',
        "</Style>",
        '<Style ss:ID="Section">',
        '<Alignment ss:Vertical="Center" ss:WrapText="1"/>',
        '<Font ss:FontName="Calibri" ss:Size="12" ss:Bold="1" ss:Color="#17365D"/>',
        '<Interior ss:Color="#EEF2F7" ss:Pattern="Solid"/>',
        "</Style>",
        '<Style ss:ID="Text">',
        '<Alignment ss:Vertical="Top" ss:WrapText="1"/>',
        '<Font ss:FontName="Calibri" ss:Size="11"/>',
        '<Borders><Border ss:Position="Bottom" ss:LineStyle="Continuous" ss:Weight="1" ss:Color="#E5E7EB"/></Borders>',
        "</Style>",
        '<Style ss:ID="Number">',
        '<Alignment ss:Horizontal="Right" ss:Vertical="Top" ss:WrapText="1"/>',
        '<Font ss:FontName="Calibri" ss:Size="11"/>',
        '<Borders><Border ss:Position="Bottom" ss:LineStyle="Continuous" ss:Weight="1" ss:Color="#E5E7EB"/></Borders>',
        "</Style>",
        "</Styles>",
        f"<Worksheet ss:Name=\"{html.escape(safe_sheet_name)}\">",
        "<Table>",
    ]
    for width in column_widths:
        parts.append(f'<Column ss:AutoFitWidth="0" ss:Width="{width}"/>')

    if title:
        parts.append(f'<Row ss:Height="28">{_excel_cell_xml(title, "Title", merge_count)}</Row>')
    if subtitle:
        parts.append(f'<Row ss:Height="22">{_excel_cell_xml(subtitle, "Subtitle", merge_count)}</Row>')
    parts.append(
        f'<Row ss:Height="20">{_excel_cell_xml("Generated: " + datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "Generated", merge_count)}</Row>'
    )
    parts.append("<Row></Row>")

    header_cells = "".join(_excel_cell_xml(header, "Header") for header in headers)
    parts.append(f'<Row ss:Height="24">{header_cells}</Row>')

    for row in rows:
        is_section_row = len(row) == 1 and str(row[0] if row else "").strip()
        if is_section_row:
            row_cells = _excel_cell_xml(row[0], "Section", merge_count)
            parts.append(f'<Row ss:Height="22">{row_cells}</Row>')
            continue
        row_cells = "".join(
            _excel_cell_xml(value, "Number" if isinstance(value, (int, float)) and not isinstance(value, bool) else "Text")
            for value in row
        )
        parts.append(f'<Row ss:AutoFitHeight="1">{row_cells}</Row>')

    if not rows:
        parts.append(f'<Row>{_excel_cell_xml("No rows available", "Text", merge_count)}</Row>')

    parts.extend(
        [
            "</Table>",
            "<WorksheetOptions xmlns=\"urn:schemas-microsoft-com:office:excel\">",
            "<PageSetup>",
            '<Layout x:Orientation="Landscape"/>',
            '<Header x:Margin="0.3"/>',
            '<Footer x:Margin="0.3"/>',
            '<PageMargins x:Bottom="0.5" x:Left="0.4" x:Right="0.4" x:Top="0.5"/>',
            "</PageSetup>",
            "<FitToPage/>",
            "<Print><FitWidth>1</FitWidth><FitHeight>0</FitHeight><ValidPrinterInfo/></Print>",
            "<FreezePanes/>",
            "<FrozenNoSplit/>",
            "<SplitHorizontal>4</SplitHorizontal>",
            "<TopRowBottomPane>4</TopRowBottomPane>",
            "<ActivePane>2</ActivePane>",
            "</WorksheetOptions>",
            "</Worksheet>",
            "</Workbook>",
        ]
    )
    return "\n".join(parts)


def _upsert_questionnaire_set(evaluator_type, records, default_section_descriptions=None):
    if default_section_descriptions is None:
        default_section_descriptions = {}

    used_ids = []

    for row in records:
        section = row.get("section", "").strip()
        section_description = row.get("section_description", "").strip()
        if not section_description:
            section_description = default_section_descriptions.get(section, "")

        candidates = QuestionnaireQuestion.objects.filter(
            evaluator_type=evaluator_type,
            order=row["order"],
        ).order_by("id")

        if candidates.exists():
            obj = candidates.first()
            obj.section = section
            obj.section_description = section_description
            obj.text = row["text"].strip()
            obj.verification_guide = row.get("verification_guide", "").strip()
            obj.is_active = True
            obj.save()

            extra_ids = list(candidates.values_list("id", flat=True))[1:]
            if extra_ids:
                QuestionnaireQuestion.objects.filter(id__in=extra_ids).update(is_active=False)
        else:
            obj = QuestionnaireQuestion.objects.create(
                evaluator_type=evaluator_type,
                section=section,
                section_description=section_description,
                text=row["text"].strip(),
                verification_guide=row.get("verification_guide", "").strip(),
                order=row["order"],
                is_active=True,
            )

        used_ids.append(obj.id)

    return used_ids


def home(request):
    if not request.user.is_authenticated:
        return render(request, "landing.html")

    role = role_of(request.user)

    if role == "student":
        return redirect("student_dashboard")
    if role == "teacher":
        return redirect("teacher_dashboard")
    if role == "admin":
        return redirect("admin_dashboard")
    if role == "superadmin":
        return redirect("superadmin_dashboard")
    if role == "supervisor":
        return redirect("supervisor_dashboard")

    return render(request, "no_role.html")


@login_required
def user_profile(request):
    return _render_user_profile(request)


def _render_user_profile(request, forced_role=None, redirect_name="user_profile"):
    role = role_of(request.user) or "student"
    effective_role = forced_role or role
    profile, _ = UserProfile.objects.get_or_create(
        user=request.user,
    )
    role_display = _profile_role_display(request.user, preferred_role=effective_role)

    post_action = request.POST.get("action") if request.method == "POST" else ""
    profile_post = request.POST if post_action == "update_profile" else None
    password_post = request.POST if post_action == "change_password" else None

    form = UserProfileUpdateForm(
        profile_post,
        user=request.user,
        profile=profile,
        role_display=role_display,
    )
    password_form = PasswordChangeForm(request.user, password_post)

    if post_action == "update_profile" and form.is_valid():
        form.save()
        messages.success(request, "Profile updated successfully.")
        return redirect(redirect_name)

    if post_action == "change_password" and password_form.is_valid():
        user = password_form.save()
        update_session_auth_hash(request, user)
        messages.success(request, "Password changed successfully.")
        return redirect(redirect_name)

    first_name = (request.user.first_name or "").strip()
    last_name = (request.user.last_name or "").strip()
    full_name = f"{first_name} {last_name}".strip() or request.user.username
    initials = (first_name[:1] + last_name[:1]).upper()
    if not initials:
        initials = request.user.username[:2].upper()

    return render(
        request,
        "profile/user_profile.html",
        {
            "active": "profile",
            "form": form,
            "password_form": password_form,
            "show_password_modal": post_action == "change_password" and password_form.errors,
            "base_template": _base_template_for_role(effective_role),
            "role_label": role_display,
            "profile_full_name": full_name,
            "profile_initials": initials,
            "profile_college": profile.college.name if profile.college else "-",
            "profile_department": profile.department.name if profile.department else "-",
            "profile_course": profile.course.name if profile.course else "-",
            "profile_student_id": profile.student_id or "",
            "profile_date_joined": request.user.date_joined,
        },
    )


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_profile(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")
    return _render_user_profile(request, forced_role="teacher", redirect_name="teacher_profile")


def signup(request):
    form = SignUpForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user)
        return redirect("home")

    return render(request, "registration/signup.html", {"form": form})


def signup_email_role(request):
    email = (request.GET.get("email") or "").strip().lower()
    payload = {
        "role": "",
        "is_authorized": False,
        "is_registered": False,
    }

    if not email:
        return JsonResponse(payload)

    allowed = AllowedEmail.objects.filter(email__iexact=email).first()
    if not allowed:
        return JsonResponse(payload)

    payload["role"] = (allowed.allowed_type or "").strip().lower()
    payload["is_authorized"] = True
    payload["is_registered"] = bool(allowed.is_registered)
    return JsonResponse(payload)


def signup_departments(request):
    college_id = (request.GET.get("college_id") or "").strip()
    rows = []
    if college_id.isdigit():
        rows_qs = AcademicDepartment.objects.filter(college_id=int(college_id))
        if request.user.is_authenticated:
            if role_of(request.user) == "admin":
                actor_college = _admin_actor_college(request.user)
                if actor_college:
                    rows_qs = rows_qs.filter(college_id=actor_college.id)
                else:
                    rows_qs = rows_qs.none()
        rows = list(rows_qs.order_by("name").values("id", "name", "code"))
    return JsonResponse({"results": rows})


def signup_courses(request):
    department_id = (request.GET.get("department_id") or "").strip()
    rows = []
    if department_id.isdigit():
        rows_qs = AcademicCourse.objects.filter(department_id=int(department_id))
        if request.user.is_authenticated:
            if role_of(request.user) == "admin":
                actor_college = _admin_actor_college(request.user)
                if actor_college:
                    rows_qs = rows_qs.filter(department__college=actor_college)
                else:
                    rows_qs = rows_qs.none()
        rows = list(rows_qs.order_by("name").values("id", "name", "code"))
    return JsonResponse({"results": rows})


@login_required
def csv_template_download(request, template_type):
    templates = {
        "student-import": {
            "filename": "student_import_template.csv",
            "rows": [
                ["student_id"],
                ["2023-0001"],
                ["2023-0002"],
            ],
        },
        "allowed-emails": {
            "filename": "authorized_email_template.csv",
            "rows": [
                ["email", "allowed_type"],
                ["student1@bisu.edu.ph", "student"],
                ["teacher1@bisu.edu.ph", "teacher"],
                ["secretary@bisu.edu.ph", "admin"],
            ],
        },
        "subject-catalog": {
            "filename": "subject_catalog_template.csv",
            "rows": [
                ["course_code", "curriculum_name", "year_level", "semester", "subject_code", "subject_title"],
                ["BSCS", "BS Computer Science 2023 Curriculum", "1", "1", "CC111", "Introduction to Computing"],
                ["BSCS", "BS Computer Science 2023 Curriculum", "1", "1", "CC112", "Fundamentals of Programming"],
            ],
        },
        "faculty-workload": {
            "filename": "faculty_workload_template.csv",
            "rows": [
                ["subject_code", "course", "year_level", "section"],
                ["CS101", "BS Computer Science", "1", "1A"],
                ["ES101", "BS Environmental Science", "1", "1B"],
            ],
        },
    }
    template = templates.get((template_type or "").strip().lower())
    if not template:
        return HttpResponse("Unknown CSV template.", status=404)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{template["filename"]}"'
    writer = csv.writer(response)
    writer.writerows(template["rows"])
    return response


@login_required
@role_required("student")
def student_dashboard(request):
    if role_of(request.user) != "student":
        return redirect("home")

    open_periods = _sort_periods(EvaluationPeriod.objects.filter(is_open=True))
    period = open_periods[0] if open_periods else None

    if request.method == "POST" and (request.POST.get("action") == "enroll_code" or request.POST.get("code")):
        code_value = (request.POST.get("code") or "").strip().upper()

        code = (
            EvaluationCode.objects.filter(
                code_value__iexact=code_value,
                is_active=True,
            )
            .select_related("offering", "period")
            .first()
        )

        if not code:
            messages.error(request, "Invalid or inactive code.")
            return redirect("student_dashboard")

        if not code.period.is_open:
            messages.error(request, "Evaluation period is closed.")
            return redirect("student_dashboard")

        enrollment, created = StudentEnrollment.objects.get_or_create(
            student=request.user,
            offering=code.offering,
            period=code.period,
        )
        if created:
            messages.success(request, "Subject added successfully!")
        elif enrollment.is_submitted:
            messages.warning(request, "You already submitted this subject for the selected period.")
        else:
            messages.info(request, "This subject is already in your evaluation list.")
        return redirect("student_dashboard")

    submission_history = list(
        Feedback.objects.filter(
            student=request.user,
            evaluator_role="student",
        )
        .select_related("offering", "period", "teacher")
        .order_by("-created_at")
    )
    submission_count = len(submission_history)
    latest_submission = submission_history[0] if submission_history else None
    submission_period_groups = []
    submission_period_groups_by_key = {}
    for submission in submission_history:
        period_key = submission.period_id or "none"
        if period_key not in submission_period_groups_by_key:
            group = {
                "period": submission.period,
                "period_label": submission.period.display_label if submission.period else "No Period",
                "items": [],
                "count": 0,
            }
            submission_period_groups_by_key[period_key] = group
            submission_period_groups.append(group)
        submission_period_groups_by_key[period_key]["items"].append(submission)
        submission_period_groups_by_key[period_key]["count"] += 1

    enrollments_qs = StudentEnrollment.objects.filter(
        student=request.user,
        is_submitted=False,
    ).select_related("offering", "offering__teacher", "period")
    pending_count = enrollments_qs.count()
    available_pending_count = enrollments_qs.filter(period__is_open=True).count()
    enrollments = enrollments_qs.order_by(
        "-period__is_open",
        "-period__start_date",
        "-period__id",
        "offering__subject__subject_code",
        "offering__id",
    )
    enrollment_pagination = _paginate(request, list(enrollments), page_param="pending_page")

    return render(
        request,
        "student/student_dashboard.html",
        {
            "active": "dashboard",
            "period": period,
            "open_periods": open_periods,
            "open_period_count": len(open_periods),
            "submission_history": submission_history,
            "submission_period_groups": submission_period_groups,
            "submission_count": submission_count,
            "latest_submission": latest_submission,
            "pending_count": pending_count,
            "available_pending_count": available_pending_count,
            "enrollments": enrollment_pagination["rows"],
            **_prefixed_pagination_context(enrollment_pagination, "pending"),
        },
    )


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_dashboard(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    available_periods = _teacher_available_periods(request.user)
    selected_period, selected_year, selected_semester = _select_period_from_list(available_periods, request)
    year_options, semester_options = _period_filter_options(available_periods)

    context = _teacher_code_overview(request.user, period=selected_period)
    period = context["period"]

    report_release = (
        EvaluationReportRelease.objects.filter(
            teacher=request.user,
            period=period,
        ).select_related("sent_by")
        .first()
        if period
        else None
    )

    can_view_ratings = bool(period and report_release)
    context["dashboard_comments"] = []
    if can_view_ratings:
        set_qs = Feedback.objects.filter(
            teacher=request.user,
            evaluator_role="student",
            period=period,
            computed_rating__gt=0,
        )
        sef_qs = Feedback.objects.filter(
            teacher=request.user,
            evaluator_role="supervisor",
            period=period,
            computed_rating__gt=0,
        )
        context["overall_set_rating"] = set_qs.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
        context["overall_sef_rating"] = sef_qs.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
        context["set_responses"] = set_qs.count()
        context["sef_responses"] = sef_qs.count()
        context["rating_status_message"] = ""
        context["dashboard_comments"] = _collect_all_anonymous_comments(set_qs)
    elif not period:
        context["overall_set_rating"] = None
        context["overall_sef_rating"] = None
        context["set_responses"] = 0
        context["sef_responses"] = 0
        context["class_rating_chart_labels"] = []
        context["class_rating_chart_values"] = []
        context["class_rating_chart_responses"] = []
        context["rating_status_message"] = (
            "Ratings are not available yet. No active evaluation period is open or the period has already ended."
        )
    else:
        context["overall_set_rating"] = None
        context["overall_sef_rating"] = None
        context["set_responses"] = 0
        context["sef_responses"] = 0
        context["class_rating_chart_labels"] = []
        context["class_rating_chart_values"] = []
        context["class_rating_chart_responses"] = []
        context["rating_status_message"] = (
            "Ratings are not available yet. Waiting for the secretary to release your evaluation report."
        )

    context["can_view_ratings"] = can_view_ratings
    context["report_release"] = report_release
    context["selected_academic_year"] = selected_year
    context["selected_semester"] = selected_semester
    context["period_year_options"] = year_options
    context["period_semester_options"] = semester_options
    context["period_options"] = available_periods
    context["selected_period_id"] = str(period.id) if period else ""
    context["active"] = "dashboard"
    return render(request, "teacher/teacher_dashboard.html", context)


@login_required
@role_required("supervisor")
def supervisor_dashboard(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    teachers_qs, assignment_scope, has_assignment_scope, supervisor_type = _supervisor_assigned_teachers(
        request.user,
        period=period,
    )
    teachers = list(teachers_qs)
    supervisor_profile, _ = UserProfile.objects.get_or_create(user=request.user)
    supervisor_course = supervisor_profile.course
    home_college_label = (
        (getattr(supervisor_profile.college, "name", "") or "").strip()
        if supervisor_profile.college
        else ""
    )

    feedback_history_qs = Feedback.objects.filter(
        student=request.user,
        evaluator_role="supervisor",
    ).select_related("teacher", "period", "evaluation_course")

    feedback_qs = feedback_history_qs.filter(teacher__in=teachers)
    if supervisor_type != "dean" and supervisor_course:
        feedback_qs = feedback_qs.filter(
            Q(evaluation_course=supervisor_course)
            | Q(evaluation_course__isnull=True, student__userprofile__course=supervisor_course)
        )

    if period:
        feedback_qs = feedback_qs.filter(period=period)
    else:
        feedback_qs = feedback_qs.none()

    latest_submission = feedback_qs.order_by("-created_at").first()

    scoped_submitted_qs = Feedback.objects.filter(
        evaluator_role="supervisor",
        teacher__in=teachers,
    ).select_related("teacher", "period", "evaluation_course", "student__userprofile")
    if period:
        scoped_submitted_qs = scoped_submitted_qs.filter(period=period)
    else:
        scoped_submitted_qs = scoped_submitted_qs.none()
    if supervisor_type != "dean" and supervisor_course:
        scoped_submitted_qs = scoped_submitted_qs.filter(
            Q(evaluation_course=supervisor_course)
            | Q(evaluation_course__isnull=True, student__userprofile__course=supervisor_course)
        )
    else:
        scoped_submitted_qs = scoped_submitted_qs.filter(student=request.user)

    latest_by_teacher = {}
    for fb in scoped_submitted_qs.order_by("-created_at"):
        feedback_course_id = _feedback_evaluation_course_id(fb)
        key = (fb.teacher_id, feedback_course_id) if supervisor_type != "dean" else (fb.teacher_id, None)
        if key not in latest_by_teacher:
            latest_by_teacher[key] = fb

    rows = []
    for teacher in teachers:
        evaluation_course = _supervisor_evaluation_course_for_teacher(request.user, teacher, period)
        evaluation_course_id = evaluation_course.id if evaluation_course else None
        latest_key = (teacher.id, evaluation_course_id) if supervisor_type != "dean" else (teacher.id, None)
        latest = latest_by_teacher.get(latest_key)
        profile = getattr(teacher, "userprofile", None)
        rows.append(
            {
                "teacher": teacher,
                "is_submitted": latest is not None,
                "score": latest.total_questionnaire_score if latest else None,
                "rating": latest.computed_rating if latest else None,
                "evaluation_scope": str(evaluation_course) if evaluation_course else "",
                "college": (getattr(getattr(profile, "college", None), "name", "") or "").strip(),
                "department": (getattr(getattr(profile, "department", None), "name", "") or "").strip(),
                "course": (getattr(getattr(profile, "course", None), "name", "") or "").strip(),
            }
        )

    pending_rows = [row for row in rows if not row["is_submitted"]]
    submitted_count = len(rows) - len(pending_rows)
    submission_history = [
        {
            "type": "SEF Evaluation",
            "teacher": feedback.teacher,
            "period": feedback.period,
            "score": feedback.total_questionnaire_score,
            "rating": feedback.computed_rating,
            "submitted_at": feedback.created_at,
            "url": "",
            "action_label": "",
        }
        for feedback in feedback_history_qs.order_by("-created_at")
    ]

    submitted_plan_history = []
    if supervisor_type == "chairperson":
        submitted_plan_history = [
            {
                "type": "Development Plan",
                "teacher": plan.teacher,
                "period": plan.period,
                "score": None,
                "rating": None,
                "submitted_at": plan.submitted_at or plan.updated_at,
                "url": (
                    f"{reverse('supervisor_development_plan', args=[plan.teacher_id])}?"
                    + urlencode(
                        {
                            "period": plan.period_id,
                            "next": f"{reverse('supervisor_dashboard')}?view=history&period={plan.period_id}",
                        }
                    )
                    if plan.period_id
                    else reverse("supervisor_development_plan", args=[plan.teacher_id])
                ),
                "download_url": (
                    f"{reverse('supervisor_development_plan_download', args=[plan.teacher_id])}?"
                    + urlencode({"period": plan.period_id})
                    if plan.period_id
                    else ""
                ),
                "annex_c_download_url": (
                    f"{reverse('supervisor_development_plan_download', args=[plan.teacher_id])}?"
                    + urlencode({"period": plan.period_id, "annex": "c"})
                    if plan.period_id
                    else ""
                ),
                "annex_d_download_url": (
                    f"{reverse('supervisor_development_plan_download', args=[plan.teacher_id])}?"
                    + urlencode({"period": plan.period_id, "annex": "d"})
                    if plan.period_id
                    else ""
                ),
                "action_label": "View Plan",
            }
            for plan in FacultyDevelopmentPlan.objects.filter(
                chairperson=request.user,
                status="submitted",
            )
            .select_related("teacher", "period")
            .order_by("-submitted_at", "-updated_at")
        ]
    submitted_approval_history = []
    if supervisor_type == "dean":
        for approval in (
            EvaluationReportApproval.objects.filter(
                approved_by=request.user,
                status="approved",
            )
            .select_related("teacher", "period")
            .order_by("-approved_at", "-updated_at")
        ):
            can_view_approved_report = bool(
                approval.period
                and _teacher_sentiment_analysis_complete(approval.teacher, approval.period)
            )
            submitted_approval_history.append(
                {
                "type": "Report Approval",
                "teacher": approval.teacher,
                "period": approval.period,
                "score": None,
                "rating": None,
                "submitted_at": approval.approved_at or approval.updated_at,
                "url": (
                    f"{reverse('supervisor_view_evaluation_report', args=[approval.teacher_id])}?"
                    + urlencode(
                        {
                            "period": approval.period_id,
                            "next": f"{reverse('supervisor_dashboard')}?view=history&period={approval.period_id}",
                        }
                    )
                    if can_view_approved_report
                    else ""
                ),
                "action_label": "View Report",
            }
            )
    submission_history = sorted(
        submission_history + submitted_plan_history + submitted_approval_history,
        key=lambda item: (item["submitted_at"] is not None, item["submitted_at"] or datetime.min),
        reverse=True,
    )
    latest_submission = submission_history[0] if submission_history else None

    approval_rows = []
    approved_count = 0
    pending_approval_count = 0
    latest_approval = None
    if supervisor_type == "dean":
        approvable_teachers = list(_dean_approvable_teachers(request.user, period))
        viewed_report_keys = _dean_viewed_report_keys(request)
        approval_map = {}
        development_plan_map = {}
        set_result_map = {}
        sef_result_map = {}
        analysis_stats_by_teacher = {}
        if period and approvable_teachers:
            approvable_teacher_ids = [teacher.id for teacher in approvable_teachers]
            approvals = EvaluationReportApproval.objects.filter(
                period=period,
                teacher__in=approvable_teachers,
            ).select_related("approved_by")
            approval_map = {approval.teacher_id: approval for approval in approvals}
            latest_approval = approvals.order_by("-approved_at", "-updated_at").first()
            development_plan_map = {
                plan.teacher_id: plan
                for plan in FacultyDevelopmentPlan.objects.filter(
                    period=period,
                    teacher_id__in=approvable_teacher_ids,
                ).select_related("chairperson")
            }

            set_result_map = {
                row["teacher_id"]: {
                    "overall_set_rating": row["overall_set_rating"],
                    "total_students": row["total_students"],
                }
                for row in (
                    Feedback.objects.filter(
                        teacher_id__in=approvable_teacher_ids,
                        evaluator_role="student",
                        period=period,
                        computed_rating__gt=0,
                    )
                    .values("teacher_id")
                    .annotate(
                        overall_set_rating=Avg("computed_rating"),
                        total_students=Count("id"),
                    )
                )
            }
            sef_result_map = {
                row["teacher_id"]: {
                    "sef_rating": row["sef_rating"],
                    "sef_count": row["sef_count"],
                }
                for row in (
                    Feedback.objects.filter(
                        teacher_id__in=approvable_teacher_ids,
                        evaluator_role="supervisor",
                        period=period,
                        computed_rating__gt=0,
                    )
                    .values("teacher_id")
                    .annotate(
                        sef_rating=Avg("computed_rating"),
                        sef_count=Count("id"),
                    )
                )
            }
            analysis_stats_by_teacher = {
                row["teacher_id"]: row
                for row in (
                    Feedback.objects.filter(
                        teacher_id__in=approvable_teacher_ids,
                        period=period,
                    )
                    .values("teacher_id")
                    .annotate(
                        total=Count("id"),
                        pending=Count("id", filter=_pending_sentiment_filter()),
                    )
                )
            }

        for teacher in approvable_teachers:
            approval = approval_map.get(teacher.id)
            set_result = set_result_map.get(teacher.id, {})
            overall_set_rating = set_result.get("overall_set_rating")
            total_students = int(set_result.get("total_students") or 0)
            sef_result = sef_result_map.get(teacher.id, {})
            sef_rating = sef_result.get("sef_rating")
            supervisor_evaluation_status = _teacher_supervisor_evaluation_status(teacher, period)
            has_supervisor_evaluation = supervisor_evaluation_status["is_complete"]
            required_course_names = _course_names_by_id(supervisor_evaluation_status["required_course_ids"])
            missing_course_names = _course_names_by_id(supervisor_evaluation_status["missing_course_ids"])
            analysis_stats = analysis_stats_by_teacher.get(teacher.id, {})
            total_feedback = int(analysis_stats.get("total") or 0)
            pending_sentiment = int(analysis_stats.get("pending") or 0)
            profile = getattr(teacher, "userprofile", None)
            is_approved = bool(approval and approval.status == "approved")
            development_plan = development_plan_map.get(teacher.id)
            has_development_plan = bool(development_plan and development_plan.status == "submitted")
            is_viewed_for_approval = bool(
                period and _dean_report_view_key(period.id, teacher.id) in viewed_report_keys
            )
            is_collection_complete = _teacher_evaluation_collection_complete(teacher, period)
            is_set_ready = _teacher_set_ready_for_report(teacher, period)
            approval_rows.append(
                {
                    "teacher": teacher,
                    "approval": approval,
                    "is_approved": is_approved,
                    "is_viewed_for_approval": is_viewed_for_approval,
                    "is_collection_complete": is_collection_complete,
                    "is_set_ready": is_set_ready,
                    "development_plan": development_plan,
                    "has_development_plan": has_development_plan,
                    "college": (getattr(getattr(profile, "college", None), "name", "") or "").strip(),
                    "department": (getattr(getattr(profile, "department", None), "name", "") or "").strip(),
                    "course": (getattr(getattr(profile, "course", None), "name", "") or "").strip(),
                    "approval_scope_label": _teacher_home_college_label(teacher),
                    "overall_set_rating": overall_set_rating,
                    "sef_rating": sef_rating,
                    "has_supervisor_evaluation": has_supervisor_evaluation,
                    "required_sef_courses": [
                        required_course_names[course_id]
                        for course_id in sorted(required_course_names)
                    ],
                    "missing_sef_courses": [
                        missing_course_names[course_id]
                        for course_id in sorted(missing_course_names)
                    ],
                    "total_students": total_students,
                    "total_feedback": total_feedback,
                    "pending_sentiment": pending_sentiment,
                    "is_sentiment_analyzed": bool(total_feedback and pending_sentiment == 0),
                }
            )
        approved_count = sum(1 for row in approval_rows if row["is_approved"])
        pending_approval_count = max(len(approval_rows) - approved_count, 0)

    pending_pagination = _paginate(request, pending_rows, page_param="pending_page")
    approval_pagination = _paginate(request, approval_rows, page_param="approval_page")
    history_pagination = _paginate(request, submission_history, page_param="history_page")

    return render(
        request,
        "supervisor/supervisor_dashboard.html",
        {
            "active": "dashboard",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "rows": pending_pagination["rows"],
            "pending_rows": pending_pagination["rows"],
            "assigned_count": len(rows),
            "pending_count": pending_pagination["total_rows"],
            "submission_count": len(submission_history),
            "latest_submission": latest_submission,
            "submission_history": history_pagination["rows"],
            "assignment_scope": assignment_scope,
            "home_college_label": home_college_label,
            "has_assignment_scope": has_assignment_scope,
            "supervisor_type": supervisor_type,
            "approval_rows": approval_pagination["rows"],
            "approval_count": approval_pagination["total_rows"],
            "approval_approved_count": approved_count,
            "approval_pending_count": pending_approval_count,
            "latest_approval": latest_approval,
            **_prefixed_pagination_context(pending_pagination, "pending"),
            **_prefixed_pagination_context(approval_pagination, "approval"),
            **_prefixed_pagination_context(history_pagination, "history"),
        },
    )


@login_required
@access_required(lambda user: _is_admin_role(user))
def admin_dashboard(request):
    if not _is_admin_role(request.user):
        return redirect("home")

    periods_qs = EvaluationPeriod.objects.all()
    period_options = _sort_periods(periods_qs)
    open_period = periods_qs.filter(is_open=True).order_by("-id").first()
    completion_period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    actor_role = role_of(request.user)
    actor_profile, _ = UserProfile.objects.get_or_create(
        user=request.user,
    )
    actor_college = actor_profile.college if actor_role == "admin" else None
    has_admin_college_scope = not (actor_role == "admin" and actor_college is None)
    completion_data = _build_student_completion_chart_data(
        completion_period if has_admin_college_scope else None,
        actor_college=actor_college,
    )

    scoped_profiles = UserProfile.objects.all()
    dashboard_scope_label = "All colleges"
    if actor_role == "admin":
        if actor_college:
            scoped_profiles = scoped_profiles.filter(
                Q(college=actor_college)
                | Q(department__college=actor_college)
                | Q(course__department__college=actor_college)
            )
            dashboard_scope_label = actor_college.name
        else:
            scoped_profiles = scoped_profiles.none()
            dashboard_scope_label = "No college assigned"

    scoped_user_ids = scoped_profiles.values_list("user_id", flat=True)
    total_allowed = (
        UserRole.objects.filter(
            user_id__in=scoped_user_ids,
            role__role_name__in=("teacher", "supervisor"),
        )
        .values("user_id")
        .distinct()
        .count()
    )
    total_registered = (
        UserRole.objects.filter(
            user_id__in=scoped_user_ids,
            role__role_name="student",
        )
        .values("user_id")
        .distinct()
        .count()
    )
    total_pending = AllowedEmail.objects.filter(is_registered=False).count()
    scoped_offerings = (
        _faculty_report_offerings_qs(
            period=completion_period,
            actor_college=actor_college,
        )
        if has_admin_college_scope
        else CourseOffering.objects.none()
    )
    teaching_user_ids = scoped_offerings.values_list("teacher_id", flat=True).distinct()
    ranking_qs = Feedback.objects.filter(
        evaluator_role="student",
        computed_rating__gt=0,
    )
    if completion_period and has_admin_college_scope:
        ranking_qs = ranking_qs.filter(period=completion_period)
    if actor_college:
        ranking_qs = ranking_qs.filter(
            offering__course__department__college=actor_college,
        )
    if not has_admin_college_scope:
        ranking_qs = ranking_qs.none()
    ranking_qs = ranking_qs.filter(
        Q(teacher__role_assignments__role__role_name="teacher")
        | Q(teacher_id__in=teaching_user_ids)
    )

    ranking_rows = (
        ranking_qs.values(
            "teacher_id",
            "teacher__username",
            "teacher__first_name",
            "teacher__last_name",
        )
        .annotate(avg_rating=Avg("computed_rating"), responses=Count("id"))
        .order_by("-avg_rating", "-responses", "teacher__username")[:8]
    )

    top_faculty_chart = []
    for idx, row in enumerate(ranking_rows, start=1):
        first_name = (row.get("teacher__first_name") or "").strip()
        last_name = (row.get("teacher__last_name") or "").strip()
        full_name = f"{first_name} {last_name}".strip()
        display_name = full_name or row.get("teacher__username") or f"Instructor #{row.get('teacher_id')}"
        avg_rating = float(row.get("avg_rating") or 0)
        bar_width = max(6.0, min(100.0, avg_rating)) if avg_rating > 0 else 0.0
        top_faculty_chart.append(
            {
                "rank": idx,
                "display_name": display_name,
                "avg_rating": avg_rating,
                "responses": row.get("responses") or 0,
                "bar_width": round(bar_width, 2),
            }
        )

    highest_rank_faculty = top_faculty_chart[0] if top_faculty_chart else None
    dashboard_query_items = []
    if completion_period:
        dashboard_query_items.append(("period", str(completion_period.id)))
    if selected_year:
        dashboard_query_items.append(("academic_year", selected_year))
    if selected_semester:
        dashboard_query_items.append(("semester", selected_semester))
    dashboard_period_query = urlencode(dashboard_query_items)
    completion_pagination = _paginate(
        request,
        completion_data["rows"],
        page_param="completion_page",
    )
    completion_course_pagination = _paginate(
        request,
        completion_data["course_rows"],
        page_param="course_completion_page",
    )
    completion_college_pagination = _paginate(
        request,
        completion_data["college_rows"],
        page_param="college_completion_page",
    )

    return render(
        request,
        _admin_template_for_request(request, "admin_dashboard.html"),
        {
            "active": "dashboard",
            "total_allowed": total_allowed,
            "total_registered": total_registered,
            "total_pending": total_pending,
            "total_periods": periods_qs.count(),
            "open_period": open_period,
            "period_options": period_options,
            "selected_period": completion_period,
            "selected_period_id": str(completion_period.id) if completion_period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "dashboard_scope_label": dashboard_scope_label,
            "dashboard_period_query": dashboard_period_query,
            "top_faculty_chart": top_faculty_chart,
            "top_faculty_chart_labels": [f"#{row['rank']} {row['display_name']}" for row in top_faculty_chart],
            "top_faculty_chart_values": [round(row["avg_rating"], 2) for row in top_faculty_chart],
            "top_faculty_chart_responses": [row["responses"] for row in top_faculty_chart],
            "highest_rank_faculty": highest_rank_faculty,
            "student_completion_period": completion_period,
            "student_completion_rows": completion_pagination["rows"],
            "student_completion_course_rows": completion_course_pagination["rows"],
            "student_completion_college_rows": completion_college_pagination["rows"],
            "student_completion_labels": completion_data["labels"],
            "student_completion_percentages": completion_data["percentages"],
            "student_completion_submitted_counts": completion_data["submitted_counts"],
            "student_completion_pending_counts": completion_data["pending_counts"],
            "student_completion_college_labels": completion_data["college_labels"],
            "student_completion_college_percentages": completion_data["college_percentages"],
            "student_completion_college_submitted_counts": completion_data["college_submitted_counts"],
            "student_completion_college_pending_counts": completion_data["college_pending_counts"],
            "student_completion_overall_total": completion_data["overall_total"],
            "student_completion_overall_submitted": completion_data["overall_submitted"],
            "student_completion_overall_pending": completion_data["overall_pending"],
            "student_completion_overall_percentage": completion_data["overall_percentage"],
            **_prefixed_pagination_context(completion_pagination, "completion"),
            **_prefixed_pagination_context(completion_course_pagination, "course_completion"),
            **_prefixed_pagination_context(completion_college_pagination, "college_completion"),
        },
    )


@login_required
@role_required("superadmin")
def superadmin_dashboard(request):
    if role_of(request.user) != "superadmin":
        return redirect("home")
    return admin_dashboard(request)


@login_required
def curriculum_assignment_list(request):
    if role_of(request.user) != "superadmin":
        return redirect("home")

    period_options = _sort_periods(
        EvaluationPeriod.objects.select_related("academic_year_ref", "semester_ref").all()
    )
    request_data = request.POST if request.method == "POST" else request.GET
    selected_period_id = (request_data.get("period") or "").strip()
    if not selected_period_id.isdigit():
        selected_period_id = ""
    college_filter = (request_data.get("college") or "").strip()
    course_filter = (request_data.get("course") or "").strip()
    year_level_filter = (request_data.get("year_level") or "").strip()
    q = (request_data.get("q") or "").strip()

    selected_period = None
    if selected_period_id:
        selected_period = next(
            (period for period in period_options if period.id == int(selected_period_id)),
            None,
        )
    if not selected_period and period_options:
        selected_period = next((period for period in period_options if period.is_open), None) or period_options[0]
        selected_period_id = str(selected_period.id)

    college_options = list(AcademicCollege.objects.all().order_by("name"))
    course_options_qs = AcademicCourse.objects.select_related("department", "department__college").order_by(
        "department__college__name",
        "department__name",
        "name",
    )
    if college_filter.isdigit():
        course_options_qs = course_options_qs.filter(department__college_id=int(college_filter))
    course_options = list(course_options_qs)

    courses_qs = AcademicCourse.objects.select_related("department", "department__college").order_by(
            "department__college__name",
            "department__name",
            "name",
    )
    if college_filter.isdigit():
        courses_qs = courses_qs.filter(department__college_id=int(college_filter))
    if course_filter.isdigit():
        courses_qs = courses_qs.filter(id=int(course_filter))
    if q:
        courses_qs = courses_qs.filter(
            Q(code__icontains=q)
            | Q(name__icontains=q)
            | Q(department__name__icontains=q)
            | Q(department__college__name__icontains=q)
        )
    courses = list(courses_qs)
    curricula_by_course = {}
    curricula = list(
        AcademicCurriculum.objects.select_related("course").order_by(
            "course__department__college__name",
            "course__department__name",
            "course__name",
            "curriculum_name",
        )
    )
    for curriculum in curricula:
        curricula_by_course.setdefault(curriculum.course_id, []).append(curriculum)

    if request.method == "POST":
        if not selected_period:
            messages.error(request, "Select an evaluation period before saving curriculum assignments.")
            return redirect("curriculum_assignment_list")
        filter_query_items = [("period", selected_period.id)]
        if college_filter:
            filter_query_items.append(("college", college_filter))
        if course_filter:
            filter_query_items.append(("course", course_filter))
        if year_level_filter:
            filter_query_items.append(("year_level", year_level_filter))
        if q:
            filter_query_items.append(("q", q))
        filter_query = urlencode(filter_query_items)

        valid_curricula_by_course = {
            course.id: {str(curriculum.id): curriculum for curriculum in curricula_by_course.get(course.id, [])}
            for course in courses
        }
        year_choices_to_save = [
            (year_level, label)
            for year_level, label in EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES
            if not year_level_filter or year_level == year_level_filter
        ]
        saved_count = 0
        removed_count = 0
        with transaction.atomic():
            for course in courses:
                valid_curricula = valid_curricula_by_course.get(course.id, {})
                for year_level, _label in year_choices_to_save:
                    field_name = f"curriculum_{course.id}_{year_level}"
                    curriculum_id = (request.POST.get(field_name) or "").strip()
                    existing_qs = EvaluationPeriodCurriculum.objects.filter(
                        period=selected_period,
                        course=course,
                        year_level=year_level,
                    )

                    if not curriculum_id:
                        removed_count += existing_qs.count()
                        existing_qs.delete()
                        continue

                    curriculum = valid_curricula.get(curriculum_id)
                    if not curriculum:
                        messages.error(
                            request,
                            f"Select a valid curriculum for {course.name} Year {year_level}, or leave it blank.",
                        )
                        return redirect(f"{reverse('curriculum_assignment_list')}?{filter_query}")

                    EvaluationPeriodCurriculum.objects.update_or_create(
                        period=selected_period,
                        course=course,
                        year_level=year_level,
                        defaults={
                            "curriculum": curriculum,
                            "is_active": True,
                        },
                    )
                    saved_count += 1

        if saved_count or removed_count:
            messages.success(
                request,
                f"Curriculum assignments updated for {selected_period.display_label}. Saved: {saved_count}, removed: {removed_count}.",
            )
        else:
            messages.info(request, "No curriculum assignment changes were made.")
        return redirect(f"{reverse('curriculum_assignment_list')}?{filter_query}")

    mappings = list(
        EvaluationPeriodCurriculum.objects.select_related(
            "period",
            "period__academic_year_ref",
            "period__semester_ref",
            "course",
            "course__department",
            "course__department__college",
            "curriculum",
        )
        .filter(period=selected_period)
        if selected_period
        else []
    )
    mappings_by_course_year = {}
    for mapping in mappings:
        mappings_by_course_year.setdefault((mapping.course_id, mapping.year_level), []).append(mapping)

    assignment_rows = []
    for course in courses:
        course_curricula = curricula_by_course.get(course.id, [])
        if not course_curricula:
            continue
        for year_level, year_label in EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES:
            if year_level_filter and year_level != year_level_filter:
                continue
            row_mappings = mappings_by_course_year.get((course.id, year_level), [])
            curriculum_ids = {mapping.curriculum_id for mapping in row_mappings if mapping.is_active}
            selected_curriculum_id = str(next(iter(curriculum_ids))) if len(curriculum_ids) == 1 else ""
            assignment_rows.append(
                {
                    "course": course,
                    "year_level": year_level,
                    "year_label": year_label,
                    "curricula": course_curricula,
                    "field_name": f"curriculum_{course.id}_{year_level}",
                    "selected_curriculum_id": selected_curriculum_id,
                }
            )

    return render(
        request,
        "superadmin/curriculum_assignment_list.html",
        {
            "active": "curriculum_assignment",
            "period_options": period_options,
            "selected_period": selected_period,
            "selected_period_id": selected_period_id,
            "college_options": college_options,
            "course_options": course_options,
            "year_level_options": EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES,
            "college_filter": college_filter,
            "course_filter": course_filter,
            "year_level_filter": year_level_filter,
            "q": q,
            "courses": courses,
            "assignment_rows": assignment_rows,
        },
    )


@login_required
def admin_evaluation_progress(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    actor_college = _admin_actor_college(request.user)
    q = (request.GET.get("q") or "").strip()
    teacher_filter = (request.GET.get("teacher") or "").strip()
    course_filter = (request.GET.get("course") or "").strip()
    evaluation_type_filter = (request.GET.get("evaluation_type") or "all").strip()
    year_level_filter = (request.GET.get("year_level") or "").strip()
    section_filter = (request.GET.get("section") or "").strip()
    status_filter = (request.GET.get("status") or "all").strip()

    completion_data = _build_student_completion_chart_data(period, actor_college=actor_college)

    analysis_counts = _sentiment_analysis_counts(period=period, actor_college=actor_college)
    completion_ready_for_analysis = bool(
        period
        and completion_data["overall_total"] > 0
        and completion_data["overall_pending"] == 0
    )
    subject_rows = _build_subject_progress_rows(
        period,
        actor_college=actor_college,
        q=q,
        teacher_id=teacher_filter,
        year_level=year_level_filter,
        section=section_filter,
        status=status_filter,
        course_id=course_filter,
        evaluation_type=evaluation_type_filter,
    )
    can_run_sentiment_analysis = any(
        row["can_analyze"]
        and (
            row.get("analysis_target") == "sef"
            or not row.get("requires_incomplete_confirmation")
        )
        for row in subject_rows
    )
    subject_pagination = _paginate(request, subject_rows, page_param="subject_page")

    offering_options = list(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college)
        .select_related("teacher", "course", "course__department", "course__department__college")
        .order_by("teacher__last_name", "teacher__first_name", "teacher__username", "year_level", "section")
    ) if period else []
    teacher_options_by_id = {}
    course_options_by_id = {}
    year_level_options = set()
    section_options = set()
    for offering in offering_options:
        teacher_options_by_id[offering.teacher_id] = offering.teacher
        if offering.course_id:
            course_options_by_id[offering.course_id] = offering.course
        if (offering.year_level or "").strip():
            year_level_options.add((offering.year_level or "").strip())
        if (offering.section or "").strip():
            section_options.add((offering.section or "").strip())

    query_items = []
    if period:
        query_items.append(("period", str(period.id)))
    if selected_year:
        query_items.append(("academic_year", selected_year))
    if selected_semester:
        query_items.append(("semester", selected_semester))
    if q:
        query_items.append(("q", q))
    if teacher_filter:
        query_items.append(("teacher", teacher_filter))
    if course_filter:
        query_items.append(("course", course_filter))
    if evaluation_type_filter and evaluation_type_filter != "all":
        query_items.append(("evaluation_type", evaluation_type_filter))
    if year_level_filter:
        query_items.append(("year_level", year_level_filter))
    if section_filter:
        query_items.append(("section", section_filter))
    if status_filter and status_filter != "all":
        query_items.append(("status", status_filter))

    return render(
        request,
        _admin_template_for_request(request, "evaluation_progress.html"),
        {
            "active": "progress",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "period_query": urlencode(query_items),
            "subject_rows": subject_pagination["rows"],
            **_prefixed_pagination_context(subject_pagination, "subject"),
            "q": q,
            "teacher_filter": teacher_filter,
            "course_filter": course_filter,
            "evaluation_type_filter": evaluation_type_filter,
            "year_level_filter": year_level_filter,
            "section_filter": section_filter,
            "status_filter": status_filter,
            "teacher_options": [
                {"id": teacher.id, "name": _person_display_name(teacher)}
                for teacher in sorted(
                    teacher_options_by_id.values(),
                    key=lambda teacher: (
                        (teacher.last_name or "").strip().lower(),
                        (teacher.first_name or "").strip().lower(),
                        (teacher.username or "").strip().lower(),
                    ),
                )
            ],
            "course_options": [
                {"id": course.id, "name": str(course)}
                for course in sorted(
                    course_options_by_id.values(),
                    key=lambda course: (
                        getattr(getattr(getattr(course, "department", None), "college", None), "name", "").lower(),
                        getattr(getattr(course, "department", None), "name", "").lower(),
                        course.name.lower(),
                    ),
                )
            ],
            "year_level_options": sorted(year_level_options, key=_year_level_sort_value),
            "section_options": sorted(section_options),
            "overall_total": completion_data["overall_total"],
            "overall_submitted": completion_data["overall_submitted"],
            "overall_pending": completion_data["overall_pending"],
            "overall_percentage": completion_data["overall_percentage"],
            "analysis_total": analysis_counts["total"],
            "analysis_pending": analysis_counts["pending"],
            "analysis_analyzed": analysis_counts["analyzed"],
            "analysis_is_complete": analysis_counts["is_complete"],
            "completion_ready_for_analysis": completion_ready_for_analysis,
            "can_run_sentiment_analysis": can_run_sentiment_analysis,
            "sentiment_backend_name": configured_sentiment_backend_name(),
        },
    )


@login_required
def admin_run_sentiment_analysis(request):
    if not _is_secretary_role(request.user):
        return redirect("home")
    if request.method != "POST":
        return redirect("admin_evaluation_progress")

    period_id = (request.POST.get("period_id") or "").strip()
    period = EvaluationPeriod.objects.filter(id=int(period_id)).first() if period_id.isdigit() else None
    if not period:
        messages.error(request, "Please select a valid evaluation period before running sentiment analysis.")
        return redirect("admin_evaluation_progress")

    actor_college = _admin_actor_college(request.user)
    offering_id = (request.POST.get("offering_id") or "").strip()
    analysis_teacher_id = (request.POST.get("analysis_teacher_id") or "").strip()
    analysis_course_id = (request.POST.get("analysis_course_id") or "").strip()
    redirect_items = [("period", str(period.id))]
    for key in ("q", "teacher", "course", "evaluation_type", "year_level", "section", "status"):
        value = (request.POST.get(key) or "").strip()
        if value and not (key in {"status", "evaluation_type"} and value == "all"):
            redirect_items.append((key, value))
    redirect_url = f"{reverse('admin_evaluation_progress')}?{urlencode(redirect_items)}"

    target_offering = None
    target_teacher = None
    if offering_id:
        if not offering_id.isdigit():
            messages.error(request, "Please select a valid subject before running sentiment analysis.")
            return redirect(redirect_url)
        target_offering = get_object_or_404(
            _faculty_report_offerings_qs(period=period, actor_college=actor_college),
            id=int(offering_id),
        )
    elif analysis_teacher_id:
        if not analysis_teacher_id.isdigit():
            messages.error(request, "Please select a valid faculty member before running sentiment analysis.")
            return redirect(redirect_url)
        target_teacher = _faculty_report_teachers_qs(period=period, actor_college=actor_college).filter(
            id=int(analysis_teacher_id)
        ).first()
        if not target_teacher:
            messages.error(request, "This faculty member is outside your report scope.")
            return redirect(redirect_url)

    if target_offering:
        allow_incomplete = (request.POST.get("confirm_incomplete") or "").strip() == "1"
        enrollment_stats = StudentEnrollment.objects.filter(
            period=period,
            offering=target_offering,
        ).aggregate(
            total=Count("id"),
            submitted=Count("id", filter=Q(is_submitted=True)),
        )
        total = int(enrollment_stats.get("total") or 0)
        submitted = int(enrollment_stats.get("submitted") or 0)
        pending_students = max(total - submitted, 0)
        is_ready = bool(total and submitted >= total)
        if not submitted:
            messages.error(
                request,
                "This subject cannot be analyzed yet because no student evaluations have been submitted.",
            )
            return redirect(redirect_url)
        if period.is_open and not is_ready and not allow_incomplete:
            messages.error(
                request,
                (
                    "Evaluation submissions are still incomplete "
                    f"({submitted} of {total} submitted, {pending_students} pending). "
                    "Confirm the incomplete analysis before proceeding."
                ),
            )
            return redirect(redirect_url)
        pending_qs = Feedback.objects.filter(
            period=period,
            offering=target_offering,
            evaluator_role="student",
        ).filter(_pending_sentiment_filter()).order_by("id")
    elif target_teacher:
        pending_qs = (
            _sentiment_feedback_qs(period=period, actor_college=actor_college, teacher=target_teacher)
            .filter(evaluator_role="supervisor")
            .filter(_pending_sentiment_filter())
            .order_by("id")
        )
        if analysis_course_id and analysis_course_id.isdigit():
            pending_qs = pending_qs.filter(evaluation_course_id=int(analysis_course_id))
    else:
        if period.is_open:
            ready_rows = _build_subject_progress_rows(
                period,
                actor_college=actor_college,
                q=(request.POST.get("q") or "").strip(),
                teacher_id=(request.POST.get("teacher") or "").strip(),
                course_id=(request.POST.get("course") or "").strip(),
                evaluation_type=(request.POST.get("evaluation_type") or "all").strip(),
                year_level=(request.POST.get("year_level") or "").strip(),
                section=(request.POST.get("section") or "").strip(),
                status="all",
            )
            ready_offering_ids = [
                row["offering"].id
                for row in ready_rows
                if (
                    row["can_analyze"]
                    and row.get("analysis_target") != "sef"
                    and not row.get("requires_incomplete_confirmation")
                )
            ]
            ready_sef_targets = [
                (row["teacher"].id, row.get("evaluation_course_id"))
                for row in ready_rows
                if row["can_analyze"] and row.get("analysis_target") == "sef"
            ]
            if not ready_offering_ids and not ready_sef_targets:
                messages.error(
                    request,
                    "No evaluation is ready for sentiment analysis yet.",
                )
                return redirect(redirect_url)
            pending_filter = Q()
            if ready_offering_ids:
                pending_filter |= Q(offering_id__in=ready_offering_ids, evaluator_role="student")
            for ready_teacher_id, ready_course_id in ready_sef_targets:
                ready_sef_filter = Q(teacher_id=ready_teacher_id, evaluator_role="supervisor")
                if ready_course_id:
                    ready_sef_filter &= Q(evaluation_course_id=ready_course_id)
                pending_filter |= ready_sef_filter
            pending_qs = Feedback.objects.filter(
                period=period,
            ).filter(pending_filter).filter(_pending_sentiment_filter()).order_by("id")
        else:
            pending_qs = (
                _sentiment_feedback_qs(period=period, actor_college=actor_college)
                .filter(_pending_sentiment_filter())
                .order_by("id")
            )

    pending_count = pending_qs.count()
    if not pending_count:
        messages.info(request, f"No pending feedback found for {period.display_label}.")
        return redirect(redirect_url)

    updated = 0
    failed = 0
    for feedback in pending_qs.iterator(chunk_size=50):
        try:
            label, confidence = predict_sentiment(feedback.text)
        except Exception:
            failed += 1
            continue
        feedback.predicted_label = label
        feedback.confidence = confidence
        feedback.save(update_fields=["predicted_label", "confidence"])
        updated += 1

    if updated:
        if target_offering:
            target_label = f" for {target_offering.course_code} {target_offering.section}".strip()
        elif target_teacher:
            target_label = f" for {_person_display_name(target_teacher)} SEF"
        else:
            target_label = ""
        messages.success(
            request,
            f"Sentiment analysis completed{target_label} for {updated} feedback item(s) using {sentiment_backend_name()}.",
        )
    if failed:
        messages.error(request, f"{failed} feedback item(s) could not be analyzed. Please try again.")
    return redirect(redirect_url)


@login_required
@role_required("student")
def submit_feedback(request):
    if role_of(request.user) != "student":
        return redirect("home")

    messages.info(request, "Please submit evaluations from your enrolled subject list.")
    return redirect("student_dashboard")


@login_required
@access_required(lambda user: _is_admin_role(user))
def test_sentiment(request):
    if not _is_admin_role(request.user):
        return redirect("home")

    result = None
    probability = None
    text = ""

    if request.method == "POST":
        text = request.POST.get("text", "").strip()
        if text:
            pred, probability = predict_sentiment(text)
            result = pred

    return render(
        request,
        "test_sentiment.html",
        {
            "result": result,
            "probability": probability,
            "text": text,
            "backend_name": sentiment_backend_name(),
        },
    )


@login_required
def allowed_email_list(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    actor_role = role_of(request.user)
    actor_college = _admin_actor_college(request.user) if actor_role == "admin" else None
    allowed_role_choices = _allowed_email_role_choices_for_actor(request.user)
    can_manage_privileged_roles = actor_role == "superadmin"

    q = (request.GET.get("q") or "").strip()
    role_filter = (request.GET.get("role") or "all").strip().lower()
    college_filter = (request.GET.get("college") or "").strip()
    department_filter = (request.GET.get("department") or "").strip()
    course_filter = (request.GET.get("course") or "").strip()
    if actor_role == "admin":
        valid_role_filters = {"all", "student", "teacher", "supervisor"}
    else:
        valid_role_filters = {"all", "student", "teacher", "supervisor", "admin", "superadmin"}
    if role_filter not in valid_role_filters:
        role_filter = "all"
    if actor_role == "admin" and actor_college:
        college_filter = str(actor_college.id)
    if not college_filter.isdigit():
        college_filter = ""
    if not department_filter.isdigit():
        department_filter = ""
    if not course_filter.isdigit():
        course_filter = ""

    qs = AllowedEmail.objects.all().order_by("allowed_type", "email")

    if role_filter != "all":
        qs = qs.filter(allowed_type=role_filter)

    if q:
        user_emails = list(
            User.objects.filter(
                Q(username__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
                | Q(email__icontains=q)
            ).values_list("email", flat=True)
        )
        qs = qs.filter(
            Q(email__icontains=q)
            | Q(allowed_type__icontains=q)
            | Q(email__in=user_emails)
        )

    rows = list(qs)
    email_keys = [(row.email or "").strip() for row in rows if (row.email or "").strip()]
    users = User.objects.filter(email__in=email_keys).select_related("userprofile").order_by("date_joined")
    users_by_email = {(user.email or "").strip().lower(): user for user in users}

    if actor_role == "admin":
        colleges = [actor_college] if actor_college else []
    else:
        colleges = list(AcademicCollege.objects.all().order_by("name"))
    departments = list(
        AcademicDepartment.objects.select_related("college").order_by(
            "college__name",
            "name",
        )
    )
    courses = list(
        AcademicCourse.objects.select_related("department", "department__college").order_by(
            "department__college__name",
            "department__name",
            "name",
        )
    )
    colleges_by_id = {college.id: college for college in colleges}
    departments_by_id = {department.id: department for department in departments}
    courses_by_id = {course.id: course for course in courses}

    selected_filter_college = colleges_by_id.get(int(college_filter)) if college_filter else None
    selected_filter_department = departments_by_id.get(int(department_filter)) if department_filter else None
    selected_filter_course = courses_by_id.get(int(course_filter)) if course_filter else None

    if (
        selected_filter_department
        and selected_filter_college
        and selected_filter_department.college_id != selected_filter_college.id
    ):
        selected_filter_department = None
        selected_filter_course = None
    if (
        selected_filter_course
        and selected_filter_department
        and selected_filter_course.department_id != selected_filter_department.id
    ):
        selected_filter_course = None
    if (
        selected_filter_course
        and selected_filter_college
        and selected_filter_course.department.college_id != selected_filter_college.id
    ):
        selected_filter_course = None

    if selected_filter_course and not selected_filter_department:
        selected_filter_department = selected_filter_course.department
    if selected_filter_department and not selected_filter_college:
        selected_filter_college = selected_filter_department.college

    for row in rows:
        matched_user = users_by_email.get((row.email or "").strip().lower())
        matched_profile = getattr(matched_user, "userprofile", None) if matched_user else None
        row.registered_user = matched_user
        row.is_registered_live = bool(matched_user)
        row.user_username = matched_user.username if matched_user else ""
        row.user_first_name = matched_user.first_name if matched_user else ""
        row.user_last_name = matched_user.last_name if matched_user else ""
        row.user_registered_at = matched_user.date_joined if matched_user else None
        row.user_college = matched_profile.college.name if matched_profile and matched_profile.college else ""
        row.user_department = matched_profile.department.name if matched_profile and matched_profile.department else ""
        row.user_course = matched_profile.course.name if matched_profile and matched_profile.course else ""
        row.user_student_id = matched_profile.student_id if matched_profile and matched_profile.student_id else ""
        row.user_faculty_id = matched_profile.faculty_id if matched_profile and matched_profile.faculty_id else ""
        row.user_faculty_rank = matched_profile.get_faculty_rank_display() if matched_profile and matched_profile.faculty_rank else ""
        row.user_faculty_rank_value = matched_profile.faculty_rank if matched_profile else ""
        row.user_supervisor_type = (
            matched_profile.supervisor_type if matched_profile and matched_profile.supervisor_type else ""
        )
        row.user_college_id = ""
        row.user_department_id = ""
        row.user_course_id = ""

        if matched_profile:
            row.user_college_id = matched_profile.college_id or ""
            row.user_department_id = matched_profile.department_id or ""
            row.user_course_id = matched_profile.course_id or ""

    if actor_role == "admin":
        scoped_rows = []
        for row in rows:
            if row.is_registered_live:
                if actor_college and row.user_college_id == actor_college.id:
                    scoped_rows.append(row)
            elif row.imported_by_id == request.user.id:
                scoped_rows.append(row)
        rows = scoped_rows

    if selected_filter_college:
        rows = [row for row in rows if row.user_college_id == selected_filter_college.id]
    if selected_filter_department:
        rows = [row for row in rows if row.user_department_id == selected_filter_department.id]
    if selected_filter_course:
        rows = [row for row in rows if row.user_course_id == selected_filter_course.id]

    pagination = _paginate(request, rows)
    rows = pagination["rows"]

    filter_departments = []
    if selected_filter_college:
        filter_departments = [
            department
            for department in departments
            if department.college_id == selected_filter_college.id
        ]

    filter_courses = []
    if selected_filter_department:
        filter_courses = [
            course for course in courses if course.department_id == selected_filter_department.id
        ]

    return render(request, _admin_template_for_request(request, "allowed_email_list.html"),
        {
            "active": "allowed",
            "rows": rows,
            **pagination,
            "q": q,
            "role_filter": role_filter,
            "college_filter": str(selected_filter_college.id) if selected_filter_college else "",
            "department_filter": str(selected_filter_department.id) if selected_filter_department else "",
            "course_filter": str(selected_filter_course.id) if selected_filter_course else "",
            "allowed_roles": allowed_role_choices,
            "can_manage_privileged_roles": can_manage_privileged_roles,
            "colleges": colleges,
            "filter_departments": filter_departments,
            "filter_courses": filter_courses,
            "faculty_rank_choices": UserProfile.FACULTY_RANK_CHOICES,
        },
    )


@login_required
def allowed_email_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    allowed_role_choices = _allowed_email_role_choices_for_actor(request.user)
    form = AllowedEmailForm(request.POST or None, allowed_type_choices=allowed_role_choices)

    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.email = obj.email.strip().lower()
        obj.imported_by = request.user
        obj.save()
        messages.success(request, "Authorized email added successfully.")
        return redirect("allowed_email_list")

    return render(request, _admin_template_for_request(request, "allowed_email_add.html"), {"active": "allowed", "form": form})


@login_required
def allowed_email_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AllowedEmail, pk=pk)
    actor_role = role_of(request.user)
    actor_college = _admin_actor_college(request.user) if actor_role == "admin" else None
    allowed_role_values = _allowed_email_role_values_for_actor(request.user)
    if obj.allowed_type not in allowed_role_values:
        messages.error(request, "Only superadmin can manage admin and superadmin accounts.")
        return redirect("allowed_email_list")

    matched_user = User.objects.filter(email__iexact=(obj.email or "").strip()).select_related("userprofile").first()
    matched_profile = getattr(matched_user, "userprofile", None) if matched_user else None

    if actor_role == "admin":
        if matched_user:
            target_college_id = matched_profile.college_id if matched_profile else None
            actor_college_id = actor_college.id if actor_college else None
            if not actor_college_id or target_college_id != actor_college_id:
                messages.error(request, "You can only manage users from your own college.")
                return redirect("allowed_email_list")
        elif obj.imported_by_id != request.user.id:
            messages.error(request, "You can only manage records you created for your own college.")
            return redirect("allowed_email_list")

    allowed_role_choices = _allowed_email_role_choices_for_actor(request.user)
    form = AllowedEmailAdminEditForm(
        request.POST or None,
        allowed=obj,
        user=matched_user,
        profile=matched_profile,
        allowed_type_choices=allowed_role_choices,
        restricted_college=actor_college if actor_role == "admin" else None,
    )

    if request.method == "POST" and form.is_valid():
        form.save()
        if getattr(form, "created_user", None):
            messages.success(request, "Authorized email updated and user account created successfully.")
        elif matched_user:
            messages.success(request, "Authorized email and user profile updated successfully.")
        else:
            messages.success(request, "Authorized email updated successfully.")
        return redirect("allowed_email_list")

    return render(request, _admin_template_for_request(request, "allowed_email_edit.html"),
        {
            "active": "allowed",
            "form": form,
            "registered_user": matched_user,
        },
    )


@login_required
def allowed_email_delete(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AllowedEmail, pk=pk)
    actor_role = role_of(request.user)
    actor_college = _admin_actor_college(request.user) if actor_role == "admin" else None
    matched_user = User.objects.filter(email__iexact=(obj.email or "").strip()).select_related("userprofile").first()
    matched_profile = getattr(matched_user, "userprofile", None) if matched_user else None

    if actor_role == "admin":
        if matched_user:
            target_college_id = matched_profile.college_id if matched_profile else None
            actor_college_id = actor_college.id if actor_college else None
            if not actor_college_id or target_college_id != actor_college_id:
                messages.error(request, "You can only manage users from your own college.")
                return redirect("allowed_email_list")
        elif obj.imported_by_id != request.user.id:
            messages.error(request, "You can only manage records you created for your own college.")
            return redirect("allowed_email_list")

    if request.method == "POST":
        obj.delete()
        messages.success(request, "Authorized email deleted successfully.")
        return redirect("allowed_email_list")

    return render(request, _admin_template_for_request(request, "allowed_email_delete.html"),
        {
            "active": "allowed",
            "object": obj,
        },
    )


@login_required
def allowed_email_import(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = AllowedEmailUploadForm(request.POST or None, request.FILES or None)

    if request.method == "POST" and form.is_valid():
        f = form.cleaned_data["file"]

        if not f.name.lower().endswith(".csv"):
            messages.error(request, "Please upload a CSV file.")
            return redirect("allowed_email_import")

        data = f.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(data))

        created = 0
        updated = 0
        skipped = 0
        errors = []
        valid_roles = _allowed_email_role_values_for_actor(request.user)

        with transaction.atomic():
            for i, row in enumerate(reader, start=2):
                email = (row.get("email") or "").strip().lower()
                role = (row.get("allowed_type") or "").strip().lower()

                if not email or not role:
                    skipped += 1
                    continue

                if role not in valid_roles:
                    errors.append(f"Line {i}: invalid or unauthorized role '{role}' for {email}")
                    continue

                obj, is_created = AllowedEmail.objects.get_or_create(
                    email=email,
                    defaults={
                        "allowed_type": role,
                        "imported_by": request.user,
                    },
                )

                if is_created:
                    created += 1
                else:
                    # Update role if changed (do not reset is_registered).
                    if obj.allowed_type != role:
                        obj.allowed_type = role
                        obj.imported_by = request.user
                        obj.save()
                        updated += 1
                    else:
                        skipped += 1

        if errors:
            messages.warning(
                request,
                "Imported with warnings: "
                + " | ".join(errors[:3])
                + (" ..." if len(errors) > 3 else ""),
            )
        messages.success(
            request,
            f"Import done. Created: {created}, Updated: {updated}, Skipped: {skipped}",
        )
        return redirect("allowed_email_list")

    return render(request, _admin_template_for_request(request, "allowed_email_import.html"),
        {
            "active": "allowed",
            "form": form,
        },
    )


@login_required
def subject_catalog_list(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    q = (request.GET.get("q") or "").strip()
    selected_curriculum_id = (request.GET.get("curriculum") or "").strip()
    selected_college_id = (request.GET.get("college") or "").strip()
    selected_department_id = (request.GET.get("department") or "").strip()
    selected_course_id = (request.GET.get("course") or "").strip()

    if not selected_college_id.isdigit():
        selected_college_id = ""
    if not selected_department_id.isdigit():
        selected_department_id = ""
    if not selected_course_id.isdigit():
        selected_course_id = ""

    colleges = list(AcademicCollege.objects.all().order_by("name"))
    departments = list(
        AcademicDepartment.objects.select_related("college").order_by(
            "college__name",
            "name",
        )
    )
    courses = list(
        AcademicCourse.objects.select_related("department", "department__college").order_by(
            "department__college__name",
            "department__name",
            "name",
        )
    )

    colleges_by_id = {college.id: college for college in colleges}
    departments_by_id = {department.id: department for department in departments}
    courses_by_id = {course.id: course for course in courses}

    selected_college = colleges_by_id.get(int(selected_college_id)) if selected_college_id else None
    selected_department = departments_by_id.get(int(selected_department_id)) if selected_department_id else None
    selected_course = courses_by_id.get(int(selected_course_id)) if selected_course_id else None

    if selected_department and selected_college and selected_department.college_id != selected_college.id:
        selected_department = None
        selected_department_id = ""
    if selected_course and selected_department and selected_course.department_id != selected_department.id:
        selected_course = None
        selected_course_id = ""
    if selected_course and selected_college and selected_course.department.college_id != selected_college.id:
        selected_course = None
        selected_course_id = ""

    if selected_course and not selected_department:
        selected_department = selected_course.department
        selected_department_id = str(selected_department.id)
    if selected_department and not selected_college:
        selected_college = selected_department.college
        selected_college_id = str(selected_college.id)

    department_options = [
        department
        for department in departments
        if not selected_college or department.college_id == selected_college.id
    ]
    course_options = [
        course
        for course in courses
        if (not selected_college or course.department.college_id == selected_college.id)
        and (not selected_department or course.department_id == selected_department.id)
    ]

    curricula_qs = AcademicCurriculum.objects.select_related(
        "course",
        "course__department",
        "course__department__college",
    ).annotate(
        subjects_count=Count("subjects", distinct=True),
        offerings_count=Count("subjects__offerings", distinct=True),
    )

    if q:
        curricula_qs = curricula_qs.filter(
            Q(curriculum_name__icontains=q)
            | Q(course__name__icontains=q)
            | Q(course__code__icontains=q)
            | Q(course__department__name__icontains=q)
            | Q(course__department__college__name__icontains=q)
            | Q(subjects__subject_code__icontains=q)
            | Q(subjects__subject_title__icontains=q)
            | Q(subjects__semester__icontains=q)
        )

    if selected_college:
        curricula_qs = curricula_qs.filter(course__department__college=selected_college)
    if selected_department:
        curricula_qs = curricula_qs.filter(course__department=selected_department)
    if selected_course:
        curricula_qs = curricula_qs.filter(course=selected_course)

    curricula = list(
        curricula_qs.order_by(
            "course__department__college__name",
            "course__department__name",
            "course__name",
            "curriculum_name",
        ).distinct()
    )

    selected_curriculum = None
    if selected_curriculum_id.isdigit():
        selected_curriculum = next(
            (item for item in curricula if item.id == int(selected_curriculum_id)),
            None,
        )

    rows = []
    term_groups = []
    pagination = None
    if selected_curriculum:
        all_subject_rows = list(
            AcademicSubject.objects.select_related(
                "curriculum",
                "course",
                "course__department",
                "course__department__college",
            )
            .filter(curriculum=selected_curriculum)
            .annotate(offerings_count=Count("offerings", distinct=True))
            .order_by("year_level", "semester", "subject_code", "subject_title")
        )
        pagination = _paginate(request, all_subject_rows)
        rows = pagination["rows"]
        grouped_rows = {}
        for row in rows:
            year_label = (row.year_level or "").strip() or "Unspecified Year"
            semester_label = (row.semester or "").strip() or "Unspecified Semester"
            key = (year_label, semester_label)
            group = grouped_rows.setdefault(
                key,
                {
                    "year_label": year_label,
                    "semester_label": semester_label,
                    "rows": [],
                },
            )
            group["rows"].append(row)

        term_groups = [
            grouped_rows[key]
            for key in sorted(
                grouped_rows.keys(),
                key=lambda item: (_year_level_sort_value(item[0]), _semester_sort_value(item[1])),
            )
        ]

    curriculum_form = AcademicCurriculumForm()
    subject_form = SubjectCatalogForm(
        initial={"curriculum": selected_curriculum} if selected_curriculum else None
    )

    all_curricula = AcademicCurriculum.objects.select_related(
        "course",
        "course__department",
        "course__department__college",
    ).order_by(
        "curriculum_name",
        "course__name",
        "course__department__name",
        "course__department__college__name",
    )

    back_params = {}
    if selected_college_id:
        back_params["college"] = selected_college_id
    if selected_department_id:
        back_params["department"] = selected_department_id
    if selected_course_id:
        back_params["course"] = selected_course_id
    if q:
        back_params["q"] = q
    back_to_list_url = reverse("subject_catalog_list")
    if back_params:
        back_to_list_url = f"{back_to_list_url}?{urlencode(back_params)}"

    if not selected_curriculum:
        pagination = _paginate(request, curricula)
        curricula = pagination["rows"]

    return render(
        request,
        _admin_template_for_request(request, "subject_catalog_list.html"),
        {
            "active": "subjects",
            "q": q,
            "college_options": colleges,
            "department_options": department_options,
            "course_options": course_options,
            "selected_college_id": selected_college_id,
            "selected_department_id": selected_department_id,
            "selected_course_id": selected_course_id,
            "curricula": curricula,
            "selected_curriculum": selected_curriculum,
            "rows": rows,
            "term_groups": term_groups,
            "curriculum_form": curriculum_form,
            "subject_form": subject_form,
            "all_curricula": all_curricula,
            "back_to_list_url": back_to_list_url,
            **(pagination or {}),
            "pagination_label": "subject" if selected_curriculum else "curriculum",
            "pagination_aria_label": "Subject catalog pagination" if selected_curriculum else "Curriculum pagination",
        },
    )


@login_required
def subject_catalog_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = SubjectCatalogForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        obj = form.save()
        messages.success(request, "Curriculum subject added.")
        return redirect(f"{reverse('subject_catalog_list')}?curriculum={obj.curriculum_id}")
    if request.method == "POST":
        errors = []
        for field_errors in form.errors.values():
            errors.extend(field_errors)
        if errors:
            messages.error(request, "Unable to add curriculum subject: " + " | ".join(str(err) for err in errors[:4]))
        else:
            messages.error(request, "Unable to add curriculum subject. Please check the form values.")
        redirect_curriculum_id = (request.POST.get("curriculum") or "").strip()
        if redirect_curriculum_id.isdigit():
            return redirect(f"{reverse('subject_catalog_list')}?curriculum={redirect_curriculum_id}")
        return redirect("subject_catalog_list")

    return render(
        request,
        _admin_template_for_request(request, "subject_catalog_form.html"),
        {
            "active": "subjects",
            "form": form,
            "form_title": "Add Curriculum Subject",
            "form_subtitle": "Assign a subject code/title with year and semester under a curriculum.",
        },
    )


@login_required
def subject_catalog_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AcademicSubject, pk=pk)
    form = SubjectCatalogForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        updated_obj = form.save()
        messages.success(request, "Curriculum subject updated.")
        return redirect(f"{reverse('subject_catalog_list')}?curriculum={updated_obj.curriculum_id}")
    if request.method == "POST":
        errors = []
        for field_errors in form.errors.values():
            errors.extend(field_errors)
        if errors:
            messages.error(request, "Unable to update curriculum subject: " + " | ".join(str(err) for err in errors[:4]))
        else:
            messages.error(request, "Unable to update curriculum subject. Please check the form values.")
        redirect_curriculum_id = (request.POST.get("curriculum") or "").strip() or str(obj.curriculum_id or "")
        if redirect_curriculum_id.isdigit():
            return redirect(f"{reverse('subject_catalog_list')}?curriculum={redirect_curriculum_id}")
        return redirect("subject_catalog_list")

    return render(
        request,
        _admin_template_for_request(request, "subject_catalog_form.html"),
        {
            "active": "subjects",
            "form": form,
            "form_title": "Edit Curriculum Subject",
            "form_subtitle": "Update curriculum subject details (year/semester/code/title).",
        },
    )


@login_required
def subject_catalog_delete(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AcademicSubject, pk=pk)
    curriculum_id = obj.curriculum_id
    offering_count = CourseOffering.objects.filter(subject=obj).count()
    can_delete = offering_count == 0

    if request.method == "POST":
        if not can_delete:
            messages.error(
                request,
                "Cannot delete this curriculum subject because it is used in existing course offerings.",
            )
            if curriculum_id:
                return redirect(f"{reverse('subject_catalog_list')}?curriculum={curriculum_id}")
            return redirect("subject_catalog_list")
        obj.delete()
        messages.success(request, "Curriculum subject removed.")
        if curriculum_id:
            return redirect(f"{reverse('subject_catalog_list')}?curriculum={curriculum_id}")
        return redirect("subject_catalog_list")

    return render(
        request,
        _admin_template_for_request(request, "subject_catalog_delete.html"),
        {
            "active": "subjects",
            "object": obj,
            "offering_count": offering_count,
            "can_delete": can_delete,
        },
    )


@login_required
def subject_catalog_import(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = SubjectCatalogUploadForm(request.POST or None, request.FILES or None)

    if request.method == "POST" and form.is_valid():
        f = form.cleaned_data["file"]
        if not f.name.lower().endswith(".csv"):
            messages.error(request, "Please upload a CSV file.")
            return redirect("subject_catalog_list")

        data = f.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(data))

        created = 0
        updated = 0
        skipped = 0
        errors = []

        courses = list(
            AcademicCourse.objects.select_related("department", "department__college").all()
        )
        course_by_id = {str(course.id): course for course in courses}
        course_by_code = {}
        course_by_name = {}
        for course in courses:
            normalized_code = (course.code or "").strip().upper()
            normalized_name = (course.name or "").strip().lower()
            if normalized_code and normalized_code not in course_by_code:
                course_by_code[normalized_code] = course
            if normalized_name and normalized_name not in course_by_name:
                course_by_name[normalized_name] = course

        curricula = list(
            AcademicCurriculum.objects.select_related("course").all()
        )
        curriculum_by_id = {str(curriculum.id): curriculum for curriculum in curricula}
        curricula_by_name = {}
        for curriculum in curricula:
            normalized_curriculum_name = (curriculum.curriculum_name or "").strip().lower()
            if not normalized_curriculum_name:
                continue
            curricula_by_name.setdefault(normalized_curriculum_name, []).append(curriculum)

        with transaction.atomic():
            for row_index, raw_row in enumerate(reader, start=2):
                row = {
                    (str(key).strip().lower() if key is not None else ""): (
                        str(value).strip() if value is not None else ""
                    )
                    for key, value in raw_row.items()
                }
                course = None
                course_id = (row.get("course_id") or "").strip()
                course_code = (row.get("course_code") or row.get("program_code") or "").strip().upper()
                course_name = (row.get("course_name") or row.get("program_name") or "").strip().lower()
                curriculum = None
                curriculum_id = (row.get("curriculum_id") or "").strip()
                curriculum_name = (
                    row.get("curriculum_name")
                    or row.get("curriculum")
                    or row.get("program_curriculum")
                    or ""
                ).strip()

                if course_id.isdigit():
                    course = course_by_id.get(course_id)
                if course is None and course_code:
                    course = course_by_code.get(course_code)
                if course is None and course_name:
                    course = course_by_name.get(course_name)

                if curriculum_id.isdigit():
                    curriculum = curriculum_by_id.get(curriculum_id)

                if curriculum is None and curriculum_name:
                    normalized_curriculum_name = curriculum_name.lower()
                    matched_curricula = curricula_by_name.get(normalized_curriculum_name, [])
                    if course is not None:
                        matched_curricula = [
                            item for item in matched_curricula if item.course_id == course.id
                        ]
                    if len(matched_curricula) == 1:
                        curriculum = matched_curricula[0]
                    elif len(matched_curricula) > 1:
                        skipped += 1
                        errors.append(
                            f"Row {row_index}: curriculum_name matched multiple records. Add course_id or curriculum_id."
                        )
                        continue

                if curriculum is None and course is not None and curriculum_name:
                    curriculum, _ = AcademicCurriculum.objects.get_or_create(
                        course=course,
                        curriculum_name=curriculum_name,
                    )
                    curriculum_by_id[str(curriculum.id)] = curriculum
                    curricula_by_name.setdefault(curriculum_name.lower(), []).append(curriculum)

                if curriculum is None and course is not None:
                    default_curriculum_name = f"{course.name} Curriculum"
                    curriculum, _ = AcademicCurriculum.objects.get_or_create(
                        course=course,
                        curriculum_name=default_curriculum_name,
                    )
                    curriculum_by_id[str(curriculum.id)] = curriculum
                    curricula_by_name.setdefault(default_curriculum_name.lower(), []).append(curriculum)

                if curriculum is None:
                    skipped += 1
                    errors.append(
                        f"Row {row_index}: missing/unknown curriculum (use curriculum_id/curriculum_name and course mapping)."
                    )
                    continue

                subject_code = (
                    row.get("subject_code")
                    or row.get("subject")
                    or row.get("code")
                    or ""
                ).strip().upper()
                subject_title = (
                    row.get("subject_title")
                    or row.get("subject_name")
                    or row.get("title")
                    or row.get("name")
                    or ""
                ).strip()
                year_level = (
                    row.get("year_level")
                    or row.get("year")
                    or row.get("level")
                    or ""
                ).strip()
                semester = (
                    row.get("semester")
                    or row.get("term")
                    or row.get("sem")
                    or ""
                ).strip()

                if not subject_code or not subject_title:
                    skipped += 1
                    errors.append(f"Row {row_index}: subject_code and subject_title are required.")
                    continue

                obj, is_created = AcademicSubject.objects.get_or_create(
                    curriculum=curriculum,
                    subject_code=subject_code,
                    defaults={
                        "course": curriculum.course,
                        "year_level": year_level,
                        "semester": semester,
                        "subject_title": subject_title,
                    },
                )
                if is_created:
                    created += 1
                    continue

                updates = []
                if obj.curriculum_id != curriculum.id:
                    obj.curriculum = curriculum
                    updates.append("curriculum")
                if obj.course_id != curriculum.course_id:
                    obj.course = curriculum.course
                    updates.append("course")
                if (obj.year_level or "").strip() != year_level:
                    obj.year_level = year_level
                    updates.append("year_level")
                if (obj.semester or "").strip() != semester:
                    obj.semester = semester
                    updates.append("semester")
                if obj.subject_title != subject_title:
                    obj.subject_title = subject_title
                    updates.append("subject_title")
                if updates:
                    obj.save(update_fields=updates)
                    updated += 1
                else:
                    skipped += 1

        if errors:
            messages.warning(
                request,
                "Imported with warnings: "
                + " | ".join(errors[:3])
                + (" ..." if len(errors) > 3 else ""),
            )
        messages.success(
            request,
            f"Curriculum import done. Created: {created}, Updated: {updated}, Skipped: {skipped}",
        )
        return redirect("subject_catalog_list")
    if request.method == "POST":
        messages.error(request, "Unable to import curriculum subjects. Please upload a valid CSV file.")
        return redirect("subject_catalog_list")

    return render(
        request,
        _admin_template_for_request(request, "subject_catalog_import.html"),
        {
            "active": "subjects",
            "form": form,
        },
    )


@login_required
def curriculum_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect("subject_catalog_list")

    form = AcademicCurriculumForm(request.POST)
    if form.is_valid():
        obj = form.save()
        messages.success(request, "Curriculum added.")
        return redirect(f"{reverse('subject_catalog_list')}?curriculum={obj.id}")

    errors = []
    for field_errors in form.errors.values():
        errors.extend(field_errors)
    messages.error(request, "Unable to add curriculum: " + " | ".join(str(err) for err in errors[:4]))
    return redirect("subject_catalog_list")


@login_required
def curriculum_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect(f"{reverse('subject_catalog_list')}?curriculum={pk}")

    obj = get_object_or_404(AcademicCurriculum, pk=pk)
    form = AcademicCurriculumForm(request.POST, instance=obj)
    if form.is_valid():
        updated_obj = form.save()
        messages.success(request, "Curriculum updated.")
        return redirect(f"{reverse('subject_catalog_list')}?curriculum={updated_obj.id}")

    errors = []
    for field_errors in form.errors.values():
        errors.extend(field_errors)
    messages.error(request, "Unable to update curriculum: " + " | ".join(str(err) for err in errors[:4]))
    return redirect(f"{reverse('subject_catalog_list')}?curriculum={obj.id}")


@login_required
def curriculum_delete(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect(f"{reverse('subject_catalog_list')}?curriculum={pk}")

    obj = get_object_or_404(AcademicCurriculum, pk=pk)
    subject_count = obj.subjects.count()
    can_delete = subject_count == 0

    if not can_delete:
        messages.error(
            request,
            "Cannot delete this curriculum because it still has subjects assigned.",
        )
        return redirect(f"{reverse('subject_catalog_list')}?curriculum={obj.id}")
    obj.delete()
    messages.success(request, "Curriculum deleted.")
    return redirect("subject_catalog_list")


@login_required
def academic_structure_list(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    current_type = (request.GET.get("type") or "college").strip().lower()
    if current_type not in {"college", "department", "course"}:
        current_type = "college"

    q = (request.GET.get("q") or "").strip()
    rows = []
    colleges = []
    departments = []

    if current_type == "college":
        rows_qs = AcademicCollege.objects.all().annotate(
            departments_count=Count("departments", distinct=True),
            courses_count=Count("departments__courses", distinct=True),
        )
        if q:
            rows_qs = rows_qs.filter(
                Q(name__icontains=q) | Q(code__icontains=q)
            )
        rows = rows_qs.order_by("name")
    elif current_type == "department":
        rows_qs = AcademicDepartment.objects.select_related("college").annotate(
            courses_count=Count("courses", distinct=True),
        )
        colleges = list(AcademicCollege.objects.all().order_by("name"))
        if q:
            rows_qs = rows_qs.filter(
                Q(name__icontains=q)
                | Q(code__icontains=q)
                | Q(college__name__icontains=q)
                | Q(college__code__icontains=q)
            )
        rows = rows_qs.order_by("college__name", "name")
    else:
        rows_qs = AcademicCourse.objects.select_related(
            "department",
            "department__college",
        )
        departments = list(
            AcademicDepartment.objects.select_related("college").order_by(
                "college__name",
                "name",
            )
        )
        if q:
            rows_qs = rows_qs.filter(
                Q(name__icontains=q)
                | Q(code__icontains=q)
                | Q(department__name__icontains=q)
                | Q(department__college__name__icontains=q)
            )
        rows = rows_qs.order_by("department__college__name", "department__name", "name")

    pagination = _paginate(request, rows)
    rows = pagination["rows"]

    return render(request, _admin_template_for_request(request, "academic_structure_list.html"),
        {
            "active": "academic",
            "current_type": current_type,
            "q": q,
            "rows": rows,
            "colleges": colleges,
            "departments": departments,
            **pagination,
            "pagination_label": current_type,
            "pagination_aria_label": "Academic structure pagination",
        },
    )


@login_required
def academic_college_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = AcademicCollegeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "College added successfully.")
        return redirect(f"{reverse('academic_structure_list')}?type=college")

    return render(request, _admin_template_for_request(request, "academic_college_form.html"),
        {
            "active": "academic",
            "form": form,
            "form_title": "Add College",
            "form_subtitle": "Create a college option for student signup.",
        },
    )


@login_required
def academic_college_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AcademicCollege, pk=pk)
    form = AcademicCollegeForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "College updated successfully.")
        return redirect(f"{reverse('academic_structure_list')}?type=college")

    return render(request, _admin_template_for_request(request, "academic_college_form.html"),
        {
            "active": "academic",
            "form": form,
            "form_title": "Edit College",
            "form_subtitle": "Update college details for signup options.",
        },
    )


@login_required
def academic_college_delete(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AcademicCollege, pk=pk)
    if request.method == "POST":
        obj.delete()
        messages.success(request, "College deleted successfully.")
        return redirect(f"{reverse('academic_structure_list')}?type=college")

    return render(request, _admin_template_for_request(request, "academic_item_delete.html"),
        {
            "active": "academic",
            "object_name": str(obj),
            "entity_label": "College",
            "cancel_url": f"{reverse('academic_structure_list')}?type=college",
        },
    )


@login_required
def academic_department_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = AcademicDepartmentForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Department added successfully.")
        return redirect(f"{reverse('academic_structure_list')}?type=department")

    return render(request, _admin_template_for_request(request, "academic_department_form.html"),
        {
            "active": "academic",
            "form": form,
            "form_title": "Add Department",
            "form_subtitle": "Assign department to a college.",
        },
    )


@login_required
def academic_department_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AcademicDepartment, pk=pk)
    form = AcademicDepartmentForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Department updated successfully.")
        return redirect(f"{reverse('academic_structure_list')}?type=department")

    return render(request, _admin_template_for_request(request, "academic_department_form.html"),
        {
            "active": "academic",
            "form": form,
            "form_title": "Edit Department",
            "form_subtitle": "Update department and linked college.",
        },
    )


@login_required
def academic_department_delete(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AcademicDepartment, pk=pk)
    if request.method == "POST":
        obj.delete()
        messages.success(request, "Department deleted successfully.")
        return redirect(f"{reverse('academic_structure_list')}?type=department")

    return render(request, _admin_template_for_request(request, "academic_item_delete.html"),
        {
            "active": "academic",
            "object_name": str(obj),
            "entity_label": "Department",
            "cancel_url": f"{reverse('academic_structure_list')}?type=department",
        },
    )


@login_required
def academic_course_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = AcademicCourseForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Course added successfully.")
        return redirect(f"{reverse('academic_structure_list')}?type=course")

    return render(request, _admin_template_for_request(request, "academic_course_form.html"),
        {
            "active": "academic",
            "form": form,
            "form_title": "Add Course",
            "form_subtitle": "Assign course to a department.",
        },
    )


@login_required
def academic_course_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AcademicCourse, pk=pk)
    form = AcademicCourseForm(request.POST or None, instance=obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Course updated successfully.")
        return redirect(f"{reverse('academic_structure_list')}?type=course")

    return render(request, _admin_template_for_request(request, "academic_course_form.html"),
        {
            "active": "academic",
            "form": form,
            "form_title": "Edit Course",
            "form_subtitle": "Update course and linked department.",
        },
    )


@login_required
def academic_course_delete(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(AcademicCourse, pk=pk)
    if request.method == "POST":
        try:
            obj.delete()
            messages.success(request, "Course deleted successfully.")
        except ProtectedError:
            messages.error(
                request,
                "Cannot delete this course because it is already linked to curriculum or existing offerings.",
            )
        return redirect(f"{reverse('academic_structure_list')}?type=course")

    return render(request, _admin_template_for_request(request, "academic_item_delete.html"),
        {
            "active": "academic",
            "object_name": str(obj),
            "entity_label": "Course",
            "cancel_url": f"{reverse('academic_structure_list')}?type=course",
        },
    )


def _admin_workload_teachers_qs(admin_user):
    actor_college = _admin_actor_college(admin_user)
    if actor_college is None:
        return User.objects.none()

    teaching_ids = CourseOffering.objects.filter(
        course__department__college=actor_college,
    ).values_list("teacher_id", flat=True)
    return (
        User.objects.filter(
            Q(role_assignments__role__role_name__in=("teacher", "supervisor"))
            & (Q(userprofile__college=actor_college) | Q(id__in=teaching_ids))
        )
        .select_related("userprofile", "userprofile__college", "userprofile__department", "userprofile__course")
        .distinct()
        .order_by("last_name", "first_name", "username")
    )


def _normalize_workload_header(value):
    return re.sub(r"[^a-z0-9]+", "_", (value or "").strip().lower()).strip("_")


def _workload_cell(row, *names):
    for name in names:
        value = (row.get(name) or "").strip()
        if value:
            return value
    return ""


def _parse_faculty_workload_csv(file_obj):
    raw = file_obj.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return [], ["CSV file is empty or missing a header row."]

    normalized_fields = [_normalize_workload_header(field) for field in reader.fieldnames]
    required = {"subject_code", "course", "year_level", "section"}
    missing = sorted(required - set(normalized_fields))
    if missing:
        return [], [f"Missing required column(s): {', '.join(missing)}."]

    rows = []
    errors = []
    for line_number, raw_row in enumerate(reader, start=2):
        row = {
            _normalize_workload_header(key): (value or "").strip()
            for key, value in raw_row.items()
            if key is not None
        }
        if not any(row.values()):
            continue
        subject_code = _workload_cell(row, "subject_code", "subject")
        course_value = _workload_cell(row, "course", "program", "course_program")
        year_level = _workload_cell(row, "year_level", "year")
        section = _workload_cell(row, "section", "class_section").upper()
        if not subject_code:
            errors.append(f"Line {line_number}: subject_code is required.")
        if not course_value:
            errors.append(f"Line {line_number}: course is required.")
        if not year_level:
            errors.append(f"Line {line_number}: year_level is required.")
        if not section:
            errors.append(f"Line {line_number}: section is required.")
        if year_level and year_level not in {"1", "2", "3", "4"}:
            errors.append(f"Line {line_number}: year_level must be 1, 2, 3, or 4.")
        if len(section) > 50:
            errors.append(f"Line {line_number}: section must be 50 characters or fewer.")
        rows.append(
            {
                "line_number": line_number,
                "subject_code": subject_code,
                "course": course_value,
                "year_level": year_level,
                "section": section,
            }
        )

    if not rows:
        errors.append("CSV file has no workload rows.")
    return rows, errors


def _resolve_workload_course(course_value, actor_college):
    course_value = (course_value or "").strip()
    qs = AcademicCourse.objects.select_related("department__college").filter(
        department__college=actor_college,
    )
    return qs.filter(Q(name__iexact=course_value) | Q(code__iexact=course_value))


def _resolve_workload_subject(subject_code, course):
    return AcademicSubject.objects.select_related("course", "curriculum").filter(
        subject_code__iexact=(subject_code or "").strip(),
        course=course,
    )


def _import_faculty_workload_for_period(file_obj, selected_teacher, period, actor_college):
    parsed_rows, import_errors = _parse_faculty_workload_csv(file_obj)
    validated_rows = []
    preview_rows = []
    seen_keys = set()

    for row in parsed_rows:
        course_matches = _resolve_workload_course(row["course"], actor_college)
        course_count = course_matches.count()
        if course_count != 1:
            if course_count == 0:
                import_errors.append(
                    f"Line {row['line_number']}: course/program '{row['course']}' was not found in {actor_college.name}."
                )
            else:
                import_errors.append(
                    f"Line {row['line_number']}: course/program '{row['course']}' matched more than one course."
                )
            continue
        course = course_matches.first()

        subject_matches = _resolve_workload_subject(row["subject_code"], course)
        subject_count = subject_matches.count()
        if subject_count != 1:
            if subject_count == 0:
                import_errors.append(
                    f"Line {row['line_number']}: subject code '{row['subject_code']}' was not found under {course.name}."
                )
            else:
                import_errors.append(
                    f"Line {row['line_number']}: subject code '{row['subject_code']}' matched more than one subject under {course.name}."
                )
            continue
        subject = subject_matches.first()

        key = (
            subject.id,
            course.id,
            selected_teacher.id,
            row["year_level"],
            row["section"],
            period.academic_year,
            period.semester,
        )
        if key in seen_keys:
            import_errors.append(
                f"Line {row['line_number']}: duplicate row for {row['subject_code']}, {course.name}, Year {row['year_level']}, Section {row['section']}."
            )
            continue
        seen_keys.add(key)
        validated_rows.append({**row, "course_obj": course, "subject_obj": subject})
        preview_rows.append(
            {
                "subject": f"{subject.subject_code} - {subject.subject_title}",
                "course": str(course),
                "year_level": row["year_level"],
                "section": row["section"],
            }
        )

    if import_errors:
        return 0, 0, import_errors, preview_rows

    created_count = 0
    updated_count = 0
    with transaction.atomic():
        for row in validated_rows:
            offering, created = CourseOffering.objects.get_or_create(
                subject=row["subject_obj"],
                course=row["course_obj"],
                teacher=selected_teacher,
                year_level=row["year_level"],
                section=row["section"],
                academic_year_ref=period.academic_year_ref,
                semester_ref=period.semester_ref,
            )
            if created:
                created_count += 1

    return created_count, updated_count, [], preview_rows


def _admin_workload_rows_for_teacher(selected_teacher, period, actor_college):
    if not selected_teacher or not period:
        return CourseOffering.objects.none()
    return (
        _filter_offerings_to_period_term(
            CourseOffering.objects.select_related(
                "subject",
                "course",
                "course__department",
                "course__department__college",
                "academic_year_ref",
                "semester_ref",
            ).filter(teacher=selected_teacher),
            period,
        )
        .filter(course__department__college=actor_college)
        .order_by("course__name", "year_level", "section", "subject__subject_code")
    )


@login_required
def faculty_workload(request, teacher_id=None):
    if not _is_secretary_role(request.user):
        return redirect("home")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("admin_dashboard")

    period_options = _sort_periods(EvaluationPeriod.objects.select_related("academic_year_ref", "semester_ref").all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    teachers = list(_admin_workload_teachers_qs(request.user))
    teacher_lookup = {teacher.id: teacher for teacher in teachers}
    selected_teacher = teacher_lookup.get(teacher_id) if teacher_id else None

    if teacher_id and selected_teacher is None:
        messages.error(request, "This faculty member is outside your admin workload scope.")
        return redirect("faculty_workload")

    form = FacultyWorkloadUploadForm(request.POST or None, request.FILES or None)
    import_errors = []
    preview_rows = []

    if request.method == "POST":
        if not selected_teacher:
            messages.error(request, "Select a faculty member before uploading a workload file.")
            return redirect("faculty_workload")
        if not period:
            messages.error(request, "Select an evaluation period before uploading a workload file.")
            return redirect("faculty_workload_detail", teacher_id=selected_teacher.id)
        if form.is_valid():
            parsed_rows, import_errors = _parse_faculty_workload_csv(form.cleaned_data["file"])
            validated_rows = []
            seen_keys = set()
            for row in parsed_rows:
                course_matches = _resolve_workload_course(row["course"], actor_college)
                course_count = course_matches.count()
                if course_count != 1:
                    if course_count == 0:
                        import_errors.append(
                            f"Line {row['line_number']}: course/program '{row['course']}' was not found in {actor_college.name}."
                        )
                    else:
                        import_errors.append(
                            f"Line {row['line_number']}: course/program '{row['course']}' matched more than one course."
                        )
                    continue
                course = course_matches.first()

                subject_matches = _resolve_workload_subject(row["subject_code"], course)
                subject_count = subject_matches.count()
                if subject_count != 1:
                    if subject_count == 0:
                        import_errors.append(
                            f"Line {row['line_number']}: subject code '{row['subject_code']}' was not found under {course.name}."
                        )
                    else:
                        import_errors.append(
                            f"Line {row['line_number']}: subject code '{row['subject_code']}' matched more than one subject under {course.name}."
                        )
                    continue
                subject = subject_matches.first()

                key = (
                    subject.id,
                    course.id,
                    selected_teacher.id,
                    row["year_level"],
                    row["section"],
                    period.academic_year,
                    period.semester,
                )
                if key in seen_keys:
                    import_errors.append(
                        f"Line {row['line_number']}: duplicate row for {row['subject_code']}, {course.name}, Year {row['year_level']}, Section {row['section']}."
                    )
                    continue
                seen_keys.add(key)
                validated_rows.append(
                    {
                        **row,
                        "course_obj": course,
                        "subject_obj": subject,
                    }
                )
                preview_rows.append(
                    {
                        "subject": f"{subject.subject_code} - {subject.subject_title}",
                        "course": str(course),
                        "year_level": row["year_level"],
                        "section": row["section"],
                    }
                )

            if import_errors:
                messages.error(request, "Workload upload was not imported. Please fix the listed row error(s).")
            else:
                created_count = 0
                updated_count = 0
                with transaction.atomic():
                    for row in validated_rows:
                        offering, created = CourseOffering.objects.get_or_create(
                            subject=row["subject_obj"],
                            course=row["course_obj"],
                            teacher=selected_teacher,
                            year_level=row["year_level"],
                            section=row["section"],
                            academic_year_ref=period.academic_year_ref,
                            semester_ref=period.semester_ref,
                        )
                        if created:
                            created_count += 1
                if created_count == 0 and updated_count == 0:
                    messages.warning(
                        request,
                        f"No new workload was imported for {_person_display_name(selected_teacher)}. The uploaded assignments already exist for this period.",
                    )
                else:
                    messages.success(
                        request,
                        f"Workload imported for {_person_display_name(selected_teacher)}: {created_count} added, {updated_count} updated.",
                    )
                return redirect(f"{reverse('faculty_workload_detail', args=[selected_teacher.id])}?period={period.id}")
        else:
            import_errors = [
                str(error)
                for field_errors in form.errors.values()
                for error in field_errors
            ]

    workload_qs = CourseOffering.objects.none()
    if selected_teacher and period:
        workload_qs = (
            _filter_offerings_to_period_term(
                CourseOffering.objects.select_related(
                    "subject",
                    "course",
                    "course__department",
                    "course__department__college",
                    "academic_year_ref",
                    "semester_ref",
                ).filter(teacher=selected_teacher),
                period,
            )
            .filter(course__department__college=actor_college)
            .order_by("course__name", "year_level", "section", "subject__subject_code")
        )

    return render(
        request,
        _admin_template_for_request(request, "faculty_workload.html"),
        {
            "active": "workload",
            "actor_college": actor_college,
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "teachers": teachers,
            "selected_teacher": selected_teacher,
            "workload_rows": list(workload_qs),
            "form": form,
            "import_errors": import_errors,
            "preview_rows": preview_rows,
        },
    )


@login_required
def course_offering_list(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("admin_dashboard")
    q = ((request.POST.get("q") if request.method == "POST" else request.GET.get("q")) or "").strip()
    selected_course_id = (
        (request.POST.get("course_filter") if request.method == "POST" else request.GET.get("course")) or ""
    ).strip()
    period_options = _sort_periods(EvaluationPeriod.objects.select_related("academic_year_ref", "semester_ref").all())
    selected_period_id = (
        (request.POST.get("period") if request.method == "POST" else request.GET.get("period")) or ""
    ).strip()
    open_period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
    selected_period = None
    if selected_period_id.isdigit():
        selected_period = EvaluationPeriod.objects.filter(id=int(selected_period_id)).first()
    if not selected_period:
        selected_period = open_period or (period_options[0] if period_options else None)
    academic_year_filter = (getattr(selected_period, "academic_year", "") or "").strip()
    semester_filter = (getattr(selected_period, "semester", "") or "").strip()

    offerings_scope = CourseOffering.objects.select_related(
        "course",
        "course__department",
        "course__department__college",
    )
    if actor_college:
        offerings_scope = offerings_scope.filter(course__department__college=actor_college)

    course_options = list(
        AcademicCourse.objects.select_related("department", "department__college")
        .filter(department__college=actor_college)
        .order_by("name", "code")
    )
    selected_course = None
    if selected_course_id.isdigit():
        selected_course = next((course for course in course_options if course.id == int(selected_course_id)), None)
    if not selected_course:
        selected_course_id = ""

    workload_teachers = list(_admin_workload_teachers_qs(request.user))
    workload_teacher_lookup = {teacher.id: teacher for teacher in workload_teachers}
    selected_workload_teacher_id = (
        (request.POST.get("workload_teacher") if request.method == "POST" else request.GET.get("workload_teacher")) or ""
    ).strip()
    selected_workload_teacher = None
    if selected_workload_teacher_id.isdigit():
        selected_workload_teacher = workload_teacher_lookup.get(int(selected_workload_teacher_id))

    faculty_matches = []
    if q:
        q_lower = q.lower()
        faculty_matches = [
            teacher
            for teacher in workload_teachers
            if q_lower
            in " ".join(
                [
                    teacher.get_full_name(),
                    teacher.username,
                    teacher.email,
                    getattr(getattr(teacher, "userprofile", None), "faculty_id", "") or "",
                    getattr(getattr(getattr(teacher, "userprofile", None), "course", None), "name", "") or "",
                ]
            ).lower()
        ]
        if selected_workload_teacher is None and len(faculty_matches) == 1:
            selected_workload_teacher = faculty_matches[0]

    workload_upload_form = FacultyWorkloadUploadForm()
    import_errors = []

    if request.method == "POST" and request.POST.get("workload_upload") == "1":
        workload_upload_form = FacultyWorkloadUploadForm(request.POST, request.FILES)
        if selected_workload_teacher is None:
            messages.error(request, "Select a faculty member before uploading a workload file.")
        elif not selected_period:
            messages.error(request, "Select an evaluation period before uploading a workload file.")
        elif not selected_period.is_open:
            messages.error(request, "Workload upload is unavailable because this evaluation period is closed.")
        elif workload_upload_form.is_valid():
            created_count, updated_count, import_errors, _preview_rows = _import_faculty_workload_for_period(
                workload_upload_form.cleaned_data["file"],
                selected_workload_teacher,
                selected_period,
                actor_college,
            )
            if import_errors:
                messages.error(request, "Workload upload was not imported. Please fix the listed row error(s).")
            else:
                if created_count == 0 and updated_count == 0:
                    messages.warning(
                        request,
                        f"No new workload was imported for {_person_display_name(selected_workload_teacher)}. The uploaded assignments already exist for this period.",
                    )
                else:
                    messages.success(
                        request,
                        f"Workload imported for {_person_display_name(selected_workload_teacher)}: {created_count} added, {updated_count} updated.",
                    )
                redirect_params = {
                    "period": selected_period.id,
                    "q": q or selected_workload_teacher.get_full_name() or selected_workload_teacher.username,
                    "workload_teacher": selected_workload_teacher.id,
                }
                if selected_course_id:
                    redirect_params["course"] = selected_course_id
                return redirect(f"{reverse('course_offering_list')}?{urlencode(redirect_params)}")
        else:
            import_errors = [
                str(error)
                for field_errors in workload_upload_form.errors.values()
                for error in field_errors
            ]

    academic_year_options = sorted(
        {
            (period.academic_year or "").strip()
            for period in period_options
            if (period.academic_year or "").strip()
        },
        key=_academic_year_sort_value,
        reverse=True,
    )

    mapped_curriculum_ids = set()
    mapped_year_levels_by_curriculum = {}
    if selected_period:
        mapping_qs = EvaluationPeriodCurriculum.objects.filter(
            period=selected_period,
            is_active=True,
            course__department__college=actor_college,
        ).select_related("curriculum", "course")
        if selected_course:
            mapping_qs = mapping_qs.filter(course=selected_course)
        for mapping in mapping_qs:
            mapped_curriculum_ids.add(mapping.curriculum_id)
            mapped_year_levels_by_curriculum.setdefault(mapping.curriculum_id, set()).add(mapping.year_level)

    rows = []
    term_groups = []
    if selected_period and mapped_curriculum_ids:
        subjects_qs = AcademicSubject.objects.select_related(
            "curriculum",
            "course",
            "course__department",
            "course__department__college",
        )
        mapped_subject_filter = Q()
        for curriculum_id, year_levels in mapped_year_levels_by_curriculum.items():
            if year_levels:
                mapped_subject_filter |= Q(curriculum_id=curriculum_id, year_level__in=year_levels)
        subjects_qs = subjects_qs.filter(mapped_subject_filter) if mapped_subject_filter else subjects_qs.none()
        if semester_filter:
            subjects_qs = subjects_qs.filter(_subject_semester_q(semester_filter))
        all_subject_rows = list(subjects_qs.order_by("year_level", "semester", "subject_code", "subject_title"))
        rows = all_subject_rows

        offerings_qs = (
            CourseOffering.objects.select_related(
                "teacher",
                "subject",
                "subject__curriculum",
                "course",
                "course__department",
                "course__department__college",
            )
            .filter(subject_id__in=[row.id for row in rows])
            .order_by(
                "subject__year_level",
                "subject__semester",
                "subject__subject_code",
                "section",
                "id",
            )
        )
        if academic_year_filter:
            offerings_qs = offerings_qs.filter(academic_year_ref__ay_name=academic_year_filter)
        if semester_filter:
            offerings_qs = offerings_qs.filter(semester_ref__semester_name=semester_filter)
        offerings = list(offerings_qs)

        if selected_period and offerings:
            codes = (
                EvaluationCode.objects.filter(
                    offering_id__in=[item.id for item in offerings],
                    period=selected_period,
                )
                .order_by("-is_active", "-created_at", "-id")
            )
            code_by_offering = {}
            for code in codes:
                code_by_offering.setdefault(code.offering_id, code)
            for item in offerings:
                item.current_period_code = code_by_offering.get(item.id)
        else:
            for item in offerings:
                item.current_period_code = None

        offerings_by_subject = {}
        for offering in offerings:
            offerings_by_subject.setdefault(offering.subject_id, []).append(offering)

        grouped_rows = {}
        for row in rows:
            semester_normalized = (row.semester or "").strip().lower()
            if semester_normalized in {"1", "1st", "first", "first semester"}:
                row.offering_semester = "1st"
            elif semester_normalized in {"2", "2nd", "second", "second semester"}:
                row.offering_semester = "2nd"
            else:
                row.offering_semester = ""
            row.has_assignable_semester = bool(row.offering_semester)
            row.offering_rows = offerings_by_subject.get(row.id, [])

            year_label = (row.year_level or "").strip() or "Unspecified Year"
            semester_label = (row.semester or "").strip() or "Unspecified Semester"
            key = (year_label, semester_label)
            group = grouped_rows.setdefault(
                key,
                {
                    "year_label": year_label,
                    "semester_label": semester_label,
                    "rows": [],
                    "assignments_count": 0,
                    "sections": set(),
                },
            )
            group["rows"].append(row)
            group["assignments_count"] += len(row.offering_rows)
            for offering in row.offering_rows:
                offering.teacher.assignment_option_label = _teacher_assignment_option_label(offering.teacher)
                section_value = (offering.section or "").strip()
                if section_value:
                    group["sections"].add(section_value)

        semester_label_for_empty_groups = (semester_filter or "").strip()
        if semester_label_for_empty_groups.lower() in {"1st", "first", "first semester"}:
            semester_label_for_empty_groups = "1"
        elif semester_label_for_empty_groups.lower() in {"2nd", "second", "second semester"}:
            semester_label_for_empty_groups = "2"
        if semester_label_for_empty_groups:
            for year_level in ("1", "2", "3", "4"):
                grouped_rows.setdefault(
                    (year_level, semester_label_for_empty_groups),
                    {
                        "year_label": year_level,
                        "semester_label": semester_label_for_empty_groups,
                        "rows": [],
                        "assignments_count": 0,
                        "sections": set(),
                    },
                )

        term_groups = [
            grouped_rows[key]
            for key in sorted(
                grouped_rows.keys(),
                key=lambda item: (_year_level_sort_value(item[0]), _semester_sort_value(item[1])),
            )
        ]
        for group in term_groups:
            group["sections"] = sorted(group["sections"])

    teaching_user_ids = offerings_scope.values_list("teacher_id", flat=True)
    teacher_qs = User.objects.select_related("userprofile", "userprofile__college").filter(
        Q(role_assignments__role__role_name__in=("teacher", "supervisor")) | Q(id__in=teaching_user_ids)
    )
    teachers = list(teacher_qs.distinct())
    for teacher in teachers:
        teacher.assignment_option_label = _teacher_assignment_option_label(teacher)
    teachers.sort(
        key=lambda teacher: (
            0
            if actor_college
            and getattr(getattr(teacher, "userprofile", None), "college_id", None) == actor_college.id
            else 1,
            (getattr(getattr(getattr(teacher, "userprofile", None), "college", None), "name", "") or "").lower(),
            (teacher.last_name or "").lower(),
            (teacher.first_name or "").lower(),
            (teacher.username or "").lower(),
        )
    )

    return render(
        request,
        _admin_template_for_request(request, "course_offering_list.html"),
        {
            "active": "offerings",
            "q": q,
            "rows": rows,
            "term_groups": term_groups,
            "teachers": teachers,
            "course_options": course_options,
            "selected_course": selected_course,
            "selected_course_id": selected_course_id,
            "period_options": period_options,
            "selected_period": selected_period,
            "selected_period_id": str(selected_period.id) if selected_period else "",
            "academic_year_filter": academic_year_filter,
            "academic_year_options": academic_year_options,
            "semester_filter": semester_filter,
            "open_period": open_period,
            "section_choices": CourseOfferingForm.SECTION_CHOICES,
            "workload_upload_form": workload_upload_form,
            "workload_teachers": workload_teachers,
            "faculty_matches": faculty_matches,
            "selected_workload_teacher": selected_workload_teacher,
            "workload_rows": list(_admin_workload_rows_for_teacher(selected_workload_teacher, selected_period, actor_college)),
            "import_errors": import_errors,
        },
    )


def _code_period_from_request(request):
    period_id = (
        (request.POST.get("period") or "").strip()
        or (request.POST.get("period_id") or "").strip()
        or (request.GET.get("period") or "").strip()
    )
    if not period_id:
        next_url = (request.POST.get("next") or request.GET.get("next") or "").strip()
        if next_url:
            period_values = parse_qs(urlparse(next_url).query).get("period") or []
            period_id = (period_values[0] if period_values else "").strip()
    if period_id.isdigit():
        return EvaluationPeriod.objects.filter(id=int(period_id)).first()
    return None


def _offering_matches_period(offering, period):
    if not offering or not period:
        return False
    return _filter_offerings_to_period_term(CourseOffering.objects.filter(pk=offering.pk), period).exists()


def _ensure_period_code_for_offering(offering, period, created_by):
    """
    Ensure the offering has an ACTIVE code in the selected evaluation period.

    Returns:
    - (code_obj, period_obj, status)
      status in {"created", "reactivated", "exists", "no_selected_period", "period_closed", "period_mismatch"}
    """
    if not period:
        return None, None, "no_selected_period"
    if not period.is_open:
        return None, period, "period_closed"
    if not _offering_matches_period(offering, period):
        return None, period, "period_mismatch"

    existing = (
        EvaluationCode.objects.filter(offering=offering, period=period)
        .order_by("-is_active", "-created_at", "-id")
        .first()
    )
    if existing:
        if not existing.is_active:
            existing.is_active = True
            existing.save(update_fields=["is_active"])
            return existing, period, "reactivated"
        return existing, period, "exists"

    try:
        created = EvaluationCode.objects.create(
            offering=offering,
            period=period,
            created_by=created_by,
            is_active=True,
        )
        return created, period, "created"
    except IntegrityError:
        # Safety fallback for race conditions on unique(offering, period).
        existing = (
            EvaluationCode.objects.filter(offering=offering, period=period)
            .order_by("-is_active", "-created_at", "-id")
            .first()
        )
        if existing:
            if not existing.is_active:
                existing.is_active = True
                existing.save(update_fields=["is_active"])
                return existing, period, "reactivated"
            return existing, period, "exists"
        raise


@login_required
def course_offering_generate_code(request, pk):
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"

    def respond(level, message_text, status=200, code_value="", offering_id=None):
        # Keep code generation silent on success/info; only surface explicit errors.
        outgoing_message = message_text if level == "error" else ""
        if is_ajax:
            return JsonResponse(
                {
                    "ok": level != "error",
                    "level": level,
                    "message": outgoing_message,
                    "code_value": code_value or "",
                    "offering_id": offering_id,
                },
                status=status,
            )
        if level == "error":
            messages.error(request, message_text)
        return _redirect_to_next_or_default(request, "course_offering_list")

    if not _is_secretary_role(request.user):
        if is_ajax:
            return JsonResponse({"ok": False, "level": "error", "message": "Unauthorized."}, status=403)
        return redirect("home")

    offering = get_object_or_404(
        CourseOffering.objects.select_related("course", "course__department", "course__department__college"),
        pk=pk,
    )
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        return respond(
            "error",
            "Your admin account is not assigned to a college yet.",
            status=403,
        )
    if actor_college and not _offering_belongs_to_college(offering, actor_college):
        return respond("error", "You can only manage offerings under your assigned college.", status=403)

    selected_period = _code_period_from_request(request)
    code_obj, _period, status = _ensure_period_code_for_offering(
        offering=offering,
        period=selected_period,
        created_by=request.user,
    )
    if status == "no_selected_period":
        return respond("error", "Select an evaluation period before generating a code.", status=400)
    if status == "period_closed":
        return respond("error", "Cannot generate a code because the selected evaluation period is closed.", status=400)
    if status == "period_mismatch":
        return respond("error", "Cannot generate a code because this class does not belong to the selected period.", status=400)
    if status == "reactivated":
        return respond(
            "success",
            f"Existing code reactivated: {code_obj.code_value}",
            code_value=code_obj.code_value,
            offering_id=offering.id,
        )
    if status == "exists":
        return respond(
            "info",
            f"Code already exists for this class: {code_obj.code_value}",
            code_value=code_obj.code_value,
            offering_id=offering.id,
        )
    if status == "created":
        return respond(
            "success",
            f"Code generated: {code_obj.code_value}",
            code_value=code_obj.code_value,
            offering_id=offering.id,
        )
    return respond("error", "Unable to generate code.", status=500)


@login_required
def course_offering_add(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect("course_offering_list")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("course_offering_list")
    form = CourseOfferingForm(request.POST, actor_college=actor_college)
    if form.is_valid():
        obj = form.save()
        messages.success(request, "Course offering added successfully.")
        _auto_code, _period, _auto_status = _ensure_period_code_for_offering(
            offering=obj,
            period=_code_period_from_request(request),
            created_by=request.user,
        )
        if _auto_status == "period_closed":
            messages.warning(request, "No code was generated because the selected evaluation period is closed.")
        elif _auto_status == "period_mismatch":
            messages.warning(request, "No code was generated because this class does not belong to the selected period.")
        elif _auto_status == "no_selected_period":
            messages.warning(request, "No code was generated because no evaluation period was selected.")
        redirect_params = {}
        redirect_period = (request.POST.get("period") or "").strip()
        if redirect_period.isdigit():
            redirect_params["period"] = redirect_period
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        redirect_q = (request.POST.get("q") or "").strip()
        if redirect_q:
            redirect_params["q"] = redirect_q
        redirect_url = reverse("course_offering_list")
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"
        return redirect(redirect_url)

    errors = []
    for field_errors in form.errors.values():
        errors.extend(field_errors)
    if errors:
        messages.error(request, "Unable to add course offering: " + " | ".join(str(err) for err in errors[:4]))
    else:
        messages.error(request, "Unable to add course offering. Please check the form values.")
    redirect_params = {}
    redirect_period = (request.POST.get("period") or "").strip()
    if redirect_period.isdigit():
        redirect_params["period"] = redirect_period
    redirect_course = (request.POST.get("course_filter") or "").strip()
    if redirect_course.isdigit():
        redirect_params["course"] = redirect_course
    redirect_q = (request.POST.get("q") or "").strip()
    if redirect_q:
        redirect_params["q"] = redirect_q
    redirect_url = reverse("course_offering_list")
    if redirect_params:
        redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"
    return redirect(redirect_url)


@login_required
def course_offering_edit(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("course_offering_list")
    obj = get_object_or_404(
        CourseOffering.objects.select_related("course", "course__department", "course__department__college"),
        pk=pk,
    )
    if actor_college and not _offering_belongs_to_college(obj, actor_college):
        messages.error(request, "You can only manage offerings under your assigned college.")
        return redirect("course_offering_list")

    form = CourseOfferingForm(request.POST or None, instance=obj, actor_college=actor_college)
    if request.method == "POST" and form.is_valid():
        updated_obj = form.save()
        messages.success(request, "Course offering updated successfully.")
        _auto_code, _period, _auto_status = _ensure_period_code_for_offering(
            offering=updated_obj,
            period=_code_period_from_request(request),
            created_by=request.user,
        )
        if _auto_status == "period_closed":
            messages.warning(request, "No code was generated because the selected evaluation period is closed.")
        elif _auto_status == "period_mismatch":
            messages.warning(request, "No code was generated because this class does not belong to the selected period.")
        elif _auto_status == "no_selected_period":
            messages.warning(request, "No code was generated because no evaluation period was selected.")
        redirect_params = {}
        redirect_period = (request.POST.get("period") or "").strip()
        if redirect_period.isdigit():
            redirect_params["period"] = redirect_period
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        redirect_q = (request.POST.get("q") or "").strip()
        if redirect_q:
            redirect_params["q"] = redirect_q
        redirect_url = reverse("course_offering_list")
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"
        return redirect(redirect_url)
    if request.method == "POST":
        errors = []
        for field_errors in form.errors.values():
            errors.extend(field_errors)
        if errors:
            messages.error(
                request,
                "Unable to update course offering: " + " | ".join(str(err) for err in errors[:4]),
            )
        else:
            messages.error(request, "Unable to update course offering. Please check the form values.")
        redirect_params = {}
        redirect_period = (request.POST.get("period") or "").strip()
        if redirect_period.isdigit():
            redirect_params["period"] = redirect_period
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        redirect_q = (request.POST.get("q") or "").strip()
        if redirect_q:
            redirect_params["q"] = redirect_q
        redirect_url = reverse("course_offering_list")
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"
        return redirect(redirect_url)

    subject_rows_qs = AcademicSubject.objects.select_related(
        "curriculum",
        "course",
        "course__department",
        "course__department__college",
    )
    curriculum_rows_qs = AcademicCurriculum.objects.select_related(
        "course",
        "course__department",
        "course__department__college",
    )
    if actor_college:
        subject_rows_qs = subject_rows_qs.filter(course__department__college=actor_college)
        curriculum_rows_qs = curriculum_rows_qs.filter(course__department__college=actor_college)
    subject_rows = subject_rows_qs.order_by(
        "course__department__college__name",
        "course__department__name",
        "course__name",
        "curriculum__curriculum_name",
        "subject_code",
        "subject_title",
    )
    curriculum_rows = curriculum_rows_qs.order_by(
        "course__department__college__name",
        "course__department__name",
        "course__name",
        "curriculum_name",
    )

    return render(
        request,
        _admin_template_for_request(request, "course_offering_form.html"),
        {
            "active": "offerings",
            "form": form,
            "form_title": "Edit Course Offering",
            "form_subtitle": "Update assigned instructor, course, subject details, academic year, and semester.",
            "offering": obj,
            "curriculum_rows": curriculum_rows,
            "subject_rows": subject_rows,
            "subject_catalog_enabled": subject_rows.exists(),
        },
    )


@login_required
def course_offering_delete(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(
            request,
            "Your admin account is not assigned to a college yet. Ask the superadmin to assign one first.",
        )
        return redirect("course_offering_list")
    obj = get_object_or_404(
        CourseOffering.objects.select_related("course", "course__department", "course__department__college"),
        pk=pk,
    )
    if actor_college and not _offering_belongs_to_college(obj, actor_college):
        messages.error(request, "You can only manage offerings under your assigned college.")
        return redirect("course_offering_list")

    feedback_count = Feedback.objects.filter(offering=obj).count()
    enrollment_count = StudentEnrollment.objects.filter(offering=obj).count()
    can_delete = feedback_count == 0 and enrollment_count == 0

    if request.method == "POST":
        redirect_q = (request.POST.get("q") or "").strip()
        redirect_params = {}
        redirect_period = (request.POST.get("period") or "").strip()
        if redirect_period.isdigit():
            redirect_params["period"] = redirect_period
        redirect_course = (request.POST.get("course_filter") or "").strip()
        if redirect_course.isdigit():
            redirect_params["course"] = redirect_course
        if redirect_q:
            redirect_params["q"] = redirect_q
        redirect_url = reverse("course_offering_list")
        if redirect_params:
            redirect_url = f"{redirect_url}?{urlencode(redirect_params)}"

        if not can_delete:
            messages.error(
                request,
                "Cannot delete this offering because it already has enrollment or evaluation records.",
            )
            return redirect(redirect_url)
        obj.delete()
        messages.success(request, "Course offering deleted successfully.")
        return redirect(redirect_url)

    return render(
        request,
        _admin_template_for_request(request, "course_offering_delete.html"),
        {
            "active": "offerings",
            "offering": obj,
            "cancel_url": reverse("course_offering_list"),
            "feedback_count": feedback_count,
            "enrollment_count": enrollment_count,
            "can_delete": can_delete,
        },
    )


@login_required
def evaluation_period_list(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    q = (request.GET.get("q") or "").strip()
    rows = EvaluationPeriod.objects.all().order_by("-is_open", "-start_date", "-id")
    if q:
        rows = rows.filter(
            Q(name__icontains=q)
            | Q(academic_year_ref__ay_name__icontains=q)
            | Q(semester_ref__semester_name__icontains=q)
        )
    pagination = _paginate(request, rows)
    rows = pagination["rows"]

    return render(request, _admin_template_for_request(request, "evaluation_period_list.html"),
        {
            "active": "period",
            "rows": rows,
            "q": q,
            **pagination,
            "pagination_label": "period",
            "pagination_aria_label": "Evaluation period pagination",
        },
    )


@login_required
def evaluation_period_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = EvaluationPeriodForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        obj = form.save()
        messages.success(request, "Evaluation period created successfully.")
        return redirect("evaluation_period_list")

    return render(request, _admin_template_for_request(request, "evaluation_period_add.html"),
        {
            "active": "period",
            "form": form,
        },
    )


@login_required
def evaluation_period_edit(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(EvaluationPeriod, pk=pk)
    form = EvaluationPeriodForm(request.POST or None, instance=obj)

    if request.method == "POST" and form.is_valid():
        obj = form.save()
        messages.success(request, "Evaluation period updated successfully.")
        return redirect("evaluation_period_list")

    return render(request, _admin_template_for_request(request, "evaluation_period_edit.html"),
        {
            "active": "period",
            "form": form,
            "period_obj": obj,
        },
    )


@login_required
def evaluation_period_delete(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    obj = get_object_or_404(EvaluationPeriod, pk=pk)

    if request.method == "POST":
        obj.delete()
        messages.success(request, "Evaluation period deleted successfully.")
        return redirect("evaluation_period_list")

    return render(request, _admin_template_for_request(request, "evaluation_period_delete.html"),
        {
            "active": "period",
            "object": obj,
        },
    )


@login_required
def evaluation_period_toggle_open(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")
    if request.method != "POST":
        return redirect("evaluation_period_list")

    obj = get_object_or_404(EvaluationPeriod, pk=pk)
    obj.is_open = not obj.is_open

    obj.save(update_fields=["is_open"])

    if obj.is_open:
        messages.success(request, f"{_period_label(obj)} is now OPEN.")
    else:
        messages.success(request, f"{_period_label(obj)} is now CLOSED.")

    return redirect("evaluation_period_list")


@login_required
def questionnaire_list(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    evaluator_type = (request.GET.get("type") or "student").strip().lower()
    valid_types = {"student", "supervisor"}
    if evaluator_type not in valid_types:
        evaluator_type = "student"

    rows = QuestionnaireQuestion.objects.filter(evaluator_type=evaluator_type).order_by("order", "id")
    pagination = _paginate(request, rows)
    rows = pagination["rows"]
    return render(request, _admin_template_for_request(request, "questionnaire_list.html"),
        {
            "active": "questionnaire",
            "current_type": evaluator_type,
            "rows": rows,
            **pagination,
            "pagination_label": "question",
            "pagination_aria_label": "Questionnaire pagination",
        },
    )


@login_required
def questionnaire_load_cmo_defaults(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect("questionnaire_list")

    student_ids = _upsert_questionnaire_set(
        evaluator_type="student",
        records=DEFAULT_STUDENT_SET_QUESTIONS,
        default_section_descriptions=STUDENT_SET_SECTIONS,
    )
    supervisor_ids = _upsert_questionnaire_set(
        evaluator_type="supervisor",
        records=DEFAULT_SUPERVISOR_SEF_QUESTIONS,
        default_section_descriptions=STUDENT_SET_SECTIONS,
    )

    QuestionnaireQuestion.objects.filter(evaluator_type="student").exclude(id__in=student_ids).update(is_active=False)
    QuestionnaireQuestion.objects.filter(evaluator_type="supervisor").exclude(id__in=supervisor_ids).update(is_active=False)

    messages.success(
        request,
        "CMO Annex A (Student SET) and Annex B (Supervisor SEF) questionnaires were loaded successfully.",
    )
    return redirect("questionnaire_list")


@login_required
def questionnaire_add(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    initial_type = (request.GET.get("type") or "student").strip().lower()
    if initial_type not in {"student", "supervisor"}:
        initial_type = "student"

    form = QuestionnaireQuestionForm(
        request.POST or None,
        initial={"evaluator_type": initial_type},
    )

    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.created_by = request.user
        obj.save()
        messages.success(request, "Question added to questionnaire.")
        return redirect(f"{reverse('questionnaire_list')}?type={obj.evaluator_type}")

    if request.method == "POST" and request.POST.get("_from_modal") == "1":
        errors = []
        for field_errors in form.errors.values():
            errors.extend(field_errors)
        if errors:
            messages.error(
                request,
                "Unable to add question: " + " | ".join(str(err) for err in errors[:4]),
            )
        else:
            messages.error(request, "Unable to add question. Please check the form values.")
        return redirect(f"{reverse('questionnaire_list')}?type={initial_type}&open_add=1")

    return render(request, _admin_template_for_request(request, "questionnaire_add.html"),
        {
            "active": "questionnaire",
            "form": form,
        },
    )


@login_required
def questionnaire_edit(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")

    obj = get_object_or_404(QuestionnaireQuestion, pk=pk)
    form = QuestionnaireQuestionForm(request.POST or None, instance=obj)

    if request.method == "POST" and form.is_valid():
        obj = form.save()
        messages.success(request, "Question updated successfully.")
        return redirect(f"{reverse('questionnaire_list')}?type={obj.evaluator_type}")

    return render(request, _admin_template_for_request(request, "questionnaire_edit.html"),
        {
            "active": "questionnaire",
            "form": form,
            "question": obj,
        },
    )


@login_required
def questionnaire_delete(request, pk):
    if not _is_secretary_role(request.user):
        return redirect("home")

    obj = get_object_or_404(QuestionnaireQuestion, pk=pk)

    if request.method == "POST":
        evaluator_type = obj.evaluator_type
        obj.delete()
        messages.success(request, "Question deleted successfully.")
        return redirect(f"{reverse('questionnaire_list')}?type={evaluator_type}")

    return render(request, _admin_template_for_request(request, "questionnaire_delete.html"),
        {
            "active": "questionnaire",
            "object": obj,
        },
    )


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_ifer_report(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    (
        period,
        selected_release,
        released_reports,
        released_period_options,
    ) = _selected_released_report(request, request.user)

    ifer = _build_ifer_data(request.user, period) if period else None
    development_plan = _development_plan_for_teacher(request.user, period) if period and selected_release else None
    subject_rows = _build_teacher_subject_rows(request.user, period) if period and selected_release else []
    selected_release_sender = ""
    if selected_release and selected_release.sent_by:
        sender_name = selected_release.sent_by.get_full_name() or selected_release.sent_by.username
        selected_release_sender = f" by {sender_name}"
    return render(
        request,
        "teacher/teacher_ifer_report.html",
        {
            "active": "reports",
            "period": period,
            "ifer": ifer,
            "development_plan": development_plan,
            "subject_rows": subject_rows,
            "selected_release": selected_release,
            "selected_release_sender": selected_release_sender,
            "released_reports": released_reports,
            "released_period_options": released_period_options,
            "selected_period_id": str(period.id) if period else "",
        },
    )


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_ifer_report_export_pdf(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")
    ifer = _build_ifer_data(request.user, period) if period else {}
    filename_prefix = "evaluation_report"
    try:
        pdf_content = _build_individual_faculty_report_styled_pdf(request.user, period, ifer)
    except Exception:
        # Safety fallback: preserve export availability if styled renderer hits unexpected edge cases.
        lines = _build_individual_faculty_report_pdf_lines(request.user, period, ifer)
        pdf_content = _build_pdf_from_lines(lines)
    response = HttpResponse(pdf_content, content_type="application/pdf")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename(filename_prefix, period, 'pdf')}\""
    )
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_ifer_report_export_docx(request, annex):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    annex = (annex or "").strip().lower()
    if annex not in {"c", "d"}:
        return HttpResponse("Unknown annex export.", status=404)

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")

    ifer = _build_ifer_data(request.user, period) if period else {}
    development_plan = _development_plan_for_teacher(request.user, period)
    approval = EvaluationReportApproval.objects.filter(
        teacher=request.user,
        period=period,
        status="approved",
    ).select_related("approved_by").first()
    context = build_annex_docx_context(
        request.user,
        period,
        ifer,
        development_plan=development_plan,
        approval=approval,
    )
    content = render_annex_docx(annex, context)
    response = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('annex_' + annex, period, 'docx')}\""
    )
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_ifer_report_export_excel(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")
    ifer = _build_ifer_data(request.user, period) if period else None
    subtitle = f"Semester/Term: {_period_label(period)}"
    export_rows = []
    if ifer:
        for row in ifer["rows"]:
            offering = row["offering"]
            year_level = (getattr(offering, "year_level", "") or "").strip()
            section = (getattr(offering, "section", "") or "").strip()
            class_section = f"{year_level}{section}" if (year_level or section) else "-"
            export_rows.append(
                [
                    row["seq"],
                    offering.course_code,
                    class_section,
                    row["num_students"],
                    round(row["avg_set_rating"], 2),
                    round(row["weighted_set_score"], 2),
                ]
            )
        export_rows.append(
            [
                "TOTAL",
                "",
                "",
                ifer["total_students"],
                "",
                round(ifer["total_weighted_set_score"], 2),
            ]
        )
        export_rows.append([])
        export_rows.append(["Overall SET Rating", round(ifer["overall_set_rating"], 2)])
        export_rows.append(["SEF Rating", round(ifer["sef_rating"], 2)])
        _append_excel_sentiment_summary(export_rows, ifer.get("sentiment_summary"), title="Sentiment Summary")
        _append_excel_comments(export_rows, ifer.get("anonymous_comments"), title="Comments and Suggestions")

    excel_xml = _build_excel_xml(
        sheet_name="Evaluation Report",
        title="Annex C - Individual Faculty Evaluation Report",
        subtitle=subtitle,
        headers=[
            "Seq",
            "Course Code",
            "Class Section",
            "Students",
            "Avg SET",
            "Weighted SET",
        ],
        rows=export_rows,
    )
    filename_prefix = "evaluation_report"

    response = HttpResponse(excel_xml, content_type="application/vnd.ms-excel; charset=utf-8")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename(filename_prefix, period, 'xls')}\""
    )
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_subject_report_export_pdf(request, offering_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")

    offering_qs = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=request.user),
        period,
    )
    offering = get_object_or_404(offering_qs, id=offering_id)

    feedbacks = Feedback.objects.filter(
        teacher=request.user,
        evaluator_role="student",
        offering=offering,
        period=period,
    ).order_by("-created_at")

    total_responses = feedbacks.count()
    avg_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
    avg_score = feedbacks.aggregate(avg=Avg("total_questionnaire_score"))["avg"] or 0.0
    positive_count = feedbacks.filter(predicted_label__iexact="positive").count()
    negative_count = feedbacks.filter(predicted_label__iexact="negative").count()

    teacher_name = request.user.get_full_name() or request.user.username
    subject_name = f"{offering.course_code} - {offering.course_name}"
    semester_label = offering.get_semester_display()
    period_label = _period_label(period)

    lines = [
        "Per-Subject Evaluation Report",
        f"Faculty: {teacher_name}",
        f"Subject: {subject_name}",
        f"Semester: {semester_label}",
        f"Period: {period_label}",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "Summary",
        f"Total student responses: {total_responses}",
        f"Average SET rating: {avg_rating:.2f}",
        f"Average questionnaire score: {avg_score:.2f}",
        (
            "Sentiment counts: "
            f"Positive={positive_count}, Negative={negative_count}"
        ),
        "",
    ]

    submission_rows = []
    for idx, fb in enumerate(feedbacks, start=1):
        sentiment = (fb.predicted_label or "-").title()
        submission_rows.append(
            [
                str(idx),
                str(fb.total_questionnaire_score or 0),
                f"{fb.computed_rating:.2f}",
                sentiment,
                fb.created_at.strftime("%Y-%m-%d"),
            ]
        )

    lines.extend(
        _build_pdf_table_lines(
            title="Per-Submission Results",
            subtitle="",
            headers=["#", "Score", "Rating", "Sentiment", "Date"],
            rows=submission_rows,
            column_widths=[4, 10, 10, 14, 14],
        )
    )

    comment_rows = [
        fb.text.strip()
        for fb in feedbacks
        if fb.text and fb.text.strip() and fb.text.strip().lower() != "no additional comments."
    ][:8]
    if comment_rows:
        lines.append("")
        lines.append("Sample Comments")
        for idx, text in enumerate(comment_rows, start=1):
            flattened = " ".join(text.split())
            lines.append(f"{idx}. {flattened[:160]}")

    pdf_content = _build_pdf_from_lines(lines)
    response = HttpResponse(pdf_content, content_type="application/pdf")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('subject_report', period, 'pdf')}\""
    )
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_subject_report_export_excel(request, offering_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")

    offering_qs = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=request.user),
        period,
    )
    offering = get_object_or_404(offering_qs, id=offering_id)

    feedbacks = Feedback.objects.filter(
        teacher=request.user,
        evaluator_role="student",
        offering=offering,
        period=period,
    ).order_by("-created_at")

    total_responses = feedbacks.count()
    avg_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
    avg_score = feedbacks.aggregate(avg=Avg("total_questionnaire_score"))["avg"] or 0.0
    positive_count = feedbacks.filter(predicted_label__iexact="positive").count()
    negative_count = feedbacks.filter(predicted_label__iexact="negative").count()
    other_count = max(total_responses - positive_count - negative_count, 0)

    teacher_name = request.user.get_full_name() or request.user.username
    subject_name = f"{offering.course_code} - {offering.course_name}"
    semester_label = offering.get_semester_display()
    period_label = _period_label(period)

    export_rows = []
    for idx, fb in enumerate(feedbacks, start=1):
        sentiment = (fb.predicted_label or "-").title()
        comment = " ".join((fb.text or "").split())
        export_rows.append(
            [
                idx,
                fb.total_questionnaire_score or 0,
                round(fb.computed_rating or 0, 2),
                sentiment,
                fb.created_at.strftime("%Y-%m-%d"),
                comment[:220],
            ]
        )

    export_rows.extend(
        [
            [],
            ["Summary"],
            ["Total student responses", total_responses],
            ["Average SET rating", round(avg_rating, 2)],
            ["Average questionnaire score", round(avg_score, 2)],
            ["Positive sentiment", positive_count],
            ["Negative sentiment", negative_count],
        ]
    )

    subtitle = (
        f"{teacher_name} | {subject_name} | Semester: {semester_label} | Period: {period_label}"
    )
    excel_xml = _build_excel_xml(
        sheet_name="Subject Report",
        title="Per-Subject Evaluation Report",
        subtitle=subtitle,
        headers=["#", "Score", "Rating", "Sentiment", "Date", "Comment"],
        rows=export_rows,
    )

    response = HttpResponse(
        excel_xml,
        content_type="application/vnd.ms-excel; charset=utf-8",
    )
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('subject_report', period, 'xls')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_reports(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    q = (request.GET.get("q") or "").strip()
    course_filter = (request.GET.get("course") or "").strip()
    actor_college = _admin_actor_college(request.user)
    report_scope_label = (
        getattr(actor_college, "name", "") or "No college assigned"
    )
    course_options = list(
        AcademicCourse.objects.select_related("department", "department__college")
        .filter(department__college=actor_college)
        .order_by("name", "code")
    ) if actor_college else []
    course_options_by_id = {str(course.id): course for course in course_options}
    selected_course = course_options_by_id.get(course_filter) if course_filter else None
    if course_filter and selected_course is None:
        course_filter = ""
    rows = (
        _build_faculty_report_rows(
            period,
            faculty_query=q,
            actor_college=actor_college,
        )
        if actor_college
        else []
    )
    if selected_course:
        rows = [
            row
            for row in rows
            if getattr(getattr(row["teacher"], "userprofile", None), "course_id", None) == selected_course.id
        ]
    for row in rows:
        teacher = row["teacher"]
        first_name = (teacher.first_name or "").strip()
        last_name = (teacher.last_name or "").strip()
        username = (teacher.username or "").strip()
        if last_name and first_name:
            row["list_display_name"] = f"{last_name}, {first_name}"
        elif last_name:
            row["list_display_name"] = last_name
        elif first_name:
            row["list_display_name"] = first_name
        else:
            row["list_display_name"] = username
        profile = getattr(teacher, "userprofile", None)
        row["college_label"] = (
            getattr(getattr(profile, "college", None), "name", "") or "No college assigned"
        )
        row["department_label"] = (
            getattr(getattr(profile, "department", None), "name", "") or ""
        )
        row["course_label"] = (
            getattr(getattr(profile, "course", None), "name", "") or ""
        )

    rows = sorted(
        rows,
        key=lambda row: (
            (row["teacher"].last_name or "").strip().lower(),
            (row["teacher"].first_name or "").strip().lower(),
            (row["teacher"].username or "").strip().lower(),
        ),
    )
    teacher_lookup = {row["teacher"].id: row["teacher"] for row in rows}
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )

    selected_teacher = None
    teacher_id = (request.GET.get("teacher") or "").strip()
    if teacher_id.isdigit():
        selected_teacher = teacher_lookup.get(int(teacher_id))
    if not selected_teacher and rows:
        selected_teacher = rows[0]["teacher"]

    selected_teacher_release = None
    selected_teacher_releases = []
    selected_teacher_approval = None
    selected_teacher_requires_approval = False
    if selected_teacher:
        selected_teacher_releases = _released_reports_for_teacher(selected_teacher)
        selected_teacher_requires_approval = _teacher_requires_dean_approval(
            selected_teacher,
            period=period,
            teaching_user_ids=teaching_user_ids,
        )
        if period:
            for release in selected_teacher_releases:
                if release.period_id == period.id:
                    selected_teacher_release = release
                    break
            selected_teacher_approval = EvaluationReportApproval.objects.filter(
                teacher=selected_teacher,
                period=period,
            ).select_related("approved_by").first()

    if period and rows:
        row_teacher_ids = [row["teacher"].id for row in rows]
        released_teacher_ids = set(
            EvaluationReportRelease.objects.filter(
                period=period,
                teacher_id__in=row_teacher_ids,
            ).values_list("teacher_id", flat=True)
        )
        approved_teacher_ids = set(
            EvaluationReportApproval.objects.filter(
                period=period,
                teacher_id__in=row_teacher_ids,
                status="approved",
            ).values_list("teacher_id", flat=True)
        )
        sentiment_stats_by_teacher = {
            row["teacher_id"]: row
            for row in (
                _sentiment_feedback_qs(period=period, actor_college=actor_college)
                .filter(teacher_id__in=row_teacher_ids)
                .values("teacher_id")
                .annotate(
                    total=Count("id"),
                    pending=Count("id", filter=_pending_sentiment_filter()),
                )
            )
        }
        for row in rows:
            sentiment_stats = sentiment_stats_by_teacher.get(row["teacher"].id, {})
            feedback_total = int(sentiment_stats.get("total") or 0)
            pending_sentiment = int(sentiment_stats.get("pending") or 0)
            row["approval_scope_label"] = _teacher_home_college_label(row["teacher"])
            row["is_report_released"] = row["teacher"].id in released_teacher_ids
            row["requires_approval"] = _teacher_requires_dean_approval(
                row["teacher"],
                period=period,
                teaching_user_ids=teaching_user_ids,
            )
            row["is_report_approved"] = row["teacher"].id in approved_teacher_ids
            row["is_sentiment_analyzed"] = bool(feedback_total and pending_sentiment == 0)
            row["has_supervisor_evaluation"] = _teacher_has_supervisor_evaluation(row["teacher"], period)
            row["has_development_plan"] = _teacher_has_submitted_development_plan(row["teacher"], period)
            row["pending_sentiment"] = pending_sentiment
            row["can_download_report"] = bool(
                row["is_sentiment_analyzed"]
                and row["has_supervisor_evaluation"]
                and row["has_development_plan"]
                and (not row["requires_approval"] or row["is_report_approved"])
            )
    else:
        for row in rows:
            row["approval_scope_label"] = _teacher_home_college_label(row["teacher"])
            row["is_report_released"] = False
            row["requires_approval"] = _teacher_requires_dean_approval(
                row["teacher"],
                period=period,
                teaching_user_ids=teaching_user_ids,
            )
            row["is_report_approved"] = False
            row["is_sentiment_analyzed"] = False
            row["has_supervisor_evaluation"] = False
            row["has_development_plan"] = False
            row["pending_sentiment"] = 0
            row["can_download_report"] = False

    selected_teacher_can_download_report = False
    if selected_teacher:
        selected_teacher_can_download_report = any(
            row["teacher"].id == selected_teacher.id and row.get("can_download_report")
            for row in rows
        )

    total_faculty_count = len(rows)
    print_ready_count = sum(1 for row in rows if row.get("can_download_report"))
    sent_count = sum(1 for row in rows if row.get("is_report_released"))
    pending_print_count = max(total_faculty_count - print_ready_count, 0)

    pagination = _paginate(request, rows)
    rows = pagination["rows"]

    subject_rows = (
        _build_teacher_subject_rows(selected_teacher, period, actor_college=actor_college)
        if selected_teacher
        else []
    )
    period_query_items = []
    if period:
        period_query_items.append(("period", str(period.id)))
    if selected_year:
        period_query_items.append(("academic_year", selected_year))
    if selected_semester:
        period_query_items.append(("semester", selected_semester))
    clear_query = urlencode(period_query_items)
    if course_filter:
        period_query_items.append(("course", course_filter))
    period_query = urlencode(period_query_items)

    return render(request, _admin_template_for_request(request, "faculty_reports.html"),
        {
            "active": "reports",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "period_query": period_query,
            "clear_query": clear_query,
            "report_scope_label": report_scope_label,
            "course_options": course_options,
            "course_filter": course_filter,
            "selected_course": selected_course,
            "total_faculty_count": total_faculty_count,
            "print_ready_count": print_ready_count,
            "sent_count": sent_count,
            "pending_print_count": pending_print_count,
            "rows": rows,
            **pagination,
            "pagination_label": "faculty",
            "pagination_aria_label": "Faculty report pagination",
            "q": q,
            "selected_teacher": selected_teacher,
            "subject_rows": subject_rows,
            "selected_teacher_release": selected_teacher_release,
            "selected_teacher_releases": selected_teacher_releases,
            "selected_teacher_approval": selected_teacher_approval,
            "selected_teacher_requires_approval": selected_teacher_requires_approval,
            "selected_teacher_can_download_report": selected_teacher_can_download_report,
        },
    )


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_report_detail(request, teacher_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before opening faculty reports.")
        return redirect("admin_faculty_reports")
    q = (request.GET.get("q") or "").strip()
    course_filter = (request.GET.get("course") or "").strip()

    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    teacher = _faculty_report_teachers_qs(period=period, actor_college=actor_college).filter(id=teacher_id).first()
    if not teacher:
        messages.error(request, "This faculty member is not available for the selected period.")
        return redirect("admin_faculty_reports")

    releases = _released_reports_for_teacher(teacher)
    selected_release = None
    if period:
        selected_release = next((release for release in releases if release.period_id == period.id), None)

    requires_approval = _teacher_requires_dean_approval(
        teacher,
        period=period,
        teaching_user_ids=teaching_user_ids,
    )
    approval = None
    if period:
        approval = (
            EvaluationReportApproval.objects.filter(teacher=teacher, period=period)
            .select_related("approved_by")
            .first()
        )
    is_report_approved = bool(approval and approval.status == "approved")
    is_sentiment_analyzed = bool(period and _teacher_sentiment_analysis_complete(
        teacher,
        period,
        actor_college=actor_college,
    ))
    can_download_report = bool(
        is_sentiment_analyzed
        and _teacher_has_supervisor_evaluation(teacher, period)
        and _teacher_has_submitted_development_plan(teacher, period)
        and (not requires_approval or is_report_approved)
    )
    subject_rows = _build_teacher_subject_rows(teacher, period, actor_college=actor_college) if period else []

    period_query_items = []
    if period:
        period_query_items.append(("period", str(period.id)))
    if selected_year:
        period_query_items.append(("academic_year", selected_year))
    if selected_semester:
        period_query_items.append(("semester", selected_semester))
    period_query = urlencode(period_query_items)
    back_query_items = list(period_query_items)
    if q:
        back_query_items.append(("q", q))
    if course_filter:
        back_query_items.append(("course", course_filter))
    back_query = urlencode(back_query_items)

    return render(
        request,
        _admin_template_for_request(request, "faculty_report_detail.html"),
        {
            "active": "reports",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "period_query": period_query,
            "back_query": back_query,
            "teacher": teacher,
            "teacher_name": _person_display_name(teacher),
            "subject_rows": subject_rows,
            "release": selected_release,
            "approval": approval,
            "requires_approval": requires_approval,
            "is_report_approved": is_report_approved,
            "is_sentiment_analyzed": is_sentiment_analyzed,
            "can_download_report": can_download_report,
            "approval_scope_label": _teacher_home_college_label(teacher),
        },
    )


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_send_evaluation_report(request, teacher_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    if request.method != "POST":
        return redirect("admin_faculty_reports")

    period_id = (request.POST.get("period_id") or "").strip()
    if not period_id.isdigit():
        messages.error(request, "Please select a valid evaluation period before sending the report.")
        return redirect("admin_faculty_reports")

    period = EvaluationPeriod.objects.filter(id=int(period_id)).first()
    if not period:
        messages.error(request, "Selected evaluation period was not found.")
        return redirect("admin_faculty_reports")

    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before sending faculty reports.")
        return redirect("admin_faculty_reports")
    teacher_qs = _faculty_report_teachers_qs(period=period, actor_college=actor_college)
    teacher = get_object_or_404(teacher_qs, id=teacher_id)
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )

    query_items = []
    q = (request.POST.get("q") or "").strip()
    if q:
        query_items.append(("q", q))
    course_filter = (request.POST.get("course") or "").strip()
    if course_filter:
        query_items.append(("course", course_filter))
    query_items.append(("teacher", str(teacher.id)))
    query_items.append(("period", str(period.id)))
    query = urlencode(query_items)

    if not _teacher_sentiment_analysis_complete(teacher, period, actor_college=actor_college):
        messages.error(
            request,
            "Cannot send report yet. Run sentiment analysis for this period first.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?{query}")

    supervisor_evaluation_status = _teacher_supervisor_evaluation_status(teacher, period)
    if not supervisor_evaluation_status["is_complete"]:
        missing_course_names = _course_names_by_id(supervisor_evaluation_status["missing_course_ids"])
        missing_label = ", ".join(
            missing_course_names[course_id]
            for course_id in sorted(missing_course_names)
        )
        message = (
            f"Cannot send report yet. Chairperson SEF evaluations are still missing from: {missing_label}."
            if missing_label
            else "Cannot send report yet. Required chairperson SEF evaluations are not complete."
        )
        messages.error(request, message)
        return redirect(f"{reverse('admin_faculty_reports')}?{query}")

    if not _teacher_has_submitted_development_plan(teacher, period):
        messages.error(
            request,
            "Cannot send report yet. The faculty evaluation and development plan has not been submitted by the chairperson.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?{query}")

    if _teacher_requires_dean_approval(teacher, period=period, teaching_user_ids=teaching_user_ids):
        approval = EvaluationReportApproval.objects.filter(
            teacher=teacher,
            period=period,
            status="approved",
        ).first()
        if not approval:
            messages.error(
                request,
                f"Cannot send report yet. Approval is required from {_teacher_home_college_label(teacher)}.",
            )
            return redirect(f"{reverse('admin_faculty_reports')}?{query}")

    _release_evaluation_report(teacher, period, request.user)

    teacher_name = teacher.get_full_name() or teacher.username
    messages.success(
        request,
        f"Evaluation report sent to {teacher_name} for {period.display_label}.",
    )
    return redirect(f"{reverse('admin_faculty_reports')}?{query}")


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_reports_export_pdf(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting faculty reports.")
        return redirect("admin_faculty_reports")
    rows = _build_faculty_report_rows(period, actor_college=actor_college)
    rows, export_error = _filter_faculty_report_rows_for_export(request, rows)
    if export_error:
        messages.error(request, export_error)
        return redirect("admin_faculty_reports")
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    if any(
        not _secretary_can_access_report_output(row["teacher"], period, teaching_user_ids, actor_college=actor_college)
        for row in rows
    ):
        messages.error(
            request,
            "Report export is available only after sentiment analysis and required dean approvals are complete.",
        )
        return redirect("admin_faculty_reports")
    if (request.GET.get("teacher") or "").strip() and len(rows) == 1:
        teacher = rows[0]["teacher"]
        ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else {}
        try:
            pdf_content = _build_individual_faculty_report_styled_pdf(teacher, period, ifer)
        except Exception:
            lines = _build_individual_faculty_report_pdf_lines(teacher, period, ifer)
            pdf_content = _build_pdf_from_lines(lines)
        response = HttpResponse(pdf_content, content_type="application/pdf")
        response["Content-Disposition"] = (
            f"attachment; filename=\"{_report_filename('evaluation_report', period, 'pdf')}\""
        )
        return response

    subtitle = f"Period: {_period_label(period)}" if period else "Period: N/A"

    export_rows = []
    for row in rows:
        teacher_name = row["teacher"].get_full_name() or row["teacher"].username
        export_rows.append(
            [
                teacher_name,
                f"{row['overall_set_rating']:.2f}",
                f"{row['sef_rating']:.2f}",
                str(row["total_students"]),
            ]
        )

    lines = _build_pdf_table_lines(
        title="Faculty Evaluation Report (FER)",
        subtitle=subtitle,
        headers=["Faculty", "SET Rating", "SEF Rating", "SET Respondents"],
        rows=export_rows,
        column_widths=[32, 12, 12, 16],
    )
    pdf_content = _build_pdf_from_lines(lines)

    response = HttpResponse(pdf_content, content_type="application/pdf")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('faculty_report', period, 'pdf')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_reports_export_docx(request, annex):
    if not _is_secretary_role(request.user):
        return redirect("home")

    annex = (annex or "").strip().lower()
    if annex not in {"c", "d"}:
        return HttpResponse("Unknown annex export.", status=404)

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting faculty reports.")
        return redirect("admin_faculty_reports")
    rows = _build_faculty_report_rows(period, actor_college=actor_college)
    rows, export_error = _filter_faculty_report_rows_for_export(request, rows)
    if export_error:
        messages.error(request, export_error)
        return redirect("admin_faculty_reports")
    if not (request.GET.get("teacher") or "").strip() or len(rows) != 1:
        messages.error(request, "Please select one faculty member before exporting an Annex DOCX file.")
        return redirect("admin_faculty_reports")

    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    teacher = rows[0]["teacher"]
    if not _secretary_can_access_report_output(teacher, period, teaching_user_ids, actor_college=actor_college):
        messages.error(
            request,
            "Report export is available only after sentiment analysis and required dean approvals are complete.",
        )
        return redirect("admin_faculty_reports")

    ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else {}
    development_plan = _development_plan_for_teacher(teacher, period)
    approval = EvaluationReportApproval.objects.filter(
        teacher=teacher,
        period=period,
        status="approved",
    ).select_related("approved_by").first()
    context = build_annex_docx_context(
        teacher,
        period,
        ifer,
        development_plan=development_plan,
        approval=approval,
    )
    content = render_annex_docx(annex, context)
    response = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('annex_' + annex, period, 'docx')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_reports_export_excel(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting faculty reports.")
        return redirect("admin_faculty_reports")
    rows = _build_faculty_report_rows(period, actor_college=actor_college)
    rows, export_error = _filter_faculty_report_rows_for_export(request, rows)
    if export_error:
        messages.error(request, export_error)
        return redirect("admin_faculty_reports")
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    if any(
        not _secretary_can_access_report_output(row["teacher"], period, teaching_user_ids, actor_college=actor_college)
        for row in rows
    ):
        messages.error(
            request,
            "Report export is available only after sentiment analysis and required dean approvals are complete.",
        )
        return redirect("admin_faculty_reports")
    if (request.GET.get("teacher") or "").strip() and len(rows) == 1:
        teacher = rows[0]["teacher"]
        ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else None
        subtitle = f"Semester/Term: {_period_label(period)}"
        export_rows = []
        if ifer:
            for row in ifer["rows"]:
                offering = row["offering"]
                year_level = (getattr(offering, "year_level", "") or "").strip()
                section = (getattr(offering, "section", "") or "").strip()
                class_section = f"{year_level}{section}" if (year_level or section) else "-"
                export_rows.append(
                    [
                        row["seq"],
                        offering.course_code,
                        class_section,
                        row["num_students"],
                        round(row["avg_set_rating"], 2),
                        round(row["weighted_set_score"], 2),
                    ]
                )
            export_rows.append(
                [
                    "TOTAL",
                    "",
                    "",
                    ifer["total_students"],
                    "",
                    round(ifer["total_weighted_set_score"], 2),
                ]
            )
            export_rows.append([])
            export_rows.append(["Overall SET Rating", round(ifer["overall_set_rating"], 2)])
            export_rows.append(["SEF Rating", round(ifer["sef_rating"], 2)])
            _append_excel_sentiment_summary(export_rows, ifer.get("sentiment_summary"), title="Sentiment Summary")
            _append_excel_comments(export_rows, ifer.get("anonymous_comments"), title="Comments and Suggestions")

        excel_xml = _build_excel_xml(
            sheet_name="Evaluation Report",
            title="Annex C - Individual Faculty Evaluation Report",
            subtitle=subtitle,
            headers=[
                "Seq",
                "Course Code",
                "Class Section",
                "Students",
                "Avg SET",
                "Weighted SET",
            ],
            rows=export_rows,
        )
        response = HttpResponse(excel_xml, content_type="application/vnd.ms-excel; charset=utf-8")
        response["Content-Disposition"] = (
            f"attachment; filename=\"{_report_filename('evaluation_report', period, 'xls')}\""
        )
        return response

    subtitle = f"Period: {_period_label(period)}" if period else "Period: N/A"

    export_rows = []
    for row in rows:
        teacher_name = row["teacher"].get_full_name() or row["teacher"].username
        export_rows.append(
            [
                teacher_name,
                round(row["overall_set_rating"], 2),
                round(row["sef_rating"], 2),
                row["total_students"],
            ]
        )

    excel_xml = _build_excel_xml(
        sheet_name="FER Report",
        title="Faculty Evaluation Report (FER)",
        subtitle=subtitle,
        headers=["Faculty", "SET Rating", "SEF Rating", "SET Respondents"],
        rows=export_rows,
    )

    response = HttpResponse(excel_xml, content_type="application/vnd.ms-excel; charset=utf-8")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('faculty_report', period, 'xls')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_teacher_subject_report_export_pdf(request, teacher_id, offering_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting subject reports.")
        return redirect("admin_faculty_reports")
    faculty_qs = _faculty_report_teachers_qs(period=period, actor_college=actor_college)
    teacher = get_object_or_404(faculty_qs, id=teacher_id)
    offering_qs = _faculty_report_offerings_qs(period=period, actor_college=actor_college)
    offering = get_object_or_404(offering_qs, id=offering_id, teacher=teacher)
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    if not _secretary_can_access_report_output(teacher, period, teaching_user_ids, actor_college=actor_college):
        messages.error(
            request,
            "Subject report export is available only after sentiment analysis and required dean approval.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?period={period.id if period else ''}&teacher={teacher.id}")

    feedbacks = Feedback.objects.filter(
        teacher=teacher,
        evaluator_role="student",
        offering=offering,
    ).order_by("-created_at")
    if period:
        feedbacks = feedbacks.filter(period=period)

    total_responses = feedbacks.count()
    avg_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
    avg_score = feedbacks.aggregate(avg=Avg("total_questionnaire_score"))["avg"] or 0.0
    positive_count = feedbacks.filter(predicted_label__iexact="positive").count()
    negative_count = feedbacks.filter(predicted_label__iexact="negative").count()

    teacher_name = teacher.get_full_name() or teacher.username
    subject_name = f"{offering.course_code} - {offering.course_name}"
    semester_label = offering.get_semester_display()
    period_label = _period_label(period)

    lines = [
        "Per-Subject Evaluation Report",
        f"Faculty: {teacher_name}",
        f"Subject: {subject_name}",
        f"Semester: {semester_label}",
        f"Period: {period_label}",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "Summary",
        f"Total student responses: {total_responses}",
        f"Average SET rating: {avg_rating:.2f}",
        f"Average questionnaire score: {avg_score:.2f}",
        (
            "Sentiment counts: "
            f"Positive={positive_count}, Negative={negative_count}"
        ),
        "",
    ]

    submission_rows = []
    for idx, fb in enumerate(feedbacks, start=1):
        sentiment = (fb.predicted_label or "-").title()
        submission_rows.append(
            [
                str(idx),
                str(fb.total_questionnaire_score or 0),
                f"{fb.computed_rating:.2f}",
                sentiment,
                fb.created_at.strftime("%Y-%m-%d"),
            ]
        )

    lines.extend(
        _build_pdf_table_lines(
            title="Per-Submission Results",
            subtitle="",
            headers=["#", "Score", "Rating", "Sentiment", "Date"],
            rows=submission_rows,
            column_widths=[4, 10, 10, 14, 14],
        )
    )

    comment_rows = [
        fb.text.strip()
        for fb in feedbacks
        if fb.text and fb.text.strip() and fb.text.strip().lower() != "no additional comments."
    ][:8]
    if comment_rows:
        lines.append("")
        lines.append("Sample Comments")
        for idx, text in enumerate(comment_rows, start=1):
            flattened = " ".join(text.split())
            lines.append(f"{idx}. {flattened[:160]}")

    pdf_content = _build_pdf_from_lines(lines)
    response = HttpResponse(pdf_content, content_type="application/pdf")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('subject_report', period, 'pdf')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_teacher_subject_report_export_excel(request, teacher_id, offering_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting subject reports.")
        return redirect("admin_faculty_reports")
    faculty_qs = _faculty_report_teachers_qs(period=period, actor_college=actor_college)
    teacher = get_object_or_404(faculty_qs, id=teacher_id)
    offering_qs = _faculty_report_offerings_qs(period=period, actor_college=actor_college)
    offering = get_object_or_404(offering_qs, id=offering_id, teacher=teacher)
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    if not _secretary_can_access_report_output(teacher, period, teaching_user_ids, actor_college=actor_college):
        messages.error(
            request,
            "Subject report export is available only after sentiment analysis and required dean approval.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?period={period.id if period else ''}&teacher={teacher.id}")

    feedbacks = Feedback.objects.filter(
        teacher=teacher,
        evaluator_role="student",
        offering=offering,
    ).order_by("-created_at")
    if period:
        feedbacks = feedbacks.filter(period=period)

    total_responses = feedbacks.count()
    avg_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
    avg_score = feedbacks.aggregate(avg=Avg("total_questionnaire_score"))["avg"] or 0.0
    positive_count = feedbacks.filter(predicted_label__iexact="positive").count()
    negative_count = feedbacks.filter(predicted_label__iexact="negative").count()
    other_count = max(total_responses - positive_count - negative_count, 0)

    teacher_name = teacher.get_full_name() or teacher.username
    subject_name = f"{offering.course_code} - {offering.course_name}"
    semester_label = offering.get_semester_display()
    period_label = _period_label(period)

    export_rows = []
    for idx, fb in enumerate(feedbacks, start=1):
        sentiment = (fb.predicted_label or "-").title()
        comment = " ".join((fb.text or "").split())
        export_rows.append(
            [
                idx,
                fb.total_questionnaire_score or 0,
                round(fb.computed_rating or 0, 2),
                sentiment,
                fb.created_at.strftime("%Y-%m-%d"),
                comment[:220],
            ]
        )

    export_rows.extend(
        [
            [],
            ["Summary"],
            ["Total student responses", total_responses],
            ["Average SET rating", round(avg_rating, 2)],
            ["Average questionnaire score", round(avg_score, 2)],
            ["Positive sentiment", positive_count],
            ["Negative sentiment", negative_count],
        ]
    )

    subtitle = (
        f"{teacher_name} | {subject_name} | Semester: {semester_label} | Period: {period_label}"
    )
    excel_xml = _build_excel_xml(
        sheet_name="Subject Report",
        title="Per-Subject Evaluation Report",
        subtitle=subtitle,
        headers=["#", "Score", "Rating", "Sentiment", "Date", "Comment"],
        rows=export_rows,
    )

    response = HttpResponse(
        excel_xml,
        content_type="application/vnd.ms-excel; charset=utf-8",
    )
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('subject_report', period, 'xls')}\""
    )
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_codes(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    available_periods = _teacher_available_periods(request.user)
    selected_period, selected_year, selected_semester = _select_period_from_list(available_periods, request)
    year_options, semester_options = _period_filter_options(available_periods)

    filter_offerings_qs = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=request.user),
        selected_period,
    )
    filter_course_ids = list(
        filter_offerings_qs.exclude(course__isnull=True)
        .values_list("course_id", flat=True)
        .distinct()
    )
    course_filter_options = AcademicCourse.objects.filter(id__in=filter_course_ids).order_by("name", "code")
    assigned_year_levels = list(
        filter_offerings_qs.exclude(year_level="")
        .order_by("year_level")
        .values_list("year_level", flat=True)
        .distinct()
    )
    year_level_filter_options = ["1", "2", "3", "4"]
    for year_level in assigned_year_levels:
        if year_level not in year_level_filter_options:
            year_level_filter_options.append(year_level)
    selected_course_id = (request.GET.get("course") or "").strip()
    selected_year_level = (request.GET.get("year_level") or "").strip()
    if selected_course_id and selected_course_id not in {str(course.id) for course in course_filter_options}:
        selected_course_id = ""
    if selected_year_level and selected_year_level not in year_level_filter_options:
        selected_year_level = ""

    context = _teacher_code_overview(
        request.user,
        period=selected_period,
        course_id=selected_course_id,
        year_level=selected_year_level,
    )
    context["selected_academic_year"] = selected_year
    context["selected_semester"] = selected_semester
    context["period_year_options"] = year_options
    context["period_semester_options"] = semester_options
    context["period_options"] = available_periods
    context["selected_period_id"] = str(selected_period.id) if selected_period else ""
    context["course_filter_options"] = course_filter_options
    context["year_level_filter_options"] = year_level_filter_options
    context["selected_course_id"] = selected_course_id
    context["selected_year_level"] = selected_year_level
    context["active"] = "codes"
    return render(request, "teacher/teacher_codes.html", context)


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_import_students(request, offering_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    offering = get_object_or_404(
        CourseOffering.objects.select_related(
            "teacher",
            "course",
            "course__department",
            "course__department__college",
            "subject",
            "academic_year_ref",
            "semester_ref",
        ),
        id=offering_id,
        teacher=request.user,
    )
    period = _student_import_period_for_request(request, request.user)
    form = StudentEnrollmentUploadForm(request.POST or None, request.FILES or None)
    redirect_url = (
        f"{reverse('teacher_codes')}?{urlencode({'period': period.id})}"
        if period
        else reverse("teacher_codes")
    )

    if request.method != "POST":
        return redirect(redirect_url)

    if not period:
        messages.error(request, "Please select an evaluation period before importing students.")
        return redirect("teacher_codes")

    if not form.is_valid():
        messages.error(request, "Please upload a valid CSV file.")
        return redirect(redirect_url)

    upload = form.cleaned_data["file"]
    data = upload.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(data))

    created_enrollments = 0
    skipped = 0
    errors = []

    with transaction.atomic():
        fieldnames = {
            (str(fieldname).strip().lower() if fieldname is not None else "")
            for fieldname in (reader.fieldnames or [])
        }
        accepted_student_id_columns = {"student_id", "student no", "student_no", "student_number"}
        if not fieldnames.intersection(accepted_student_id_columns):
            messages.error(request, "CSV must include a student_id column.")
            return redirect(redirect_url)

        for row_index, raw_row in enumerate(reader, start=2):
            row = {
                (str(key).strip().lower() if key is not None else ""): (
                    str(value).strip() if value is not None else ""
                )
                for key, value in raw_row.items()
            }
            student_id = _csv_row_value(row, "student_id", "student no", "student_no", "student_number")

            if not student_id:
                skipped += 1
                errors.append(f"Line {row_index}: missing student_id.")
                continue

            profile = (
                UserProfile.objects.filter(student_id__iexact=student_id)
                .select_related("user")
                .first()
            )
            if not profile:
                skipped += 1
                errors.append(f"Line {row_index}: student_id '{student_id}' was not found.")
                continue

            student = profile.user
            if not user_has_role(student, "student") and primary_role_for_user(student) != "student":
                skipped += 1
                errors.append(f"Line {row_index}: student_id '{student_id}' is not a student account.")
                continue

            _enrollment, enrollment_created = StudentEnrollment.objects.get_or_create(
                student=student,
                offering=offering,
                period=period,
            )
            if enrollment_created:
                created_enrollments += 1

    if errors:
        messages.warning(
            request,
            "Some rows were skipped: "
            + " | ".join(errors[:3])
            + (" ..." if len(errors) > 3 else ""),
        )
    if created_enrollments:
        messages.success(request, f"Successfully added {created_enrollments} student(s).")
    elif not errors:
        messages.info(request, "No new students were added.")
    return redirect(redirect_url)


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_generate_code(request, offering_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    messages.error(request, "Only admin/secretary can generate class codes.")
    return _redirect_to_next_or_default(request, "teacher_codes")


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_disable_code(request, code_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    messages.error(request, "Only admin/secretary can manage class codes.")
    return _redirect_to_next_or_default(request, "teacher_codes")


@login_required
@role_required("supervisor")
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
    questions = QuestionnaireQuestion.objects.filter(
        evaluator_type="supervisor",
        is_active=True,
    ).order_by("order", "id")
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
    if already and request.method == "GET":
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


@login_required
@role_required("supervisor")
def supervisor_development_plan_list(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "chairperson":
        messages.error(request, "Only chairpersons can access faculty evaluation and development plans.")
        return redirect("supervisor_dashboard")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    rows = [
        row
        for row in _development_plan_rows_for_chairperson(request.user, period)
        if not row["is_submitted"]
    ]
    pagination = _paginate(request, rows, page_param="plan_page")

    return render(
        request,
        "supervisor/development_plan_list.html",
        {
            "active": "annex_d",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "development_plan_rows": pagination["rows"],
            **_prefixed_pagination_context(pagination, "plan"),
        },
    )


@login_required
@role_required("supervisor")
def supervisor_development_plan(request, teacher_id):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "chairperson":
        messages.error(request, "Only chairpersons can create faculty evaluation and development plans.")
        return redirect("supervisor_dashboard")

    period_id = ((request.POST.get("period_id") or "").strip() or (request.GET.get("period") or "").strip())
    period = EvaluationPeriod.objects.filter(id=int(period_id)).first() if period_id.isdigit() else None
    if not period:
        period_options = _sort_periods(EvaluationPeriod.objects.all())
        period, _, _ = _select_period_from_list(period_options, request)
    if not period:
        messages.error(request, "Please select an evaluation period before creating a development plan.")
        return redirect("supervisor_dashboard")

    teacher = _chairperson_development_plan_teachers(request.user, period).filter(id=teacher_id).first()
    if not teacher:
        messages.error(request, "This faculty member is outside your development plan scope.")
        return redirect("supervisor_dashboard")

    if not _teacher_set_ready_for_report(teacher, period):
        messages.error(request, "The development plan can be created after the secretary runs sentiment analysis.")
        return redirect(f"{reverse('supervisor_dashboard')}?period={period.id}")

    if not _teacher_has_supervisor_evaluation(teacher, period):
        messages.error(request, "The development plan can be created after all required chairperson SEF evaluations are submitted.")
        return redirect(f"{reverse('supervisor_dashboard')}?period={period.id}")

    if not _teacher_sentiment_analysis_complete(teacher, period):
        messages.error(request, "The development plan can be created after the secretary runs sentiment analysis.")
        return redirect(f"{reverse('supervisor_dashboard')}?period={period.id}")

    plan, _created = FacultyDevelopmentPlan.objects.get_or_create(
        teacher=teacher,
        period=period,
        defaults={
            "chairperson": request.user,
        },
    )
    if plan.chairperson_id is None:
        plan.chairperson = request.user
        plan.save(update_fields=["chairperson", "updated_at"])

    default_back_url = f"{reverse('supervisor_development_plan_list')}?period={period.id}"
    requested_next = (request.GET.get("next") or request.POST.get("next") or "").strip()
    back_url = default_back_url
    if requested_next and url_has_allowed_host_and_scheme(
        requested_next,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        back_url = requested_next

    ifer = _build_ifer_data(teacher, period)
    form = FacultyDevelopmentPlanForm(request.POST or None, instance=plan)
    is_plan_submitted = plan.status == "submitted"
    if is_plan_submitted:
        for field in form.fields.values():
            field.disabled = True

    if request.method == "POST" and is_plan_submitted:
        messages.info(request, "Submitted development plans are locked and can no longer be edited.")
        return redirect(back_url)

    if request.method == "POST" and form.is_valid():
        plan = form.save(commit=False)
        plan.teacher = teacher
        plan.period = period
        plan.chairperson = request.user
        plan.status = "submitted"
        plan.submitted_at = timezone.now()
        plan.save()
        messages.success(request, "Faculty evaluation and development plan submitted successfully.")
        return redirect(f"{reverse('supervisor_development_plan_list')}?period={period.id}")

    return render(
        request,
        "supervisor/development_plan_form.html",
        {
            "active": "annex_d",
            "teacher": teacher,
            "period": period,
            "ifer": ifer,
            "plan": plan,
            "form": form,
            "back_url": back_url,
            "is_plan_submitted": is_plan_submitted,
        },
    )


@login_required
@role_required("supervisor")
def supervisor_development_plan_download(request, teacher_id):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "chairperson":
        messages.error(request, "Only chairpersons can download faculty development plans.")
        return redirect("supervisor_dashboard")

    period_id = (request.GET.get("period") or "").strip()
    annex = (request.GET.get("annex") or "c").strip().lower()
    if annex not in {"c", "d"}:
        messages.error(request, "Please choose Annex C or Annex D to download.")
        return redirect(f"{reverse('supervisor_dashboard')}?view=history")

    plan = get_object_or_404(
        FacultyDevelopmentPlan.objects.select_related("teacher", "period", "chairperson"),
        teacher_id=teacher_id,
        chairperson=request.user,
        period_id=period_id if period_id.isdigit() else None,
        status="submitted",
    )
    ifer = _build_ifer_data(plan.teacher, plan.period)
    context = build_annex_docx_context(
        plan.teacher,
        plan.period,
        ifer,
        development_plan=plan,
    )
    content = render_annex_docx(annex, context)
    response = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="{_report_filename("annex_" + annex, plan.period, "docx")}"'
    )
    return response


def _chairperson_curriculum_scope(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "chairperson":
        return None
    return profile.course


def _chairperson_curriculum_redirect_url(curriculum_id=None):
    url = reverse("supervisor_curriculum")
    if curriculum_id:
        return f"{url}?curriculum={curriculum_id}"
    return url


def _chairperson_curriculum_assignment_redirect_url(request_data=None):
    request_data = request_data or {}
    query_items = []
    for key in ("period", "year_level", "q"):
        value = (request_data.get(key) or "").strip()
        if value:
            query_items.append((key, value))
    url = reverse("supervisor_curriculum_assignment")
    if query_items:
        return f"{url}?{urlencode(query_items)}"
    return url


@login_required
@role_required("supervisor")
def supervisor_curriculum(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")

    q = (request.GET.get("q") or "").strip()
    curricula_qs = (
        AcademicCurriculum.objects.filter(course=course_scope)
        .select_related("course", "course__department", "course__department__college")
        .annotate(
            subjects_count=Count("subjects", distinct=True),
            offerings_count=Count("subjects__offerings", distinct=True),
        )
    )
    if q:
        curricula_qs = curricula_qs.filter(
            Q(curriculum_name__icontains=q)
            | Q(subjects__subject_code__icontains=q)
            | Q(subjects__subject_title__icontains=q)
            | Q(subjects__year_level__icontains=q)
            | Q(subjects__semester__icontains=q)
        )
    curricula = list(curricula_qs.order_by("curriculum_name").distinct())
    selected_curriculum_id = (request.GET.get("curriculum") or "").strip()
    selected_curriculum = None
    if selected_curriculum_id.isdigit():
        selected_curriculum = next(
            (curriculum for curriculum in curricula if curriculum.id == int(selected_curriculum_id)),
            None,
        )

    rows = []
    term_groups = []
    pagination = {}
    if selected_curriculum:
        subject_rows = list(
            AcademicSubject.objects.filter(curriculum=selected_curriculum)
            .select_related("curriculum", "course")
            .annotate(offerings_count=Count("offerings", distinct=True))
            .order_by("year_level", "semester", "subject_code", "subject_title")
        )
        rows = subject_rows
        grouped_rows = {}
        for row in rows:
            year_label = (row.year_level or "").strip() or "Unspecified Year"
            semester_label = (row.semester or "").strip() or "Unspecified Semester"
            key = (year_label, semester_label)
            group = grouped_rows.setdefault(
                key,
                {
                    "year_label": year_label,
                    "semester_label": semester_label,
                    "rows": [],
                },
            )
            group["rows"].append(row)
        term_groups = [
            grouped_rows[key]
            for key in sorted(
                grouped_rows.keys(),
                key=lambda item: (_year_level_sort_value(item[0]), _semester_sort_value(item[1])),
            )
        ]
    else:
        pagination = _paginate(request, curricula)
        curricula = pagination["rows"]

    back_to_list_url = reverse("supervisor_curriculum")
    if q:
        back_to_list_url = f"{back_to_list_url}?{urlencode({'q': q})}"

    all_curricula = (
        AcademicCurriculum.objects.filter(course=course_scope)
        .select_related("course")
        .annotate(subjects_count=Count("subjects", distinct=True))
        .order_by("curriculum_name")
    )

    return render(
        request,
        "supervisor/curriculum.html",
        {
            "active": "curriculum",
            "course_scope": course_scope,
            "curricula": curricula,
            "selected_curriculum": selected_curriculum,
            "rows": rows,
            "term_groups": term_groups,
            "q": q,
            "curriculum_form": AcademicCurriculumForm(course_scope=course_scope),
            "subject_form": SubjectCatalogForm(
                course_scope=course_scope,
                initial={"curriculum": selected_curriculum} if selected_curriculum else None,
            ),
            "all_curricula": all_curricula,
            "back_to_list_url": back_to_list_url,
            **pagination,
            "pagination_label": "subject" if selected_curriculum else "curriculum",
            "pagination_aria_label": "Chairperson curriculum subject pagination"
            if selected_curriculum
            else "Chairperson curriculum pagination",
        },
    )


@login_required
@role_required("supervisor")
def supervisor_curriculum_add(request):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    if request.method != "POST":
        return redirect("supervisor_curriculum")

    form = AcademicCurriculumForm(request.POST, course_scope=course_scope)
    if form.is_valid():
        curriculum = form.save(commit=False)
        curriculum.course = course_scope
        curriculum.save()
        messages.success(request, "Curriculum added.")
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))

    messages.error(request, "Unable to add curriculum: " + _form_error_summary(form))
    return redirect("supervisor_curriculum")


@login_required
@role_required("supervisor")
def supervisor_curriculum_edit(request, pk):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    curriculum = get_object_or_404(AcademicCurriculum, pk=pk, course=course_scope)
    if request.method != "POST":
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))

    form = AcademicCurriculumForm(request.POST, instance=curriculum, course_scope=course_scope)
    if form.is_valid():
        curriculum = form.save(commit=False)
        curriculum.course = course_scope
        curriculum.save()
        messages.success(request, "Curriculum updated.")
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))

    messages.error(request, "Unable to update curriculum: " + _form_error_summary(form))
    return redirect(_chairperson_curriculum_redirect_url(curriculum.id))


@login_required
@role_required("supervisor")
def supervisor_curriculum_delete(request, pk):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    curriculum = get_object_or_404(AcademicCurriculum, pk=pk, course=course_scope)
    if request.method != "POST":
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))

    if curriculum.subjects.exists():
        messages.error(request, "Cannot delete this curriculum because it still has subjects.")
        return redirect(_chairperson_curriculum_redirect_url(curriculum.id))
    curriculum.delete()
    messages.success(request, "Curriculum deleted.")
    return redirect("supervisor_curriculum")


@login_required
@role_required("supervisor")
def supervisor_curriculum_subject_add(request):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    if request.method != "POST":
        return redirect("supervisor_curriculum")

    form = SubjectCatalogForm(request.POST, course_scope=course_scope)
    if form.is_valid():
        subject = form.save(commit=False)
        subject.course = subject.curriculum.course
        subject.save()
        messages.success(request, "Curriculum subject added.")
        return redirect(_chairperson_curriculum_redirect_url(subject.curriculum_id))

    curriculum_id = (request.POST.get("curriculum") or "").strip()
    messages.error(request, "Unable to add subject: " + _form_error_summary(form))
    return redirect(_chairperson_curriculum_redirect_url(curriculum_id if curriculum_id.isdigit() else None))


@login_required
@role_required("supervisor")
def supervisor_curriculum_subject_edit(request, pk):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    subject = get_object_or_404(AcademicSubject.objects.select_related("curriculum"), pk=pk, curriculum__course=course_scope)
    if request.method != "POST":
        return redirect(_chairperson_curriculum_redirect_url(subject.curriculum_id))

    form = SubjectCatalogForm(request.POST, instance=subject, course_scope=course_scope)
    if form.is_valid():
        subject = form.save(commit=False)
        subject.course = subject.curriculum.course
        subject.save()
        messages.success(request, "Curriculum subject updated.")
        return redirect(_chairperson_curriculum_redirect_url(subject.curriculum_id))

    messages.error(request, "Unable to update subject: " + _form_error_summary(form))
    return redirect(_chairperson_curriculum_redirect_url(subject.curriculum_id))


@login_required
@role_required("supervisor")
def supervisor_curriculum_subject_delete(request, pk):
    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum.")
        return redirect("supervisor_dashboard")
    subject = get_object_or_404(AcademicSubject.objects.select_related("curriculum"), pk=pk, curriculum__course=course_scope)
    curriculum_id = subject.curriculum_id
    if request.method != "POST":
        return redirect(_chairperson_curriculum_redirect_url(curriculum_id))

    if CourseOffering.objects.filter(subject=subject).exists():
        messages.error(request, "Cannot delete this subject because it is already used in course offerings.")
        return redirect(_chairperson_curriculum_redirect_url(curriculum_id))
    subject.delete()
    messages.success(request, "Curriculum subject deleted.")
    return redirect(_chairperson_curriculum_redirect_url(curriculum_id))


@login_required
@role_required("supervisor")
def supervisor_curriculum_assignment(request):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    course_scope = _chairperson_curriculum_scope(request)
    if course_scope is None:
        messages.error(request, "Only chairpersons with an assigned course can manage curriculum assignment.")
        return redirect("supervisor_dashboard")

    period_options = _sort_periods(
        EvaluationPeriod.objects.select_related("academic_year_ref", "semester_ref").all()
    )
    request_data = request.POST if request.method == "POST" else request.GET
    selected_period_id = (request_data.get("period") or "").strip()
    if not selected_period_id.isdigit():
        selected_period_id = ""
    year_level_filter = (request_data.get("year_level") or "").strip()
    q = (request_data.get("q") or "").strip()

    selected_period = None
    if selected_period_id:
        selected_period = next(
            (period for period in period_options if period.id == int(selected_period_id)),
            None,
        )
    if not selected_period and period_options:
        selected_period = next((period for period in period_options if period.is_open), None) or period_options[0]
        selected_period_id = str(selected_period.id)

    course = (
        AcademicCourse.objects.select_related("department", "department__college")
        .filter(id=course_scope.id)
        .first()
    )
    curricula = list(AcademicCurriculum.objects.filter(course=course).order_by("curriculum_name"))
    valid_curricula = {str(curriculum.id): curriculum for curriculum in curricula}

    if request.method == "POST":
        if not selected_period:
            messages.error(request, "Select an evaluation period before saving curriculum assignments.")
            return redirect("supervisor_curriculum_assignment")

        year_choices_to_save = [
            (year_level, label)
            for year_level, label in EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES
            if not year_level_filter or year_level == year_level_filter
        ]
        saved_count = 0
        removed_count = 0
        with transaction.atomic():
            for year_level, _label in year_choices_to_save:
                field_name = f"curriculum_{course.id}_{year_level}"
                curriculum_id = (request.POST.get(field_name) or "").strip()
                existing_qs = EvaluationPeriodCurriculum.objects.filter(
                    period=selected_period,
                    course=course,
                    year_level=year_level,
                )

                if not curriculum_id:
                    removed_count += existing_qs.count()
                    existing_qs.delete()
                    continue

                curriculum = valid_curricula.get(curriculum_id)
                if not curriculum:
                    messages.error(
                        request,
                        f"Select a valid curriculum for {course.name} Year {year_level}, or leave it blank.",
                    )
                    return redirect(_chairperson_curriculum_assignment_redirect_url(request_data))

                EvaluationPeriodCurriculum.objects.update_or_create(
                    period=selected_period,
                    course=course,
                    year_level=year_level,
                    defaults={
                        "curriculum": curriculum,
                        "is_active": True,
                    },
                )
                saved_count += 1

        if saved_count or removed_count:
            messages.success(
                request,
                f"Curriculum assignments updated for {selected_period.display_label}. Saved: {saved_count}, removed: {removed_count}.",
            )
        else:
            messages.info(request, "No curriculum assignment changes were made.")
        return redirect(_chairperson_curriculum_assignment_redirect_url(request_data))

    mappings = list(
        EvaluationPeriodCurriculum.objects.select_related("curriculum").filter(
            period=selected_period,
            course=course,
        )
        if selected_period
        else []
    )
    mappings_by_year = {}
    for mapping in mappings:
        mappings_by_year.setdefault(mapping.year_level, []).append(mapping)

    assignment_rows = []
    if curricula:
        for year_level, year_label in EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES:
            if year_level_filter and year_level != year_level_filter:
                continue
            if q and q.lower() not in f"{course.code or ''} {course.name} {year_label}".lower():
                continue
            row_mappings = mappings_by_year.get(year_level, [])
            curriculum_ids = {mapping.curriculum_id for mapping in row_mappings if mapping.is_active}
            selected_curriculum_id = str(next(iter(curriculum_ids))) if len(curriculum_ids) == 1 else ""
            assignment_rows.append(
                {
                    "course": course,
                    "year_level": year_level,
                    "year_label": year_label,
                    "curricula": curricula,
                    "field_name": f"curriculum_{course.id}_{year_level}",
                    "selected_curriculum_id": selected_curriculum_id,
                }
            )

    return render(
        request,
        "supervisor/curriculum_assignment.html",
        {
            "active": "curriculum_assignment",
            "period_options": period_options,
            "selected_period": selected_period,
            "selected_period_id": selected_period_id,
            "course_scope": course,
            "year_level_options": EvaluationPeriodCurriculum.YEAR_LEVEL_CHOICES,
            "year_level_filter": year_level_filter,
            "q": q,
            "assignment_rows": assignment_rows,
        },
    )


@login_required
@role_required("supervisor")
def supervisor_view_evaluation_report(request, teacher_id):
    if role_of(request.user) != "supervisor":
        return redirect("home")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "dean":
        messages.error(request, "Only deans can access report approval preview.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    period_id = (request.GET.get("period") or "").strip()
    period = None
    if period_id.isdigit():
        period = EvaluationPeriod.objects.filter(id=int(period_id)).first()
    if not period:
        period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
    if not period:
        messages.error(request, "No evaluation period available for report preview.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    approvable_teacher = _dean_approvable_teachers(request.user, period).filter(id=teacher_id).first()
    if not approvable_teacher:
        messages.error(request, "This teacher is outside your approval scope.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    accept_header = (request.headers.get("accept") or "").lower()
    wants_json = is_ajax or "application/json" in accept_header

    if not _teacher_sentiment_analysis_complete(approvable_teacher, period):
        if wants_json:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "Report preview is available after the secretary runs sentiment analysis.",
                },
                status=409,
            )
        messages.error(request, "Report preview is available after the secretary runs sentiment analysis.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    _mark_dean_report_viewed(request, period.id, approvable_teacher.id)
    ifer = _build_ifer_data(approvable_teacher, period)
    supervisor_evaluation_status = _teacher_supervisor_evaluation_status(approvable_teacher, period)
    has_supervisor_evaluation = supervisor_evaluation_status["is_complete"]
    missing_course_names = _course_names_by_id(supervisor_evaluation_status["missing_course_ids"])
    missing_sef_courses = [missing_course_names[course_id] for course_id in sorted(missing_course_names)]
    is_collection_complete = _teacher_evaluation_collection_complete(approvable_teacher, period)
    is_set_ready = _teacher_set_ready_for_report(approvable_teacher, period)
    development_plan = _development_plan_for_teacher(approvable_teacher, period)
    has_development_plan = bool(development_plan and development_plan.status == "submitted")
    can_approve_report = is_set_ready and has_supervisor_evaluation and has_development_plan
    if not is_set_ready:
        approval_block_reason = "Waiting for the secretary to run sentiment analysis."
    elif not has_supervisor_evaluation:
        if missing_sef_courses:
            approval_block_reason = "Waiting for chairperson SEF evaluation from " + ", ".join(missing_sef_courses) + "."
        else:
            approval_block_reason = "Waiting for the chairperson to submit the SEF evaluation."
    elif not has_development_plan:
        approval_block_reason = "Waiting for the chairperson to submit the faculty evaluation and development plan."
    else:
        approval_block_reason = ""
    approval = (
        EvaluationReportApproval.objects.filter(teacher=approvable_teacher, period=period)
        .select_related("approved_by")
        .first()
    )

    next_url = (request.GET.get("next") or reverse("supervisor_dashboard")).strip()
    if not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse("supervisor_dashboard")

    approve_action_url = (
        f"{reverse('supervisor_approve_evaluation_report', args=[approvable_teacher.id])}"
        f"?{urlencode({'next': next_url})}"
    )

    def _class_section_label(offering):
        year_level = (getattr(offering, "year_level", "") or "").strip()
        section = (getattr(offering, "section", "") or "").strip()
        return f"{year_level}{section}" if (year_level or section) else "-"

    if wants_json:
        return JsonResponse(
            {
                "ok": True,
                "teacher_id": approvable_teacher.id,
                "teacher_name": approvable_teacher.get_full_name() or approvable_teacher.username,
                "period_id": period.id,
                "period_label": period.display_label,
                "overall_set_rating": round(ifer.get("overall_set_rating") or 0.0, 2),
                "sef_rating": round(ifer.get("sef_rating") or 0.0, 2),
                "total_students": int(ifer.get("total_students") or 0),
                "rows": [
                    {
                        "seq": row["seq"],
                        "course_code": row["offering"].course_code,
                        "course_name": row["offering"].course_name,
                        "class_section": _class_section_label(row["offering"]),
                        "semester": row["offering"].get_semester_display(),
                        "num_students": row["num_students"],
                        "avg_set_rating": round(row["avg_set_rating"] or 0.0, 2),
                        "weighted_set_score": round(row["weighted_set_score"] or 0.0, 2),
                    }
                    for row in ifer.get("rows", [])
                ],
                "sentiment_summary": ifer.get("sentiment_summary") or {},
                "aspect_summary": ifer.get("aspect_summary") or {},
                "anonymous_comments": ifer.get("anonymous_comments") or [],
                "anonymous_comments_with_sentiment": ifer.get("anonymous_comments_with_sentiment") or [],
                "comments_by_subject": ifer.get("comments_by_subject") or [],
                "is_approved": bool(approval and approval.status == "approved"),
                "is_collection_complete": is_collection_complete,
                "is_set_ready": is_set_ready,
                "has_supervisor_evaluation": has_supervisor_evaluation,
                "missing_sef_courses": missing_sef_courses,
                "has_development_plan": has_development_plan,
                "development_plan": {
                    "areas_for_improvement": development_plan.areas_for_improvement,
                    "development_activities": development_plan.development_activities,
                    "action_plan": development_plan.action_plan,
                    "chairperson": (
                        development_plan.chairperson.get_full_name()
                        or development_plan.chairperson.username
                        if development_plan.chairperson
                        else ""
                    ),
                    "submitted_at": development_plan.submitted_at.strftime("%b %d, %Y %I:%M %p")
                    if development_plan.submitted_at
                    else "",
                } if development_plan else None,
                "can_approve": can_approve_report,
                "approval_block_reason": approval_block_reason,
                "approve_action_url": approve_action_url,
            }
        )

    return render(
        request,
        "supervisor/supervisor_report_preview.html",
        {
            "active": "dashboard",
            "teacher": approvable_teacher,
            "period": period,
            "ifer": ifer,
            "approval": approval,
            "is_collection_complete": is_collection_complete,
            "is_set_ready": is_set_ready,
            "has_supervisor_evaluation": has_supervisor_evaluation,
            "missing_sef_courses": missing_sef_courses,
            "development_plan": development_plan,
            "has_development_plan": has_development_plan,
            "can_approve": can_approve_report,
            "approval_block_reason": approval_block_reason,
            "next_url": next_url,
            "approve_action_url": approve_action_url,
        },
    )


@login_required
@role_required("supervisor")
def supervisor_approve_evaluation_report(request, teacher_id):
    if role_of(request.user) != "supervisor":
        return redirect("home")
    if request.method != "POST":
        return redirect("supervisor_dashboard")

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if _supervisor_type(profile) != "dean":
        messages.error(request, "Only deans can approve evaluation reports.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    period_id = (request.POST.get("period_id") or "").strip()
    period = None
    if period_id.isdigit():
        period = EvaluationPeriod.objects.filter(id=int(period_id)).first()
    if not period:
        period = EvaluationPeriod.objects.filter(is_open=True).order_by("-id").first()
    if not period:
        messages.error(request, "No evaluation period available for approval.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    approvable_teacher = _dean_approvable_teachers(request.user, period).filter(id=teacher_id).first()
    if not approvable_teacher:
        messages.error(request, "This teacher is outside your approval scope.")
        return _redirect_to_next_or_default(request, "supervisor_dashboard")

    next_url = (request.GET.get("next") or reverse("supervisor_dashboard")).strip()
    if not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = reverse("supervisor_dashboard")

    if not _teacher_set_ready_for_report(approvable_teacher, period):
        messages.error(
            request,
            "Reports can only be approved after the secretary runs sentiment analysis.",
        )
        return redirect(next_url)

    if not _teacher_sentiment_analysis_complete(approvable_teacher, period):
        messages.error(
            request,
            "Reports can only be approved after the secretary runs sentiment analysis.",
        )
        return redirect(next_url)

    supervisor_evaluation_status = _teacher_supervisor_evaluation_status(approvable_teacher, period)
    if not supervisor_evaluation_status["is_complete"]:
        missing_course_names = _course_names_by_id(supervisor_evaluation_status["missing_course_ids"])
        missing_label = ", ".join(
            missing_course_names[course_id]
            for course_id in sorted(missing_course_names)
        )
        message = (
            f"Reports can only be approved after chairperson SEF evaluations are submitted by: {missing_label}."
            if missing_label
            else "Reports can only be approved after all required chairperson SEF evaluations are submitted."
        )
        messages.error(
            request,
            message,
        )
        return redirect(next_url)

    if not _teacher_has_submitted_development_plan(approvable_teacher, period):
        messages.error(
            request,
            "Reports can only be approved after the chairperson submits the faculty evaluation and development plan.",
        )
        return redirect(next_url)

    viewed_key = _dean_report_view_key(period.id, approvable_teacher.id)
    if viewed_key not in _dean_viewed_report_keys(request):
        messages.error(
            request,
            "Please review the evaluation report contents before approving.",
        )
        preview_query = urlencode(
            {
                "period": str(period.id),
                "next": next_url,
            }
        )
        return redirect(
            f"{reverse('supervisor_view_evaluation_report', args=[approvable_teacher.id])}?{preview_query}"
        )

    with transaction.atomic():
        approval, _created = EvaluationReportApproval.objects.get_or_create(
            teacher=approvable_teacher,
            period=period,
        )
        approval.status = "approved"
        approval.approved_by = request.user
        approval.approved_at = timezone.now()
        approval.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
        _release_evaluation_report(approvable_teacher, period, request.user)

    teacher_name = approvable_teacher.get_full_name() or approvable_teacher.username
    messages.success(
        request,
        f"Evaluation report approved and released to {teacher_name} ({period.display_label}).",
    )
    if next_url:
        return redirect(next_url)
    return _redirect_to_next_or_default(request, "supervisor_dashboard")


@login_required
@role_required("student")
def student_enter_code(request):
    if role_of(request.user) != "student":
        return redirect("home")
    return redirect("student_dashboard")


@login_required
@role_required("student")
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
    questions = QuestionnaireQuestion.objects.filter(
        evaluator_type="student",
        is_active=True,
    ).order_by("order", "id")
    max_score = questions.count() * 5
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

    already = Feedback.objects.filter(
        student=request.user,
        teacher=offering.teacher,
        evaluator_role="student",
        offering=offering,
        period=period,
    ).exists()
    if already and request.method == "GET":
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



