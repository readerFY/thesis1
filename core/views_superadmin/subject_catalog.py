import csv
import io
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from ..forms import AcademicCurriculumForm, SubjectCatalogForm, SubjectCatalogUploadForm
from ..models import AcademicCollege, AcademicCourse, AcademicCurriculum, AcademicDepartment, AcademicSubject, CourseOffering
from ..view_helpers.pagination import paginate as _paginate
from ..view_helpers.periods import semester_sort_value as _semester_sort_value
from ..view_helpers.roles import is_superadmin_role as _is_superadmin_role


@login_required
def subject_catalog_list(request):
    from ..views import _admin_template_for_request, _year_level_sort_value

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
    from ..views import _admin_template_for_request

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
    from ..views import _admin_template_for_request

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
    from ..views import _admin_template_for_request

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
    from ..views import _admin_template_for_request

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
