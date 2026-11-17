from django.contrib.auth import get_user_model

from django.test import TestCase
from django.urls import reverse

from core.models import QuestionnaireQuestion, QuestionnaireVersion, assign_user_role


User = get_user_model()


class QuestionnaireDraftRecoveryTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user(username="draft-owner")
        assign_user_role(self.actor, "superadmin")
        self.client.force_login(self.actor)
        self.source = QuestionnaireVersion.objects.create(
            evaluator_type="student", version_number=10, status="published", title="SET",
        )
        QuestionnaireQuestion.objects.create(
            questionnaire_version=self.source, evaluator_type="student", order=1, text="Original question",
        )

    def create_draft(self):
        return self.client.post(reverse("questionnaire_version_create"), {
            "type": "student", "source_version": self.source.pk, "title": "Working draft",
        })

    def test_interrupted_draft_reopens_without_creating_another(self):
        self.create_draft()
        draft = QuestionnaireVersion.objects.get(status="draft")
        response = self.client.get(reverse("questionnaire_list"))
        self.assertEqual(response.context["active_draft"], draft)
        self.assertContains(response, 'data-modal-target="draft-editor-modal">Create New</button>')
        self.assertNotContains(response, "Continue Draft")
        response = self.create_draft()
        self.assertIn(f"draft={draft.pk}&open_draft=1", response.url)
        self.assertEqual(QuestionnaireVersion.objects.filter(status="draft").count(), 1)

    def test_cancelled_draft_is_not_reopened_and_next_creation_is_fresh(self):
        self.create_draft()
        draft = QuestionnaireVersion.objects.get(status="draft")
        draft.questions.update(text="Changed draft wording")
        self.client.post(reverse("questionnaire_version_cancel_draft", args=[draft.pk]))
        self.assertFalse(QuestionnaireVersion.objects.filter(pk=draft.pk).exists())
        response = self.client.get(reverse("questionnaire_list"))
        self.assertIsNone(response.context["active_draft"])
        self.create_draft()
        new_draft = QuestionnaireVersion.objects.get(status="draft")
        self.assertNotEqual(new_draft.pk, draft.pk)
        self.assertEqual(new_draft.questions.get().text, "Original question")

    def test_other_authors_drafts_are_not_automatically_resumed(self):
        other = User.objects.create_user(username="other-author")
        QuestionnaireVersion.objects.create(
            evaluator_type="student", version_number=20, status="draft", title="Other draft", created_by=other,
        )
        self.create_draft()
        self.assertEqual(QuestionnaireVersion.objects.filter(status="draft", created_by=self.actor).count(), 1)
