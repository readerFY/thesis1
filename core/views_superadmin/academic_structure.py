from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Prefetch
from django.http import JsonResponse
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from ..forms import AcademicCollegeForm, AcademicCourseForm, AcademicDepartmentForm
from ..models import AcademicCollege, AcademicCourse, AcademicDepartment
from ..view_helpers.roles import is_superadmin_role as _is_superadmin_role


@login_required
def academic_structure_list(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    q = (request.GET.get("q") or "").strip()
    college_filter = (request.GET.get("college") or "").strip()
    colleges = list(AcademicCollege.objects.prefetch_related(
        Prefetch("departments", queryset=AcademicDepartment.objects.order_by("name").prefetch_related(
            Prefetch("courses", queryset=AcademicCourse.objects.order_by("name")),
        )),
    ).order_by("name"))
    needle = q.casefold()
    def matches(record):
        return needle in record.name.casefold() or needle in record.code.casefold()

    hierarchy = []
    for college in colleges:
        departments = list(college.departments.all())
        college.departments_count = len(departments)
        college.courses_count = sum(len(department.courses.all()) for department in departments)
        if college_filter and str(college.pk) != college_filter:
            continue
        college_matches = not q or matches(college)
        college.tree_departments = []
        for department in departments:
            courses = list(department.courses.all())
            department.courses_count = len(courses)
            department_matches = college_matches or matches(department)
            department.tree_courses = courses if department_matches else [course for course in courses if matches(course)]
            if department_matches or department.tree_courses:
                college.tree_departments.append(department)
        if college_matches or college.tree_departments:
            hierarchy.append(college)
    return render(request, "superadmin/academic_structure_list.html", {
        "active": "academic", "q": q, "college_filter": college_filter,
        "colleges": colleges, "hierarchy": hierarchy,
    })


def _academic_redirect(request, url):
    if request.GET.get("modal") == "1":
        return JsonResponse({"saved": True})
    return redirect(url)


def _render_academic(request, template, context):
    if request.GET.get("modal") == "1":
        form = context.get("form")
        if form:
            form.fields["code"].widget = form.fields["code"].hidden_widget()
            form.fields["name"].label = {
                AcademicCollegeForm: "College Name", AcademicDepartmentForm: "Department Name",
                AcademicCourseForm: "Degree Program Name",
            }[type(form)]
            if request.method == "GET":
                for parent in ("college", "department"):
                    if parent in form.fields and request.GET.get(parent, "").isdigit():
                        form.initial[parent] = request.GET[parent]
        return render(request, "superadmin/includes/academic_structure_modal.html", context)
    return render(request, template, context)


@login_required
def academic_college_add(request):
    if not _is_superadmin_role(request.user):
        return redirect("home")

    form = AcademicCollegeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "College added successfully.")
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=college")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_college_form.html"),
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
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=college")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_college_form.html"),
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
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=college")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_item_delete.html"),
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
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=department")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_department_form.html"),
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
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=department")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_department_form.html"),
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
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=department")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_item_delete.html"),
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
        messages.success(request, "Degree program added successfully.")
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=course")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_course_form.html"),
        {
            "active": "academic",
            "form": form,
            "form_title": "Add Degree Program",
            "form_subtitle": "Assign degree program to a department.",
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
        messages.success(request, "Degree program updated successfully.")
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=course")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_course_form.html"),
        {
            "active": "academic",
            "form": form,
            "form_title": "Edit Degree Program",
            "form_subtitle": "Update degree program and linked department.",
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
            messages.success(request, "Degree program deleted successfully.")
        except ProtectedError:
            messages.error(
                request,
                "Cannot delete this degree program because it is already linked to curriculum or existing offerings.",
            )
        return _academic_redirect(request, f"{reverse('academic_structure_list')}?type=course")

    from ..views import _admin_template_for_request

    return _render_academic(request, _admin_template_for_request(request, "academic_item_delete.html"),
        {
            "active": "academic",
            "object_name": str(obj),
            "entity_label": "Degree Program",
            "cancel_url": f"{reverse('academic_structure_list')}?type=course",
        },
    )
