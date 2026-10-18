import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from django.core import mail
from django.test import SimpleTestCase, override_settings

from core.student_accounts import (
    _deliver_student_account_email,
    send_student_account_email,
    send_student_account_emails,
)
from core.student_email_tasks import _send_student_account_email


class EmailJSStudentNotificationTests(SimpleTestCase):
    def setUp(self):
        import core.student_accounts

        core.student_accounts._EMAILJS_LAST_REQUEST_AT = 0.0
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings_override = override_settings(
            EMAIL_DELIVERY_MODE="emailjs",
            EMAILJS_SERVICE_ID="service_test",
            EMAILJS_TEMPLATE_ID="template_test",
            EMAILJS_PUBLIC_KEY="public_test_key",
            EMAILJS_PRIVATE_KEY="private_test_key",
            EMAIL_FILE_PATH=self.temp_dir.name,
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            SYSTEM_BASE_URL="https://tes.example.test",
        )
        self.settings_override.enable()

    def tearDown(self):
        self.settings_override.disable()
        self.temp_dir.cleanup()

    @staticmethod
    def _success_response(*args, **kwargs):
        response = MagicMock()
        response.status_code = 200
        response.raise_for_status.return_value = None
        return response

    @staticmethod
    def _account(student_id, email):
        return SimpleNamespace(
            userprofile=SimpleNamespace(student_id=student_id),
            get_full_name=lambda: "Test Student",
            username=student_id,
            email=email,
        )

    def test_emailjs_sends_to_the_registered_student_email_without_redirect(self):
        user = self._account("MOCK-001", "panelist@bisu.edu.ph")
        with patch(
            "core.student_accounts.httpx.post",
            return_value=self._success_response(),
        ) as send:
            send_student_account_email(user, "temporary-secret")

        payload = send.call_args.kwargs["json"]
        params = payload["template_params"]
        self.assertEqual(params["to_email"], user.email)
        self.assertEqual(params["student_email"], user.email)
        self.assertEqual(params["subject"], "BISU TES account details")
        self.assertEqual(params["login_url"], "https://tes.example.test/accounts/login/")
        self.assertEqual(params["temporary_password"], "temporary-secret")
        self.assertEqual(params["demo_notice"], "")
        self.assertEqual(payload["accessToken"], "private_test_key")
        self.assertEqual(send.call_args.args[0], "https://api.emailjs.com/api/v1.0/email/send")
        self.assertEqual(
            send.call_args.kwargs["headers"]["User-Agent"],
            "BISU-Teacher-Evaluation-System/1.0",
        )
        send.assert_called_once()

    def test_async_worker_uses_the_same_registered_email_sender(self):
        with patch(
            "core.student_accounts.httpx.post",
            return_value=self._success_response(),
        ) as send:
            _send_student_account_email(
                "panelist@bisu.edu.ph", "Test Student", "MOCK-002",
                "temporary-secret", "https://tes.example.test/accounts/login/",
            )
        payload = send.call_args.kwargs["json"]
        self.assertEqual(payload["template_params"]["to_email"], "panelist@bisu.edu.ph")

    def test_batch_sender_sends_each_account_to_its_own_registered_email(self):
        accounts = [
            (self._account("MOCK-001", "one@bisu.edu.ph"), "secret-one"),
            (self._account("MOCK-002", "two@bisu.edu.ph"), "secret-two"),
        ]
        with (
            patch("core.student_accounts.time.sleep"),
            patch(
                "core.student_accounts.httpx.post",
                return_value=self._success_response(),
            ) as send,
        ):
            errors = send_student_account_emails(accounts)

        self.assertEqual(errors, [])
        self.assertEqual(send.call_count, 2)
        sent_to = [
            call.kwargs["json"]["template_params"]["to_email"]
            for call in send.call_args_list
        ]
        self.assertEqual(sent_to, ["one@bisu.edu.ph", "two@bisu.edu.ph"])

    def test_invalid_configuration_or_recipient_fails_closed(self):
        user = self._account("MOCK-003", "not-an-email")
        with (
            override_settings(EMAILJS_PRIVATE_KEY=""),
            patch("core.student_accounts.httpx.post") as send,
        ):
            with self.assertRaises(ValueError):
                send_student_account_email(user, "temporary-secret")
        send.assert_not_called()

        user.email = "not-an-email"
        with patch("core.student_accounts.httpx.post") as send:
            with self.assertRaises(ValueError):
                send_student_account_email(user, "temporary-secret")
        send.assert_not_called()

    def test_file_mode_stays_local(self):
        with (
            override_settings(EMAIL_DELIVERY_MODE="file"),
            patch("core.student_accounts.httpx.post") as send,
        ):
            _deliver_student_account_email(
                "Test Student", "MOCK-004", "student@bisu.edu.ph", "temporary-secret",
                "https://tes.example.test/accounts/login/",
            )

        send.assert_not_called()
        email_files = list(Path(self.temp_dir.name).glob("*.log"))
        self.assertEqual(len(email_files), 1)
        self.assertIn("student@bisu.edu.ph", email_files[0].read_text(encoding="utf-8"))

    def test_emailjs_mode_does_not_depend_on_debug_mode(self):
        user = self._account("MOCK-005", "student@bisu.edu.ph")
        with (
            override_settings(DEBUG=False),
            patch(
                "core.student_accounts.httpx.post",
                return_value=self._success_response(),
            ) as send,
        ):
            send_student_account_email(user, "temporary-secret")
        send.assert_called_once()

    def test_cloudflare_1010_logs_safe_response_headers(self):
        user = self._account("MOCK-006", "private.student@bisu.edu.ph")
        request = httpx.Request("POST", "https://api.emailjs.com/api/v1.0/email/send")
        response = httpx.Response(
            403,
            request=request,
            headers={
                "server": "cloudflare",
                "cf-ray": "test-ray-id",
                "cf-cache-status": "DYNAMIC",
                "content-type": "text/plain",
            },
            text="error code: 1010 recipient=private.student@bisu.edu.ph password=temporary-secret",
        )
        with (
            patch("core.student_accounts.httpx.post", return_value=response),
            self.assertLogs("core.student_accounts", level="WARNING") as captured,
        ):
            with self.assertRaisesRegex(RuntimeError, "could not send"):
                send_student_account_email(user, "temporary-secret")

        log_output = "\n".join(captured.output)
        self.assertIn("status=403", log_output)
        self.assertIn("1010", log_output)
        self.assertIn("cloudflare", log_output)
        self.assertIn("cf-ray", log_output)
        self.assertNotIn(user.email, log_output)
        self.assertNotIn("temporary-secret", log_output)
