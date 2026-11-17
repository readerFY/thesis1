from django.contrib.auth import get_user_model

from django.test import Client, TestCase
from django.urls import reverse

from core.models import (
    AcademicCollege, AcademicCourse, AcademicCurriculum, AcademicDepartment, AcademicSubject, CourseOffering,
    UserProfile, assign_user_role,
)


User = get_user_model()


class AcademicStructureTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = User.objects.create_user(username="structure-owner")
        assign_user_role(cls.actor, "superadmin")
        cls.college = AcademicCollege.objects.create(name="College of Sciences", code="COS")
        cls.other = AcademicCollege.objects.create(name="College of Fisheries", code="COF")
        cls.empty = AcademicCollege.objects.create(name="Empty College")
        cls.department = AcademicDepartment.objects.create(college=cls.college, name="Computing", code="DCS")
        cls.empty_department = AcademicDepartment.objects.create(college=cls.college, name="Empty Department")
        cls.other_department = AcademicDepartment.objects.create(college=cls.other, name="Marine Studies")
        cls.program = AcademicCourse.objects.create(department=cls.department, name="BS Computer Science", code="BSCS")
        cls.other_program = AcademicCourse.objects.create(department=cls.other_department, name="BS Fisheries")

    def setUp(self):
        self.client.force_login(self.actor)

    def test_hierarchy_counts_and_relationships(self):
        response = self.client.get(reverse("academic_structure_list"))
        self.assertContains(response, "Manage colleges, departments, and degree programs.")
        self.assertContains(response, "No departments yet.")
        self.assertContains(response, "No degree programs yet.")
        hierarchy = {college.pk: college for college in response.context["hierarchy"]}
        college = hierarchy[self.college.pk]
        self.assertEqual(college.departments_count, 2)
        self.assertEqual(college.courses_count, 1)
        self.assertEqual({department.pk for department in college.tree_departments}, {self.department.pk, self.empty_department.pk})
        department = next(department for department in college.tree_departments if department.pk == self.department.pk)
        self.assertEqual(department.tree_courses, [self.program])
        self.assertNotContains(response, 'type=course')

    def test_search_matches_all_levels_and_codes_with_correct_ancestors(self):
        for query in ("Sciences", "COS", "Computing", "DCS", "Computer Science", "BSCS"):
            with self.subTest(query=query):
                response = self.client.get(reverse("academic_structure_list"), {"q": query})
                self.assertEqual([college.pk for college in response.context["hierarchy"]], [self.college.pk])
                self.assertContains(response, self.program.name)
                self.assertNotContains(response, 'id="program-%s"' % self.other_program.pk)
                self.assertContains(response, 'id="college-%s" open' % self.college.pk)
        response = self.client.get(reverse("academic_structure_list"), {"q": "no-such-program"})
        self.assertContains(response, "No matching colleges, departments, or degree programs.")

    def test_college_filter_and_legacy_urls(self):
        response = self.client.get(reverse("academic_structure_list"), {"college": self.other.pk, "type": "course"})
        self.assertEqual([college.pk for college in response.context["hierarchy"]], [self.other.pk])
        self.assertContains(response, self.other_program.name)
        self.assertNotContains(response, 'id="program-%s"' % self.program.pk)

    def test_modal_parents_prefilled_and_form_fields_preserved(self):
        for route, parent, record in (("academic_department_add", "college", self.college), ("academic_course_add", "department", self.department)):
            with self.subTest(route=route):
                response = self.client.get(reverse(route), {"modal": "1", parent: record.pk})
                self.assertEqual(str(response.context["form"].initial[parent]), str(record.pk))
                self.assertContains(response, 'value="%s" selected' % record.pk)
                self.assertContains(response, 'name="csrfmiddlewaretoken"')
                self.assertContains(response, 'data-academic-form')
                self.assertNotContains(response, '<html')

    def test_add_college_department_and_program_through_existing_endpoints(self):
        response = self.client.post(reverse("academic_college_add") + "?modal=1", {"name": "New College", "code": "NEW"})
        self.assertEqual(response.json(), {"saved": True})
        college = AcademicCollege.objects.get(name="New College")
        response = self.client.post(reverse("academic_department_add") + "?modal=1", {"college": college.pk, "name": "New Department", "code": "ND"})
        self.assertEqual(response.json(), {"saved": True})
        department = AcademicDepartment.objects.get(name="New Department")
        self.assertEqual(department.college, college)
        response = self.client.post(reverse("academic_course_add") + "?modal=1", {"department": department.pk, "name": "New Program", "code": "NP"})
        self.assertEqual(response.json(), {"saved": True})
        self.assertEqual(AcademicCourse.objects.get(name="New Program").department, department)

    def test_edit_targets_and_hidden_codes_are_preserved(self):
        for route, record, parent in (
            ("academic_college_edit", self.college, {}),
            ("academic_department_edit", self.department, {"college": self.college.pk}),
            ("academic_course_edit", self.program, {"department": self.department.pk}),
        ):
            with self.subTest(route=route):
                url = reverse(route, args=[record.pk]) + "?modal=1"
                response = self.client.get(url)
                self.assertEqual(response.context["form"].instance.pk, record.pk)
                response = self.client.post(url, {"name": "Updated " + record.name, "code": record.code, **parent})
                self.assertEqual(response.json(), {"saved": True})
                record.refresh_from_db()
                self.assertTrue(record.name.startswith("Updated "))
        self.other_program.refresh_from_db()
        self.assertEqual(self.other_program.name, "BS Fisheries")

    def test_validation_rejects_missing_invalid_parents_and_duplicates(self):
        for route, payload in (
            ("academic_college_add", {"name": self.college.name}),
            ("academic_department_add", {"name": "Invalid", "college": "999999"}),
            ("academic_course_add", {"name": "Invalid", "department": "999999"}),
            ("academic_course_add", {"name": self.program.name, "department": self.department.pk}),
        ):
            with self.subTest(route=route, payload=payload):
                response = self.client.post(reverse(route) + "?modal=1", payload)
                self.assertTrue(response.context["form"].errors)
                self.assertContains(response, 'data-academic-form')
                self.assertContains(response, "Invalid" if payload["name"] == "Invalid" else payload["name"])
        self.assertFalse(AcademicCourse.objects.filter(name="Invalid").exists())

    def test_delete_requires_confirmation_post_and_preserves_current_cascade(self):
        college = AcademicCollege.objects.create(name="Disposable college")
        department = AcademicDepartment.objects.create(college=college, name="Disposable department")
        program = AcademicCourse.objects.create(department=department, name="Disposable program")
        url = reverse("academic_college_delete", args=[college.pk]) + "?modal=1"
        response = self.client.get(url)
        self.assertContains(response, "Are you sure")
        self.assertContains(response, "Yes, Delete")
        self.assertTrue(AcademicCollege.objects.filter(pk=college.pk).exists())
        response = self.client.post(url)
        self.assertEqual(response.json(), {"saved": True})
        self.assertFalse(AcademicDepartment.objects.filter(pk=department.pk).exists())
        self.assertFalse(AcademicCourse.objects.filter(pk=program.pk).exists())

    def test_existing_program_delete_guard_remains(self):
        subject = AcademicSubject.objects.create(course=self.program, subject_code="CS101", subject_title="Computing")
        CourseOffering.objects.create(course=self.program, subject=subject, teacher=self.actor)
        response = self.client.post(reverse("academic_course_delete", args=[self.program.pk]) + "?modal=1")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(AcademicCourse.objects.filter(pk=self.program.pk).exists())

    def test_department_and_unused_program_delete_keep_confirmation_flow(self):
        for route, record in (("academic_course_delete", self.other_program), ("academic_department_delete", self.empty_department)):
            with self.subTest(route=route):
                url = reverse(route, args=[record.pk]) + "?modal=1"
                self.assertContains(self.client.get(url), "Yes, Delete")
                self.assertTrue(type(record).objects.filter(pk=record.pk).exists())
                self.assertEqual(self.client.post(url).json(), {"saved": True})
                self.assertFalse(type(record).objects.filter(pk=record.pk).exists())

    def test_standalone_forms_keep_normal_redirect_and_program_label(self):
        self.assertContains(self.client.get(reverse("academic_course_add")), "Degree Program Name")
        response = self.client.post(reverse("academic_college_add"), {"name": "Standalone College"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("academic_structure_list") + "?type=college")

    def test_gets_leave_records_and_curriculum_profile_links_unchanged(self):
        curriculum = AcademicCurriculum.objects.create(course=self.program, curriculum_name="Linked curriculum")
        profile, _ = UserProfile.objects.get_or_create(user=self.actor)
        profile.college, profile.department, profile.course = self.college, self.department, self.program
        profile.save()
        models = (AcademicCollege, AcademicDepartment, AcademicCourse)
        before = [list(model.objects.order_by("pk").values()) for model in models]
        self.client.get(reverse("academic_structure_list"), {"q": "BSCS"})
        self.client.get(reverse("academic_course_edit", args=[self.program.pk]), {"modal": "1"})
        self.assertEqual(before, [list(model.objects.order_by("pk").values()) for model in models])
        profile.refresh_from_db()
        curriculum.refresh_from_db()
        self.assertEqual(profile.course_id, self.program.pk)
        self.assertEqual(curriculum.course_id, self.program.pk)

    def test_roles_and_csrf_still_enforced(self):
        outsider = User.objects.create_user(username="outsider")
        assign_user_role(outsider, "admin")
        self.client.force_login(outsider)
        for route, args in (("academic_structure_list", []), ("academic_college_add", []), ("academic_department_add", []), ("academic_course_add", []), ("academic_college_edit", [self.college.pk]), ("academic_department_edit", [self.department.pk]), ("academic_course_edit", [self.program.pk]), ("academic_college_delete", [self.college.pk]), ("academic_department_delete", [self.department.pk]), ("academic_course_delete", [self.program.pk])):
            for method in ("get", "post"):
                response = getattr(self.client, method)(reverse(route, args=args) + "?modal=1")
                self.assertEqual(response.status_code, 302)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.actor)
        response = client.post(reverse("academic_college_add") + "?modal=1", {"name": "Must not save"})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(AcademicCollege.objects.filter(name="Must not save").exists())
