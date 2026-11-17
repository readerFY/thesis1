from django.contrib.auth import get_user_model

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from core.forms import EvaluationPeriodForm
from core.models import (
    EvaluationPeriod, EvaluationPeriodQuestionnaire, Feedback,
    QuestionnaireQuestion, QuestionnaireVersion, assign_user_role,
)
from core.view_helpers.questionnaires import (
    QuestionnaireConfigurationError, ensure_period_questionnaire_assignments,
    questionnaire_assignment_errors_for_period, questionnaire_questions_for_period,
)


User = get_user_model()


class PeriodQuestionnaireTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = User.objects.create_user(username="period-owner", password="sample123")
        assign_user_role(cls.actor, "superadmin")
        cls.student = cls.make_version("student", 10)
        cls.supervisor = cls.make_version("supervisor", 10)
        cls.newer = cls.make_version("student", 11)
        cls.draft = cls.make_version("student", 12, status="draft")

    @classmethod
    def make_version(cls, kind, number, status="published", count=15):
        version = QuestionnaireVersion.objects.create(evaluator_type=kind, version_number=number,
                                                     status=status, title=f"{kind} v{number}")
        QuestionnaireQuestion.objects.bulk_create([
            QuestionnaireQuestion(questionnaire_version=version, evaluator_type=kind,
                                  order=i, text=f"Question {i}") for i in range(1, count + 1)
        ])
        return version

    def data(self, **overrides):
        result = {"semester": "1st", "academic_year": "2035-2036", "description": "Test period",
                  "student_questionnaire": str(self.student.pk),
                  "supervisor_questionnaire": str(self.supervisor.pk)}
        result.update(overrides)
        return result

    def create_period(self, **overrides):
        form = EvaluationPeriodForm(data=self.data(**overrides))
        self.assertTrue(form.is_valid(), form.errors)
        return form.save(actor=self.actor)

    def add_feedback(self, period):
        return Feedback.objects.create(student=self.actor, teacher=self.actor, period=period,
                                       text="Test feedback", predicted_label="pending", confidence=0)

    def test_both_choices_required(self):
        form = EvaluationPeriodForm(data=self.data(student_questionnaire="", supervisor_questionnaire=""))
        self.assertFalse(form.is_valid())
        self.assertIn("student_questionnaire", form.errors)
        self.assertIn("supervisor_questionnaire", form.errors)

    def test_academic_year_rejects_invalid_and_nonconsecutive_input_without_creating_data(self):
        before = EvaluationPeriod.objects.count()
        for year in ("2026", "2026/2027", "2026-2028", "2027-2026", "0000-0001", "２０２６-２０２７", "<script>", ""):
            with self.subTest(year=year):
                form = EvaluationPeriodForm(data=self.data(academic_year=year))
                self.assertFalse(form.is_valid())
                self.assertIn("academic_year", form.errors)
        self.assertEqual(EvaluationPeriod.objects.count(), before)

    def test_ajax_invalid_year_returns_field_errors_and_no_navigation(self):
        self.client.force_login(self.actor)
        response = self.client.post(reverse("evaluation_period_add"), self.data(
            academic_year="2035-2038", _period_modal="1"), HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 400)
        self.assertIn("academic_year", response.json()["errors"])
        self.assertNotIn("redirect_url", response.json())
        self.assertFalse(EvaluationPeriod.objects.filter(description="Test period").exists())

    def test_no_javascript_invalid_add_reopens_same_modal_with_all_values(self):
        self.client.force_login(self.actor)
        response = self.client.post(reverse("evaluation_period_add"), self.data(
            academic_year="2035-2038", _period_modal="1", description="Keep my text",
            start_date="2035-06-01", end_date="2035-10-31"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "superadmin/evaluation_period_list.html")
        self.assertEqual(response.context["open_period_modal"], "add-period-modal")
        form = response.context["add_form"]
        self.assertTrue(form.is_bound)
        self.assertEqual(form["description"].value(), "Keep my text")
        self.assertEqual(form["start_date"].value(), "2035-06-01")
        self.assertEqual(form["student_questionnaire"].value(), str(self.student.pk))
        self.assertContains(response, 'value="2035-2038"')

    def test_no_javascript_invalid_edit_preserves_bound_modal_and_database(self):
        period = self.create_period()
        self.client.force_login(self.actor)
        response = self.client.post(reverse("evaluation_period_edit", args=[period.pk]), self.data(
            academic_year="2035-2038", _period_modal="1", description="Unsaved description"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "superadmin/evaluation_period_list.html")
        self.assertEqual(response.context["open_period_modal"], f"edit-period-{period.pk}")
        row = next(row for row in response.context["rows"] if row.pk == period.pk)
        self.assertEqual(row.questionnaire_form["description"].value(), "Unsaved description")
        period.refresh_from_db()
        self.assertEqual(period.academic_year, "2035-2036")
        self.assertEqual(period.description, "Test period")

    def test_ajax_valid_period_saves_and_returns_list_destination(self):
        self.client.force_login(self.actor)
        response = self.client.post(reverse("evaluation_period_add"), self.data(_period_modal="1"),
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["redirect_url"], reverse("evaluation_period_list"))
        self.assertEqual(EvaluationPeriod.objects.filter(description="Test period").count(), 1)

    def test_ajax_duplicate_period_error_is_returned_inline(self):
        self.create_period()
        self.client.force_login(self.actor)
        response = self.client.post(reverse("evaluation_period_add"), self.data(_period_modal="1"),
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 400)
        self.assertIn("semester", response.json()["errors"])
        self.assertEqual(EvaluationPeriod.objects.filter(description="Test period").count(), 1)

    def test_draft_and_wrong_evaluator_type_rejected(self):
        for version in (self.draft, self.supervisor):
            form = EvaluationPeriodForm(data=self.data(student_questionnaire=version.pk))
            self.assertFalse(form.is_valid())
            self.assertIn("student_questionnaire", form.errors)

    def test_incompatible_set_blocks_create_even_when_marked_open(self):
        version = self.make_version("student", 13, count=14)
        self.client.force_login(self.actor)
        response = self.client.post(reverse("evaluation_period_add"), self.data(
            student_questionnaire=version.pk, is_open="on"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "exactly 15")
        self.assertFalse(EvaluationPeriod.objects.filter(description="Test period").exists())

    def test_saves_explicit_older_choice_and_publisher_actor(self):
        period = self.create_period()
        assignment = period.questionnaire_assignments.get(evaluator_type="student")
        self.assertEqual(assignment.questionnaire_version_id, self.student.pk)
        self.assertEqual(assignment.assigned_by_id, self.actor.pk)
        self.assertFalse(assignment.is_locked)

    def test_publishing_and_lock_helper_never_switch_assignment(self):
        period = self.create_period()
        self.draft.status = "published"
        self.draft.save()
        ensure_period_questionnaire_assignments(period)
        self.assertEqual(period.questionnaire_assignments.get(evaluator_type="student").questionnaire_version_id,
                         self.student.pk)

    def test_unused_closed_period_can_change_selection(self):
        period = self.create_period()
        form = EvaluationPeriodForm(data=self.data(student_questionnaire=self.newer.pk), instance=period)
        self.assertTrue(form.is_valid(), form.errors)
        form.save(actor=self.actor)
        self.assertEqual(period.questionnaire_assignments.get(evaluator_type="student").questionnaire_version_id,
                         self.newer.pk)

    def test_open_period_rejects_forged_change_even_if_post_closes_it(self):
        period = self.create_period(is_open="on")
        form = EvaluationPeriodForm(data=self.data(student_questionnaire=self.newer.pk), instance=period)
        self.assertFalse(form.is_valid())
        self.assertIn("student_questionnaire", form.errors)
        self.assertTrue(period.questionnaire_assignments.get(evaluator_type="student").is_locked)

    def test_closed_period_with_feedback_rejects_change(self):
        period = self.create_period()
        self.add_feedback(period)
        form = EvaluationPeriodForm(data=self.data(student_questionnaire=self.newer.pk), instance=period)
        self.assertFalse(form.is_valid())
        self.assertIn("student_questionnaire", form.errors)

    def test_save_rechecks_feedback_that_arrived_after_form_validation(self):
        period = self.create_period()
        form = EvaluationPeriodForm(data=self.data(student_questionnaire=self.newer.pk), instance=period)
        self.assertTrue(form.is_valid(), form.errors)
        self.add_feedback(period)
        with self.assertRaises(ValidationError):
            form.save(actor=self.actor)
        self.assertEqual(period.questionnaire_assignments.get(evaluator_type="student").questionnaire_version_id,
                         self.student.pk)

    def test_missing_assignment_never_bootstraps_or_falls_back(self):
        period = EvaluationPeriod.objects.create(name="Unconfigured")
        before = QuestionnaireVersion.objects.count()
        self.assertTrue(questionnaire_assignment_errors_for_period(period))
        self.assertEqual(ensure_period_questionnaire_assignments(period), [])
        with self.assertRaises(QuestionnaireConfigurationError):
            questionnaire_questions_for_period(period, "student")
        self.assertEqual(QuestionnaireVersion.objects.count(), before)
        self.assertFalse(period.questionnaire_assignments.exists())

    def test_assigned_empty_version_blocks_instead_of_using_newer(self):
        period = self.create_period()
        self.student.questions.all().delete()
        with self.assertRaises(QuestionnaireConfigurationError):
            questionnaire_questions_for_period(period, "student")

    def test_toggle_open_validates_and_closing_unused_period_unlocks(self):
        period = self.create_period()
        self.client.force_login(self.actor)
        url = reverse("evaluation_period_toggle_open", args=[period.pk])
        self.assertEqual(self.client.post(url).status_code, 302)
        period.refresh_from_db()
        self.assertTrue(period.is_open)
        self.assertTrue(all(a.is_locked for a in period.questionnaire_assignments.all()))
        self.client.post(url)
        period.refresh_from_db()
        self.assertFalse(period.is_open)
        self.assertFalse(any(a.is_locked for a in period.questionnaire_assignments.all()))

    def test_toggle_open_missing_assignments_does_not_open(self):
        period = EvaluationPeriod.objects.create(name="Unconfigured")
        self.client.force_login(self.actor)
        self.client.post(reverse("evaluation_period_toggle_open", args=[period.pk]))
        period.refresh_from_db()
        self.assertFalse(period.is_open)
        self.assertFalse(period.questionnaire_assignments.exists())

    def test_edit_open_checkbox_validates_instrument(self):
        period = self.create_period()
        self.student.questions.all().delete()
        self.client.force_login(self.actor)
        response = self.client.post(reverse("evaluation_period_edit", args=[period.pk]), self.data(is_open="on"))
        self.assertEqual(response.status_code, 200)
        period.refresh_from_db()
        self.assertFalse(period.is_open)

    def test_list_and_preview_show_selected_version(self):
        period = self.create_period()
        self.client.force_login(self.actor)
        response = self.client.get(reverse("evaluation_period_list"))
        self.assertContains(response, 'name="student_questionnaire"')
        self.assertContains(response, 'name="supervisor_questionnaire"')
        self.assertContains(response, "student v10")
        self.assertContains(response, "Preview SET questions")
        preview = self.client.get(reverse("questionnaire_version_preview", args=[self.student.pk]))
        self.assertContains(preview, "Question 15")
        self.assertNotContains(preview, 'name="q_')

    def test_draft_cannot_be_previewed_as_published_instrument(self):
        self.client.force_login(self.actor)
        response = self.client.get(reverse("questionnaire_version_preview", args=[self.draft.pk]))
        self.assertEqual(response.status_code, 404)

    def test_resolver_uses_exact_assignment(self):
        period = self.create_period()
        versions = set(questionnaire_questions_for_period(period, "student").values_list("questionnaire_version_id", flat=True))
        self.assertEqual(versions, {self.student.pk})
