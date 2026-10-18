"""Reproduce questionnaire audit findings with mocks; never write to the database.

Run from the project directory: ../.venv/Scripts/python.exe docs/audits/questionnaire_audit_checks.py
These checks include strict assignment regressions and remaining historical audit findings.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "teacher_eval.settings")
import django

django.setup()
from django.test import RequestFactory
from core.view_helpers import questionnaires as helpers
from core import views_questionnaire as management
from core.exports import set_detailed_rating as export
from core.views import _compute_score


class CurrentBehaviorAudit(unittest.TestCase):
    def test_empty_assigned_version_blocks_instead_of_falling_back(self):
        with patch.object(helpers, "assigned_questionnaire_version", return_value=object()), patch.object(
            helpers, "questionnaire_version_errors", return_value=["No active questions"]
        ), patch.object(helpers, "latest_published_questionnaire_version") as fallback:
            with self.assertRaises(helpers.QuestionnaireConfigurationError):
                helpers.questionnaire_questions_for_period(object(), "student")
            fallback.assert_not_called()

    def test_missing_assignment_never_uses_all_active_questions(self):
        with patch.object(helpers, "assigned_questionnaire_version", return_value=None), patch.object(
            helpers.QuestionnaireQuestion.objects, "filter"
        ) as query:
            with self.assertRaises(helpers.QuestionnaireConfigurationError):
                helpers.questionnaire_questions_for_period(object(), "student")
            query.assert_not_called()

    def test_assigned_draft_is_rejected_by_resolver(self):
        draft = SimpleNamespace(status="draft", evaluator_type="student")
        with patch.object(helpers, "assigned_questionnaire_version", return_value=draft):
            with self.assertRaises(helpers.QuestionnaireConfigurationError):
                helpers.questionnaire_questions_for_period(object(), "student")

    def test_version_query_parameter_cannot_select_a_draft(self):
        draft = SimpleNamespace(status="draft")
        published = object()
        with patch.object(management.QuestionnaireVersion.objects, "filter") as query, patch.object(
            management, "latest_published_questionnaire_version", return_value=published
        ):
            query.return_value.order_by.return_value.filter.return_value.first.return_value = draft
            request = RequestFactory().get("/", {"version": "123"})
            self.assertIs(management._selected_questionnaire_version(request, "student"), published)

    def test_one_question_is_sufficient_to_publish(self):
        version = SimpleNamespace(status="draft", title="Audit fixture", save=Mock())
        request = RequestFactory().post("/")
        request.user = object()
        with patch.object(management, "_is_superadmin_role", return_value=True), patch.object(
            management, "get_object_or_404", return_value=version
        ), patch.object(management.QuestionnaireQuestion.objects, "filter") as query, patch.object(
            management, "_active_duplicate_orders", return_value=[]
        ), patch.object(management.messages, "success"), patch.object(
            management, "_version_redirect", return_value="/"
        ), patch.object(management, "redirect"):
            query.return_value.count.return_value = 1
            management.questionnaire_version_publish.__wrapped__(request, 123)
            self.assertEqual(version.status, "published")
            version.save.assert_called_once()

    def test_fourteen_questions_are_rejected_by_detailed_export(self):
        with patch.object(export, "questionnaire_questions_for_period") as query:
            query.return_value.values_list.return_value = [(i, i) for i in range(1, 15)]
            with self.assertRaises(export.SetDetailedRatingExportError):
                export._student_question_orders_for_period(object())

    def test_fifteen_noncontiguous_orders_rejected_before_activation(self):
        version = SimpleNamespace(status="published", evaluator_type="student", questions=Mock())
        version.questions.filter.return_value.values_list.return_value = [(i, "student") for i in range(2, 17)]
        errors = helpers.questionnaire_version_errors(version, "student")
        self.assertTrue(any("numbered 1 to 15" in error for error in errors))

    def test_empty_answers_compute_zero_without_error(self):
        self.assertEqual(_compute_score([]), (0, 0.0, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
