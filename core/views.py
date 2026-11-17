import csv
import html
import io
import os
import textwrap
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlparse

import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.views import LoginView
from django.contrib.auth import get_user_model

from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Q
from django.db.models.deletion import ProtectedError
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone


User = get_user_model()

try:
    from PIL import Image
except Exception:  # pragma: no cover - export still has text-only fallback.
    Image = None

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
    SignUpForm,
    StudentEnrollmentUploadForm,
    SubjectCatalogForm,
    SubjectCatalogUploadForm,
    ProfilePhotoUpdateForm,
    UsernameOrEmailAuthenticationForm,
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
    CommentSummary,
    CourseOffering,
    EvaluationCode,
    EvaluationPeriod,
    EvaluationPeriodCurriculum,
    EvaluationReportApproval,
    EvaluationReportRelease,
    FacultyDevelopmentPlan,
    Feedback,
    QuestionnaireQuestion,
    QuestionnaireResponse,
    UserRole,
    StudentEnrollment,
    UserProfile,
    primary_role_for_user,
    role_label,
    role_names_for_user,
    user_has_role,
)
from .report_docx_exports import build_annex_docx_context, render_annex_docx
from .view_helpers.comments import (
    SENTIMENT_MIXED_CONFIDENCE_THRESHOLD,
    collect_all_anonymous_comments as _collect_all_anonymous_comments,
    collect_all_anonymous_comments_with_sentiment as _collect_all_anonymous_comments_with_sentiment,
    collect_anonymous_comments_by_sentiment as _collect_anonymous_comments_by_sentiment,
    collect_comments_by_subject as _collect_comments_by_subject,
    collect_random_anonymous_comments as _collect_random_anonymous_comments,
    collect_report_comments as _collect_report_comments,
    flatten_comment_groups as _flatten_comment_groups,
    is_placeholder_comment as _is_placeholder_comment,
)
from .view_helpers.pagination import (
    paginate as _paginate,
    prefixed_pagination_context as _prefixed_pagination_context,
)
from .view_helpers.periods import (
    academic_year_sort_value as _academic_year_sort_value,
    period_filter_options as _period_filter_options,
    period_label as _period_label,
    period_semester_rank as _period_semester_rank,
    period_sort_value as _period_sort_value,
    select_period_from_list as _select_period_from_list,
    selected_period_from_request as _selected_period_from_request,
    semester_filter_sort_value as _semester_filter_sort_value,
    semester_sort_value as _semester_sort_value,
    sort_periods as _sort_periods,
)
from .view_helpers.questionnaires import questionnaire_questions_for_period
from .view_helpers.reports import (
    append_excel_aspect_summary as _append_excel_aspect_summary,
    append_excel_sentiment_summary as _append_excel_sentiment_summary,
    append_pdf_aspect_summary as _append_pdf_aspect_summary,
    build_aspect_summary as _build_aspect_summary,
    build_label_value_pdf_line as _build_label_value_pdf_line,
    build_pdf_compact_table_lines as _build_pdf_compact_table_lines,
    build_pdf_table_lines as _build_pdf_table_lines,
    build_sentiment_summary as _build_sentiment_summary,
    build_set_computation_text as _build_set_computation_text,
    empty_aspect_summary as _empty_aspect_summary,
    format_report_numeric as _format_report_numeric,
    report_filename as _report_filename,
)
from .view_helpers.roles import (
    access_required,
    is_admin_role as _is_admin_role,
    is_secretary_role as _is_secretary_role,
    is_superadmin_role as _is_superadmin_role,
    role_of,
    role_required,
)
from .comment_summary import summarize_comments_locally


SENTIMENT_PENDING_LABEL = "pending"


def _pending_sentiment_filter():
    return Q(predicted_label__isnull=True) | Q(predicted_label__exact="") | Q(predicted_label__iexact=SENTIMENT_PENDING_LABEL)


def _analyzed_sentiment_filter():
    return Q(predicted_label__iexact="positive") | Q(predicted_label__iexact="negative")


class RoleAwareLoginView(LoginView):
    template_name = "registration/login.html"
    form_class = UsernameOrEmailAuthenticationForm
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
    offerings = _filter_offerings_to_period_curriculum(offerings, period)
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


