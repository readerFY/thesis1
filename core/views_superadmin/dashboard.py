from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect

from ..view_helpers.roles import role_of, role_required
from ..views import admin_dashboard


@login_required
@role_required("superadmin")
def superadmin_dashboard(request):
    if role_of(request.user) != "superadmin":
        return redirect("home")
    return admin_dashboard(request)
