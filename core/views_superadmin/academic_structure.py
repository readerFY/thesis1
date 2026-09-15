from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from ..forms import AcademicCollegeForm, AcademicCourseForm, AcademicDepartmentForm
from ..models import AcademicCollege, AcademicCourse, AcademicDepartment
from ..view_helpers.pagination import paginate as _paginate
from ..view_helpers.roles import is_superadmin_role as _is_superadmin_role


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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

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

    from ..views import _admin_template_for_request

    return render(request, _admin_template_for_request(request, "academic_item_delete.html"),
        {
            "active": "academic",
            "object_name": str(obj),
            "entity_label": "Course",
            "cancel_url": f"{reverse('academic_structure_list')}?type=course",
        },
    )