def _dean_development_plan_teachers(dean_user, period):
    profile, _ = UserProfile.objects.get_or_create(user=dean_user)
    if _supervisor_type(profile) != "dean":
        return User.objects.none()

    teaching_user_ids = _teaching_user_ids_for_period(period)
    teachers = (
        User.objects.filter(
            Q(role_assignments__role__role_name="supervisor", role_assignments__supervisor_type="chairperson")
            | Q(userprofile__supervisor_type="chairperson"),
            id__in=teaching_user_ids,
        )
        .exclude(id=dean_user.id)
        .select_related("userprofile")
        .distinct()
    )
    teachers = _apply_user_scope(teachers, profile)
    return teachers.order_by("last_name", "first_name", "username")


def _development_plan_targets_for_supervisor(supervisor_user, period):
    profile, _ = UserProfile.objects.get_or_create(user=supervisor_user)
    supervisor_type = _supervisor_type(profile)
    if supervisor_type == "dean":
        return _dean_development_plan_teachers(supervisor_user, period), "chairperson", "chairpersons"
    if supervisor_type == "chairperson":
        return _chairperson_development_plan_teachers(supervisor_user, period), "faculty", "faculty"
    return User.objects.none(), "faculty", "faculty"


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
        scoped_offerings = _filter_offerings_to_period_curriculum(
            scoped_offerings,
            period,
        )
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


def _subject_semester_q(semester_label, field_prefix=""):
    normalized = (semester_label or "").strip().lower()
    semester_field = f"{field_prefix}semester"
    if normalized in {"1", "1st", "first", "first semester"}:
        return (
            Q(**{f"{semester_field}__iexact": "1"})
            | Q(**{f"{semester_field}__iexact": "1st"})
            | Q(**{f"{semester_field}__iexact": "first"})
            | Q(**{f"{semester_field}__iexact": "first semester"})
        )
    if normalized in {"2", "2nd", "second", "second semester"}:
        return (
            Q(**{f"{semester_field}__iexact": "2"})
            | Q(**{f"{semester_field}__iexact": "2nd"})
            | Q(**{f"{semester_field}__iexact": "second"})
            | Q(**{f"{semester_field}__iexact": "second semester"})
        )
    if normalized == "summer":
        return Q(**{f"{semester_field}__iexact": "summer"})
    return Q()


def _filter_offerings_to_actor_college(offerings_qs, actor_college):
    if actor_college is None:
        return offerings_qs
    return offerings_qs.filter(course__department__college=actor_college)


def _filter_offerings_to_period_curriculum(offerings_qs, period, actor_college=None):
    if not period:
        return offerings_qs

    mappings = EvaluationPeriodCurriculum.objects.filter(period=period, is_active=True)
    if actor_college is not None:
        mappings = mappings.filter(course__department__college=actor_college)
    mappings = mappings.filter(course_id__in=offerings_qs.values("course_id"))

    assignments = set(mappings.values_list("course_id", "curriculum_id", "year_level"))
    if not assignments:
        return offerings_qs.none()

    mapped_subjects = Q(pk__in=[])
    for course_id, curriculum_id, year_level in assignments:
        mapped_subjects |= Q(
            course_id=course_id,
            subject__curriculum_id=curriculum_id,
            subject__year_level=year_level,
        )

    offerings_qs = offerings_qs.filter(mapped_subjects)
    period_semester = (getattr(period, "semester", "") or "").strip()
    if period_semester:
        offerings_qs = offerings_qs.filter(
            _subject_semester_q(period_semester, field_prefix="subject__")
        )
    return offerings_qs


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


