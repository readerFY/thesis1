import csv
import io

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render

from ..forms import AllowedEmailAdminEditForm, AllowedEmailForm, AllowedEmailUploadForm
from ..models import (
    AcademicCollege,
    AcademicCourse,
    AcademicDepartment,
    AllowedEmail,
    UserProfile,
)
from ..view_helpers.pagination import paginate as _paginate
from ..view_helpers.roles import is_superadmin_role as _is_superadmin_role, role_of


@login_required
def allowed_email_list(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    from ..views import (
        _admin_actor_college,
        _admin_template_for_request,
        _allowed_email_role_choices_for_actor,
    )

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
        row.user_middle_name = matched_profile.middle_name if matched_profile and matched_profile.middle_name else ""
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

    from ..views import _admin_template_for_request, _allowed_email_role_choices_for_actor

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

    from ..views import (
        _admin_actor_college,
        _admin_template_for_request,
        _allowed_email_role_choices_for_actor,
        _allowed_email_role_values_for_actor,
    )

    obj = get_object_or_404(AllowedEmail, pk=pk)
    actor_role = role_of(request.user)
    actor_college = _admin_actor_college(request.user) if actor_role == "admin" else None
    allowed_role_values = _allowed_email_role_values_for_actor(request.user)
    if obj.allowed_type not in allowed_role_values:
        messages.error(request, "Only superadmin can manage secretary and superadmin accounts.")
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

    from ..views import _admin_actor_college, _admin_template_for_request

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

    from ..views import _admin_template_for_request, _allowed_email_role_values_for_actor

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
