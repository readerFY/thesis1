from types import SimpleNamespace
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase
from django.urls import resolve, reverse

from core import views_questionnaire as views
from core.models import (
    EvaluationPeriodQuestionnaire,
    QuestionnaireQuestion,
    QuestionnaireResponse,
    QuestionnaireVersion,
)


class QuestionnaireAccessTests(SimpleTestCase):
    """Permission regression tests; never connect to or change the database."""

    endpoints = (
        ("questionnaire_list", {}),
        ("questionnaire_version_preview", {"pk": 1}),
        ("questionnaire_load_cmo_defaults", {}),
        ("questionnaire_add", {}),
        ("questionnaire_edit", {"pk": 1}),
        ("questionnaire_delete", {"pk": 1}),
        ("questionnaire_version_duplicate", {"pk": 1}),
        ("questionnaire_version_create", {}),
        ("questionnaire_version_cancel_draft", {"pk": 1}),
        ("questionnaire_version_delete", {"pk": 1}),
        ("questionnaire_version_publish", {"pk": 1}),
    )

    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(is_authenticated=True, has_perm=lambda *args: True,
                                    has_module_perms=lambda *args: True)

    def test_all_routes_deny_other_roles_before_reading_or_writing_data(self):
        for role in ("admin", "student", "teacher", "supervisor"):
            for name, kwargs in self.endpoints:
                for method in ("get", "post"):
                    with self.subTest(role=role, endpoint=name, method=method):
                        url = reverse(name, kwargs=kwargs)
                        request = getattr(self.factory, method)(url)
                        request.user = self.user
                        with patch("core.view_helpers.roles.role_of", return_value=role):
                            with self.assertRaises(PermissionDenied):
                                resolve(url).func(request, **kwargs)

    def test_anonymous_requests_require_login(self):
        for name, kwargs in self.endpoints:
            for method in ("get", "post"):
                with self.subTest(endpoint=name, method=method):
                    url = reverse(name, kwargs=kwargs)
                    request = getattr(self.factory, method)(url)
                    request.user = AnonymousUser()
                    response = resolve(url).func(request, **kwargs)
                    self.assertEqual(response.status_code, 302)
                    self.assertIn(reverse("login"), response.url)

    def test_superadmin_can_open_question_creation_in_superadmin_shell(self):
        request = self.factory.get(reverse("questionnaire_add"))
        request.user = self.user
        with patch("core.view_helpers.roles.role_of", return_value="superadmin"):
            response = views.questionnaire_add(request)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="superadminAppShell"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')

    def test_superadmin_can_create_a_draft_with_existing_workflow(self):
        request = self.factory.post(reverse("questionnaire_version_create"),
                                    {"type": "student", "title": "Revised SET"})
        request.user = self.user
        source = SimpleNamespace(title="SET v1")
        draft = SimpleNamespace(title="Revised SET", evaluator_type="student", questionnaire_version_id=42)
        with patch.object(views, "_unfinished_questionnaire_draft", return_value=None), patch("core.view_helpers.roles.role_of", return_value="superadmin"), patch.object(
            views, "latest_published_questionnaire_version", return_value=source
        ), patch.object(views, "duplicate_questionnaire_version", return_value=draft) as duplicate, patch.object(
            views.messages, "success"
        ):
            response = views.questionnaire_version_create(request)
        duplicate.assert_called_once_with(source, actor=self.user, title="Revised SET")
        self.assertEqual(response.status_code, 302)
        self.assertIn("draft=42&open_draft=1", response.url)

    def test_questionnaire_links_exist_only_in_superadmin_navigation(self):
        url = reverse("questionnaire_list")
        for template, expected in (("admin/base_admin.html", 0), ("superadmin/base_superadmin.html", 2)):
            with self.subTest(template=template):
                html = render_to_string(template, {"active": "questionnaire"})
                self.assertEqual(html.count(f'href="{url}"'), expected)

    def test_list_editor_renders_existing_draft_controls_in_superadmin_shell(self):
        version = SimpleNamespace(pk=1, title="SET v1", status="published",
                                  get_status_display=lambda: "Published")
        draft = SimpleNamespace(pk=42, title="Draft SET")
        question = SimpleNamespace(pk=101, order=1, evaluator_type="student", section="Section A",
                                   section_description="Description", text="Example question", verification_guide="")
        html = render_to_string("superadmin/questionnaire_list.html", {
            "active": "questionnaire", "questionnaire_version": version,
            "questionnaire_versions": [version], "published_template_versions": [version],
            "active_draft": draft, "draft_rows": [question], "rows": [], "current_type": "student",
        })
        self.assertIn('id="superadminAppShell"', html)
        self.assertIn('id="draft-editor-modal"', html)
        self.assertIn(reverse("questionnaire_edit", args=[101]), html)
        self.assertIn(reverse("questionnaire_version_publish", args=[42]), html)

    def test_django_admin_also_requires_superadmin_even_with_model_permissions(self):
        request = self.factory.get("/admin/")
        request.user = self.user
        for model in (QuestionnaireQuestion, QuestionnaireResponse, QuestionnaireVersion, EvaluationPeriodQuestionnaire):
            model_admin = admin.site._registry[model]
            for role in ("admin", "student", "teacher", "supervisor", "superadmin"):
                for method in ("has_module_permission", "has_view_permission", "has_add_permission",
                               "has_change_permission", "has_delete_permission"):
                    with self.subTest(model=model.__name__, role=role, method=method):
                        with patch("core.view_helpers.roles.role_of", return_value=role):
                            editable_assignment = model is EvaluationPeriodQuestionnaire and method in (
                                "has_add_permission", "has_change_permission", "has_delete_permission"
                            )
                            self.assertEqual(getattr(model_admin, method)(request), role == "superadmin" and not editable_assignment)
