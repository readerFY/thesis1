from django.contrib.auth.models import User
from django.test import TestCase

from core.forms import AllowedEmailAdminEditForm
from core.models import AllowedEmail, UserProfile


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
