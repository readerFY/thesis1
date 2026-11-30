from django.db import connection
from django.test import TestCase

from accounts.models import User
from core.models import Feedback


class FeedbackCommentEncryptionTests(TestCase):
    def test_comment_is_ciphertext_in_database_and_plaintext_in_application(self):
        evaluator = User.objects.create_user(username="comment-evaluator", password="test-pass")
        teacher = User.objects.create_user(username="comment-teacher", password="test-pass")
        comment = "Explains complex lessons clearly."
        feedback = Feedback.objects.create(
            student=evaluator,
            teacher=teacher,
            text=comment,
            predicted_label="positive",
            confidence=0.99,
        )

        with connection.cursor() as cursor:
            cursor.execute("SELECT text FROM core_feedback WHERE id = %s", [feedback.pk])
            stored_value = cursor.fetchone()[0]

        self.assertNotEqual(stored_value, comment)
        self.assertNotIn(comment, stored_value)
        self.assertTrue(stored_value.startswith("gAAAA"))
        self.assertEqual(Feedback.objects.get(pk=feedback.pk).text, comment)
        self.assertEqual(Feedback.objects.values_list("text", flat=True).get(pk=feedback.pk), comment)
