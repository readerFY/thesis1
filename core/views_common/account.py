import csv

from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render

from core.forms import ProfilePhotoUpdateForm, SignUpForm, UserProfileUpdateForm
from core.models import AcademicCourse, AcademicDepartment, AllowedEmail, UserProfile
from core.view_helpers.roles import role_of


def _admin_actor_college(*args, **kwargs):
    from core.views import _admin_actor_college as helper

    return helper(*args, **kwargs)


def _base_template_for_role(*args, **kwargs):
    from core.views import _base_template_for_role as helper

    return helper(*args, **kwargs)


def _profile_role_display(*args, **kwargs):
    from core.views import _profile_role_display as helper

    return helper(*args, **kwargs)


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
    photo_post = request.POST if post_action == "update_profile_photo" else None
    photo_files = request.FILES if post_action == "update_profile_photo" else None
    password_post = request.POST if post_action == "change_password" else None

    form = UserProfileUpdateForm(
        profile_post,
        user=request.user,
        profile=profile,
        role_display=role_display,
    )
    photo_form = ProfilePhotoUpdateForm(photo_post, photo_files)
    password_form = PasswordChangeForm(request.user, password_post)

    if post_action == "update_profile" and form.is_valid():
        form.save()
        messages.success(request, "Profile updated successfully.")
        return redirect(redirect_name)

    if post_action == "update_profile_photo" and photo_form.is_valid():
        photo_form.save(profile)
        messages.success(request, "Profile photo updated successfully.")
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
            "photo_form": photo_form,
            "password_form": password_form,
            "show_password_modal": post_action == "change_password" and password_form.errors,
            "show_photo_modal": post_action == "update_profile_photo" and photo_form.errors,
            "base_template": _base_template_for_role(effective_role),
            "role_label": role_display,
            "profile_full_name": full_name,
            "profile_initials": initials,
            "profile_photo_url": profile.profile_photo.url if profile.profile_photo else "",
            "profile_college": profile.college.name if profile.college else "-",
            "profile_department": profile.department.name if profile.department else "-",
            "profile_course": profile.course.name if profile.course else "-",
            "profile_student_id": profile.student_id or "",
            "profile_date_joined": request.user.date_joined,
        },
    )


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
                ["student_id", "name"],
                ["2023-0001", "Kennedy, John"],
                ["2023-0002", "Doe, Ma. Jane"],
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
