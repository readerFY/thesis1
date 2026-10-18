"""In-process background delivery for student account emails.

This lightweight queue keeps local development and demos independent of Redis.
Jobs live only in process memory, so production deployments that require durable
delivery should replace this executor with a persistent task queue.
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
logger = logging.getLogger(__name__)
_EMAIL_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="student-email")


def _send_student_account_email(recipient, full_name, username, temporary_password, login_url):
    started = time.perf_counter()
    failed = False
    try:
        from .student_accounts import _deliver_student_account_email

        _deliver_student_account_email(
            full_name, username, recipient, temporary_password, login_url,
        )
    except Exception:
        failed = True
        raise
    finally:
        if getattr(settings, "STUDENT_IMPORT_PERFORMANCE_LOGGING", False):
            logger.warning(
                "student_import_email_performance attempted=1 send_ms=%.1f failed=%s",
                (time.perf_counter() - started) * 1000,
                failed,
            )


def queue_student_account_email(user, temporary_password, request=None):
    """Schedule account email delivery without persisting the temporary password."""
    from .student_accounts import _student_account_login_url

    recipient = user.email
    full_name = user.get_full_name()
    username = user.username

    def submit_email():
        try:
            login_url = _student_account_login_url(request)
        except Exception:
            # Invalid URL configuration must not roll back committed student records.
            logger.error(
                "Student account email was not queued because the login URL configuration is invalid."
            )
            return
        future = _EMAIL_EXECUTOR.submit(
            _send_student_account_email,
            recipient,
            full_name,
            username,
            temporary_password,
            login_url,
        )

        def log_delivery_failure(completed):
            try:
                completed.result()
            except Exception:
                logger.exception("Could not send student account email.")

        future.add_done_callback(log_delivery_failure)

    # In the bulk import flow this waits until the enclosing account/enrollment
    # transaction commits. The password remains only in this process's memory.
    from django.db import transaction

    transaction.on_commit(submit_email, robust=True)
