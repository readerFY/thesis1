from functools import wraps

from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.messages import get_messages
from django.shortcuts import redirect

from ..models import (
    normalize_role_name,
    primary_role_for_user,
    role_names_for_user,
    set_user_roles,
    user_has_role,
)


def role_of(user):
    if not getattr(user, "is_authenticated", False):
        return "student"

    existing_roles = role_names_for_user(user)
    if not existing_roles:
        default_role = "superadmin" if user.is_superuser else "admin" if user.is_staff else "student"
        set_user_roles(user, [default_role])
    return primary_role_for_user(user)


def logout_expired_session(request):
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
                return logout_expired_session(request)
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
                return logout_expired_session(request)
            return view_func(request, *args, **kwargs)

        return wrapped

    return decorator


def is_admin_role(user):
    return role_of(user) in {"admin", "superadmin"}


def is_superadmin_role(user):
    return role_of(user) == "superadmin"


def is_secretary_role(user):
    return role_of(user) == "admin"
