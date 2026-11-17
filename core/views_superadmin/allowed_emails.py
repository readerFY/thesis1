import csv
import io

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model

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
    user_has_role,
)
from ..student_accounts import (
    make_temporary_password,
    send_student_account_email,
    send_user_account_email,
)
from ..view_helpers.pagination import paginate as _paginate
from ..view_helpers.roles import is_superadmin_role as _is_superadmin_role, role_of


User = get_user_model()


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

    if actor_role == "admin":
        colleges = [actor_college] if actor_college else []
    else:
        colleges = list(AcademicCollege.objects.all().order_by("name"))
    colleges_by_id = {college.id: college for college in colleges}

    selected_filter_college = colleges_by_id.get(int(college_filter)) if college_filter else None
    selected_filter_department = None
    if department_filter:
        selected_filter_department = (
            AcademicDepartment.objects.select_related("college")
            .filter(id=int(department_filter))
            .first()
        )
    selected_filter_course = None
    if course_filter:
        selected_filter_course = (
            AcademicCourse.objects.select_related("department", "department__college")
            .filter(id=int(course_filter))
            .first()
        )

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

    profile_filters = Q()
    has_profile_filter = False
    if selected_filter_college:
        profile_filters &= Q(college_id=selected_filter_college.id)
        has_profile_filter = True
    if selected_filter_department:
        profile_filters &= Q(department_id=selected_filter_department.id)
        has_profile_filter = True
    if selected_filter_course:
        profile_filters &= Q(course_id=selected_filter_course.id)
        has_profile_filter = True

    if actor_role == "admin":
        if actor_college:
            actor_profile_emails = list(
                UserProfile.objects.filter(college_id=actor_college.id).values_list(
                    "user__email",
                    flat=True,
                )
            )
        else:
            actor_profile_emails = []
        registered_emails = list(User.objects.values_list("email", flat=True))
        imported_unregistered_ids = list(
            AllowedEmail.objects.filter(imported_by_id=request.user.id)
            .exclude(email__in=registered_emails)
            .values_list("id", flat=True)
        )
        qs = qs.filter(Q(email__in=actor_profile_emails) | Q(id__in=imported_unregistered_ids))

    if has_profile_filter:
        filtered_profile_emails = list(
            UserProfile.objects.filter(profile_filters).values_list("user__email", flat=True)
        )
        qs = qs.filter(email__in=filtered_profile_emails)

    pagination = _paginate(request, qs)
    rows = pagination["rows"]

    email_keys = [(row.email or "").strip() for row in rows if (row.email or "").strip()]
    users = User.objects.filter(email__in=email_keys).select_related(
        "userprofile",
        "userprofile__college",
        "userprofile__department",
        "userprofile__course",
    ).order_by("date_joined")
    users_by_email = {(user.email or "").strip().lower(): user for user in users}

    for row in rows:
        matched_user = users_by_email.get((row.email or "").strip().lower())
        matched_profile = getattr(matched_user, "userprofile", None) if matched_user else None
        row.registered_user = matched_user
        row.is_registered_live = bool(matched_user)
        row.user_username = matched_user.username if matched_user else ""
        row.user_first_name = matched_user.first_name if matched_user else ""
        row.user_middle_name = matched_user.middle_name if matched_user and matched_user.middle_name else ""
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

    filter_departments = []
    if selected_filter_college:
        filter_departments = list(
            AcademicDepartment.objects.filter(college_id=selected_filter_college.id).order_by("name")
        )

    filter_courses = []
    if selected_filter_department:
        filter_courses = list(
            AcademicCourse.objects.filter(department_id=selected_filter_department.id).order_by("name")
        )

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
            try:
                send_user_account_email(
                    form.created_user,
                    form.created_temporary_password,
                    request=request,
                )
            except Exception:
                messages.warning(
                    request,
                    "The account was created, but its credentials could not be emailed. Check the email configuration, then use Resend Credentials.",
                )
            else:
                messages.success(
                    request,
                    f"Account created and login credentials sent to {form.created_user.email}.",
                )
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
def allowed_email_resend_account(request, pk):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    from ..views import _admin_actor_college

    if request.method != "POST":
        return redirect("allowed_email_list")

    obj = get_object_or_404(AllowedEmail, pk=pk)
    actor_role = role_of(request.user)
    actor_college = _admin_actor_college(request.user) if actor_role == "admin" else None
    user = User.objects.filter(email__iexact=(obj.email or "").strip()).select_related("userprofile").first()
    profile = getattr(user, "userprofile", None) if user else None

    provisionable_roles = {"student", "teacher", "admin", "supervisor", "superadmin"}
    if obj.allowed_type not in provisionable_roles or not user or not user_has_role(user, obj.allowed_type):
        messages.error(request, "Account details can only be resent for registered user accounts.")
        return redirect("allowed_email_list")

    if actor_role == "admin":
        actor_college_id = actor_college.id if actor_college else None
        if not actor_college_id or not profile or profile.college_id != actor_college_id:
            messages.error(request, "You can only resend account details for students from your own college.")
            return redirect("allowed_email_list")

    temporary_password = make_temporary_password()
    user.set_password(temporary_password)
    user.save(update_fields=["password"])

    try:
        if obj.allowed_type == "student":
            send_student_account_email(user, temporary_password, request=request)
        else:
            send_user_account_email(user, temporary_password, request=request)
    except Exception as exc:
        messages.error(request, f"Password was reset, but the email could not be sent: {exc}")
    else:
        messages.success(request, f"Account details resent to {user.email}.")
    return redirect("allowed_email_list")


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
        with transaction.atomic():
            # Serialize account deactivation decisions across active superadmins.
            active_superadmin_ids = list(
                User.objects.select_for_update()
                .filter(is_active=True)
                .filter(Q(is_superuser=True) | Q(role_assignments__role__role_name="superadmin"))
                .order_by("pk")
                .values_list("pk", flat=True)
                .distinct()
            )
            obj = get_object_or_404(AllowedEmail.objects.select_for_update(), pk=pk)
            matches = list(
                User.objects.select_for_update()
                .filter(email__iexact=(obj.email or "").strip())
                .order_by("pk")[:2]
            )
            if len(matches) > 1:
                messages.error(request, "Multiple accounts use this email. Resolve the duplicate before deactivating an account.")
                return redirect("allowed_email_list")
            matched_user = matches[0] if matches else None
            if matched_user:
                if matched_user.pk == request.user.pk:
                    messages.error(request, "You cannot deactivate your own account.")
                    return redirect("allowed_email_list")
                if matched_user.pk in active_superadmin_ids and len(active_superadmin_ids) <= 1:
                    messages.error(request, "The last active superadmin cannot be deactivated.")
                    return redirect("allowed_email_list")
                if matched_user.is_active:
                    matched_user.is_active = False
                    matched_user.save(update_fields=["is_active"])
                    messages.success(request, "Account deactivated. Its profile, evaluations, and reports have been preserved.")
                else:
                    messages.info(request, "This account is already deactivated.")
                # Keep the authorization linked to the existing account so that
                # deactivation cannot make its email available for registration.
                if not obj.is_registered:
                    obj.is_registered = True
                    obj.save(update_fields=["is_registered"])
            else:
                obj.delete()
                messages.success(request, "Unused authorized email removed successfully.")
        return redirect("allowed_email_list")

    return render(request, _admin_template_for_request(request, "allowed_email_delete.html"),
        {
            "active": "allowed",
            "object": obj,
            "registered_user": matched_user,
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
                "Uploaded with warnings: "
                + " | ".join(errors[:3])
                + (" ..." if len(errors) > 3 else ""),
            )
        messages.success(
            request,
            f"Upload done. Created: {created}, Updated: {updated}, Skipped: {skipped}",
        )
        return redirect("allowed_email_list")

    return render(request, _admin_template_for_request(request, "allowed_email_import.html"),
        {
            "active": "allowed",
            "form": form,
        },
    )
