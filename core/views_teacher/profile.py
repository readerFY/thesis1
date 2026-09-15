from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect

from core.view_helpers.roles import access_required
from core.views import _can_access_teacher_panel, _render_user_profile


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_profile(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")
    return _render_user_profile(request, forced_role="teacher", redirect_name="teacher_profile")