def _development_plan_rows_for_supervisor(supervisor_user, period):
    if not period:
        return []

    development_plan_teachers_qs, target_label, _target_plural = _development_plan_targets_for_supervisor(
        supervisor_user,
        period,
    )
    development_plan_teachers = list(development_plan_teachers_qs)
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
            status_note = (
                "Waiting for all required dean SEF evaluations."
                if target_label == "chairperson"
                else "Waiting for all required chairperson SEF evaluations."
            )
        elif is_submitted:
            status_note = f"The {target_label} evaluation and development plan has been submitted."
        else:
            status_note = f"Ready for {target_label} evaluation and development plan."
        rows.append(
            {
                "teacher": teacher,
                "target_label": target_label,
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


def _development_plan_rows_for_chairperson(chairperson_user, period):
    return _development_plan_rows_for_supervisor(chairperson_user, period)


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
    offerings_qs = _filter_offerings_to_period_curriculum(
        offerings_qs,
        period,
        actor_college=actor_college,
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

    status_priority = {
        "ready": 0,
        "ready_sef": 1,
        "collecting": 2,
        "waiting_sef": 3,
        "analyzed": 4,
        "waiting_plan": 5,
        "waiting_dean": 6,
        "ready_send": 7,
        "sent": 99,
    }

    return sorted(
        rows,
        key=lambda row: (
            status_priority.get(row["status"], 50),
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
    saved_comment_summary = CommentSummary.objects.filter(teacher=teacher, period=period).first()
    saved_summaries = (getattr(saved_comment_summary, "summaries", None) or {}) if saved_comment_summary else {}
    if isinstance(saved_summaries, dict):
        comment_summaries = list(saved_summaries.get("overall") or [])
        student_comment_summaries = list(saved_summaries.get("student") or [])
        supervisor_comment_summaries = list(saved_summaries.get("supervisor") or [])
    else:
        comment_summaries = list(saved_summaries or [])
        student_comment_summaries = []
        supervisor_comment_summaries = []
    if not comment_summaries:
        comment_summaries = summarize_comments_locally(anonymous_comments_with_sentiment)
    if not student_comment_summaries:
        student_comment_summaries = summarize_comments_locally(
            _collect_all_anonymous_comments_with_sentiment(student_feedback_qs)
        )
    if not supervisor_comment_summaries:
        supervisor_comment_summaries = summarize_comments_locally(
            _collect_all_anonymous_comments_with_sentiment(supervisor_feedback_qs)
        )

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
        "comment_summaries": comment_summaries,
        "student_comment_summaries": student_comment_summaries,
        "supervisor_comment_summaries": supervisor_comment_summaries,
        "student_comments": student_comments,
        "supervisor_comments": supervisor_comments,
        "anonymous_comment_groups": anonymous_comment_groups,
        "comments_by_subject": comments_by_subject,
    }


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
            "overall_unique_students": 0,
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
    overall_unique_students = enrollment_qs.values("student_id").distinct().count()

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
        "overall_unique_students": overall_unique_students,
        "overall_submitted": overall_submitted,
        "overall_pending": overall_pending,
        "overall_percentage": overall_percentage,
    }


def _build_faculty_report_rows(period, faculty_query="", actor_college=None):
    teachers = _faculty_report_teachers_qs(period=period, actor_college=actor_college).select_related(
        "userprofile",
        "userprofile__college",
        "userprofile__department",
        "userprofile__course",
    )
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

    teachers = list(teachers.order_by("last_name", "first_name", "username"))
    teacher_ids = [teacher.id for teacher in teachers]

    set_stats_by_teacher = {}
    sef_stats_by_teacher = {}
    if period and teacher_ids:
        student_feedback_qs = Feedback.objects.filter(
            period=period,
            teacher_id__in=teacher_ids,
            evaluator_role="student",
            computed_rating__gt=0,
        )
        if actor_college:
            student_feedback_qs = student_feedback_qs.filter(
                offering__course__department__college=actor_college,
            )
        set_stats_by_teacher = {
            row["teacher_id"]: row
            for row in student_feedback_qs.values("teacher_id").annotate(
                avg_set_rating=Avg("computed_rating"),
                total_students=Count("id"),
            )
        }
        sef_stats_by_teacher = {
            row["teacher_id"]: row
            for row in Feedback.objects.filter(
                period=period,
                teacher_id__in=teacher_ids,
                evaluator_role="supervisor",
                computed_rating__gt=0,
            )
            .values("teacher_id")
            .annotate(avg_sef_rating=Avg("computed_rating"))
        }

    rows = []
    for teacher in teachers:
        set_stats = set_stats_by_teacher.get(teacher.id, {})
        sef_stats = sef_stats_by_teacher.get(teacher.id, {})
        rows.append(
            {
                "teacher": teacher,
                "teacher_id": teacher.id,
                "overall_set_rating": set_stats.get("avg_set_rating") or 0.0,
                "sef_rating": sef_stats.get("avg_sef_rating") or 0.0,
                "total_students": int(set_stats.get("total_students") or 0),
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


def _sanitize_pdf_text(value):
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ")
    text = " ".join(text.split())
    text = text.encode("latin-1", "replace").decode("latin-1")
    text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return text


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

    comments = list(ifer.get("comment_summaries") or [])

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
    comments = list(ifer.get("comment_summaries") or [])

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


from .views_common.account import (
    _render_user_profile,
    csv_template_download,
    home,
    signup,
    signup_courses,
    signup_departments,
    signup_email_role,
    user_profile,
)


from .views_teacher.dashboard import teacher_dashboard


from .views_supervisor.dashboard import supervisor_dashboard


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

    dashboard_scope_label = "All colleges"
    if actor_role == "admin":
        if actor_college:
            dashboard_scope_label = actor_college.name
        else:
            dashboard_scope_label = "No college assigned"

    total_pending = AllowedEmail.objects.filter(is_registered=False).count()
    scoped_offerings = (
        _faculty_report_offerings_qs(
            period=completion_period,
            actor_college=actor_college,
        )
        if has_admin_college_scope
        else CourseOffering.objects.none()
    )
    if completion_period and has_admin_college_scope:
        scoped_offerings = _filter_offerings_to_period_curriculum(
            scoped_offerings,
            completion_period,
            actor_college=actor_college,
        )
        total_allowed = (
            scoped_offerings.exclude(teacher_id__isnull=True)
            .values("teacher_id")
            .distinct()
            .count()
        )
        total_registered = (
            StudentEnrollment.objects.filter(
                period=completion_period,
                offering_id__in=scoped_offerings.values("id"),
            )
            .values("student_id")
            .distinct()
            .count()
        )
    else:
        total_allowed = 0
        total_registered = 0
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
            "dashboard_student_count": total_registered,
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


from .views_superadmin.dashboard import superadmin_dashboard


from .views_superadmin.curriculum import curriculum_assignment_list


from .views_secretary.evaluation_monitoring import (
    admin_evaluation_progress,
    admin_run_sentiment_analysis,
)


from .views_student.evaluation import submit_feedback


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


from .views_superadmin.allowed_emails import (
    allowed_email_add,
    allowed_email_delete,
    allowed_email_edit,
    allowed_email_import,
    allowed_email_list,
    allowed_email_resend_account,
)


from .views_superadmin.subject_catalog import (
    curriculum_add,
    curriculum_delete,
    curriculum_edit,
    subject_catalog_add,
    subject_catalog_delete,
    subject_catalog_edit,
    subject_catalog_import,
    subject_catalog_list,
)


from .views_superadmin.academic_structure import (
    academic_college_add,
    academic_college_delete,
    academic_college_edit,
    academic_course_add,
    academic_course_delete,
    academic_course_edit,
    academic_department_add,
    academic_department_delete,
    academic_department_edit,
    academic_structure_list,
)


from .views_secretary.workload import (
    _admin_workload_rows_for_teacher,
    _admin_workload_teachers_qs,
    _import_faculty_workload_for_period,
    _normalize_workload_header,
    _parse_faculty_workload_csv,
    _resolve_workload_course,
    _resolve_workload_subject,
    _workload_cell,
    faculty_workload,
)


from .views_secretary.course_offerings import (
    _code_period_from_request,
    _ensure_period_code_for_offering,
    _offering_matches_period,
    course_offering_add,
    course_offering_delete,
    course_offering_edit,
    course_offering_generate_code,
    course_offering_list,
)


from .views_superadmin.evaluation_periods import (
    evaluation_period_add,
    evaluation_period_delete,
    evaluation_period_edit,
    evaluation_period_list,
    evaluation_period_toggle_open,
)


from .views_secretary.faculty_reports import (
    admin_faculty_report_detail,
    admin_faculty_reports,
    admin_send_evaluation_report,
)


from .views_secretary.faculty_report_exports import (
    admin_faculty_reports_export_docx,
    admin_faculty_reports_export_excel,
    admin_faculty_reports_export_pdf,
    admin_teacher_subject_report_export_excel,
    admin_teacher_subject_report_export_pdf,
)


from .views_teacher.codes import (
    teacher_codes,
    teacher_disable_code,
    teacher_generate_code,
    teacher_import_students,
)


from .views_supervisor.evaluation import supervisor_evaluate_teacher


from .views_supervisor.development_plan import (
    supervisor_development_plan,
    supervisor_development_plan_download,
    supervisor_development_plan_list,
)


from .views_supervisor.curriculum import (
    _chairperson_curriculum_assignment_redirect_url,
    _chairperson_curriculum_redirect_url,
    _chairperson_curriculum_scope,
    supervisor_curriculum,
    supervisor_curriculum_add,
    supervisor_curriculum_assignment,
    supervisor_curriculum_delete,
    supervisor_curriculum_edit,
    supervisor_curriculum_subject_add,
    supervisor_curriculum_subject_delete,
    supervisor_curriculum_subject_edit,
)


from .views_supervisor.reports import (
    supervisor_approve_evaluation_report,
    supervisor_view_evaluation_report,
)


from .views_student.evaluation import student_evaluate_offering



