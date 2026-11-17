from django.contrib.auth import get_user_model

from django.test import TestCase

from core.forms import AllowedEmailAdminEditForm
from core.models import AllowedEmail, UserProfile


User = get_user_model()


class UserManagementUsernameTests(TestCase):
    def test_profile_edits_preserve_username_without_a_username_input(self):
        user = User.objects.create_user(username="original-login", email="account@example.invalid")
        profile = UserProfile.objects.create(user=user)
        allowed = AllowedEmail.objects.create(email=user.email, allowed_type="admin", is_registered=True)
        for submitted in ({}, {"username": "replacement-login"}):
            with self.subTest(submitted=submitted):
                form = AllowedEmailAdminEditForm(
                    data={"email": user.email, "allowed_type": "admin", "first_name": "Updated", "last_name": "Name", **submitted},
                    allowed=allowed, user=user, profile=profile,
                )
                self.assertTrue(form.is_valid(), form.errors)
                form.save()
                user.refresh_from_db()
                self.assertEqual(user.username, "original-login")
                self.assertEqual(user.first_name, "Updated")

    def test_new_account_gets_unique_generated_username(self):
        User.objects.create_user(username="Account")
        allowed = AllowedEmail.objects.create(email="account@example.invalid", allowed_type="admin")
        form = AllowedEmailAdminEditForm(
            data={"email": allowed.email, "allowed_type": "admin", "first_name": "New", "last_name": "Account"},
            allowed=allowed,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(form.created_user.username, "account_2")
        self.assertTrue(form.created_user.check_password(form.created_temporary_password))


class UserManagementDeactivationTests(TestCase):
    def setUp(self):
        from core.models import set_user_roles
        self.actor = User.objects.create_superuser(username="account-manager", password="test-password", email="manager@example.invalid")
        set_user_roles(self.actor, ["superadmin"])
        self.target = User.objects.create_user(username="target-account", password="test-password", email="target@example.invalid")
        self.target.middle_name = "Preserved"
        self.target.save(update_fields=["middle_name"])
        set_user_roles(self.target, ["student"])
        self.profile = UserProfile.objects.create(user=self.target)
        self.allowed = AllowedEmail.objects.create(email=self.target.email, allowed_type="student", is_registered=True)
        self.client.force_login(self.actor)

    def action_url(self, allowed=None):
        from django.urls import reverse
        return reverse("allowed_email_delete", args=[(allowed or self.allowed).pk])

    def test_deactivation_preserves_records_and_blocks_login_and_existing_session(self):
        from django.test import Client
        from core.models import Feedback, QuestionnaireQuestion, QuestionnaireResponse
        other_session = Client()
        other_session.force_login(self.target)
        teacher = User.objects.create_user(username="retained-teacher")
        feedback = Feedback.objects.create(student=self.target, teacher=teacher, text="Retained evaluation", predicted_label="positive", confidence=0.9)
        question = QuestionnaireQuestion.objects.create(text="Retained question")
        answer = QuestionnaireResponse.objects.create(feedback=feedback, question=question, rating=5)
        response = self.client.post(self.action_url())
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.assertFalse(self.target.is_active)
        self.assertTrue(self.target.check_password("test-password"))
        self.assertTrue(AllowedEmail.objects.filter(pk=self.allowed.pk, is_registered=True).exists())
        self.assertTrue(UserProfile.objects.filter(pk=self.profile.pk).exists())
        self.assertEqual(User.objects.get(pk=self.target.pk).middle_name, "Preserved")
        self.assertTrue(Feedback.objects.filter(pk=feedback.pk).exists())
        self.assertTrue(QuestionnaireResponse.objects.filter(pk=answer.pk).exists())
        self.assertTrue(self.target.role_assignments.exists())
        self.assertFalse(Client().login(username=self.target.username, password="test-password"))
        response = other_session.get("/")
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_unused_authorization_is_removed(self):
        unused = AllowedEmail.objects.create(email="unused@example.invalid", allowed_type="teacher")
        self.client.post(self.action_url(unused))
        self.assertFalse(AllowedEmail.objects.filter(pk=unused.pk).exists())
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)

    def test_cannot_deactivate_self_or_remove_own_authorization(self):
        own = AllowedEmail.objects.create(email=self.actor.email, allowed_type="superadmin", is_registered=True)
        self.client.post(self.action_url(own))
        self.actor.refresh_from_db()
        self.assertTrue(self.actor.is_active)
        self.assertTrue(AllowedEmail.objects.filter(pk=own.pk).exists())

    def test_get_only_displays_confirmation(self):
        response = self.client.get(self.action_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Deactivate Account?")
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)

    def test_repeated_action_keeps_inactive_account_and_authorization(self):
        self.client.post(self.action_url())
        self.client.post(self.action_url())
        self.assertTrue(User.objects.filter(pk=self.target.pk, is_active=False).exists())
        self.assertTrue(AllowedEmail.objects.filter(pk=self.allowed.pk).exists())

    def test_non_superadmin_cannot_deactivate_users(self):
        from core.models import set_user_roles
        outsider = User.objects.create_user(username="other-student")
        set_user_roles(outsider, ["student"])
        self.client.force_login(outsider)
        self.client.post(self.action_url())
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)
        self.assertTrue(AllowedEmail.objects.filter(pk=self.allowed.pk).exists())

    def test_ambiguous_email_does_not_deactivate_either_account(self):
        duplicate = User.objects.create_user(username="duplicate-email", email=self.target.email)
        self.client.post(self.action_url())
        self.target.refresh_from_db()
        duplicate.refresh_from_db()
        self.assertTrue(self.target.is_active)
        self.assertTrue(duplicate.is_active)

    def test_another_superadmin_can_be_deactivated_without_losing_actor(self):
        from core.models import set_user_roles
        set_user_roles(self.target, ["superadmin"])
        self.allowed.allowed_type = "superadmin"
        self.allowed.save(update_fields=["allowed_type"])
        self.client.post(self.action_url())
        self.target.refresh_from_db()
        self.actor.refresh_from_db()
        self.assertFalse(self.target.is_active)
        self.assertTrue(self.actor.is_active)
