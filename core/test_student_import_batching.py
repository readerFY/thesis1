from types import SimpleNamespace

from django.contrib.auth import get_user_model

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

import core.views  # noqa: F401
from core.models import AllowedEmail, Role, UserProfile, UserRole
from core.student_accounts import provision_student_account
from core.views_teacher.codes import _student_import_collision_lookup_sets


User = get_user_model()


class StudentImportBatchLookupTests(TestCase):
    def test_collision_candidates_are_loaded_with_one_query(self):
        rows = []
        for index in range(30):
            student_id = f"2026-{index:04d}"
            email = f"student{index}.example@bisu.edu.ph"
            User.objects.create_user(
                username=student_id,
                email=email,
                password="test-password",
            )
            rows.append({
                "status": "new",
                "student_id": student_id,
                "email": email,
            })

        with CaptureQueriesContext(connection) as queries:
            existing_emails, existing_usernames = _student_import_collision_lookup_sets(rows)

        self.assertEqual(len(queries), 1)
        self.assertEqual(len(existing_emails), 30)
        self.assertEqual(len(existing_usernames), 30)

    def test_account_creation_keeps_email_and_username_collision_fallback(self):
        User.objects.create_user(
            username="2026-0001",
            email="jane.doe@bisu.edu.ph",
            password="test-password",
        )
        rows = [{
            "status": "new",
            "student_id": "2026-0001",
            "email": "jane.doe@bisu.edu.ph",
        }]
        existing_emails, existing_usernames = _student_import_collision_lookup_sets(rows)
        student_role = Role.objects.get(role_name="student")

        result = provision_student_account(
            "2026-0001",
            "Jane",
            "Doe",
            SimpleNamespace(course=None),
            preferred_email="jane.doe@bisu.edu.ph",
            send_email=False,
            existing_emails=existing_emails,
            existing_usernames=existing_usernames,
            reserved_import_emails=set(),
            student_role=student_role,
        )

        self.assertTrue(result["created"])
        self.assertEqual(result["user"].username, "2026-0001_2")
        self.assertEqual(result["user"].email, "jane.doe2@bisu.edu.ph")
        self.assertTrue(UserProfile.objects.filter(user=result["user"], student_id="2026-0001").exists())
        self.assertTrue(AllowedEmail.objects.filter(email="jane.doe2@bisu.edu.ph", is_registered=True).exists())
        self.assertTrue(Role.objects.filter(role_name="student").exists())
        self.assertTrue(UserRole.objects.filter(user=result["user"], role__role_name="student").exists())
