"""Isolated in-memory database for tests; never use the configured local MySQL database."""
from .settings import *  # noqa: F403

DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
COMMENT_SUMMARIES_ASYNC = False
COMMENT_ENCRYPTION_KEYS = ("G0_iUOJ5-kCzFOCzlgX9D55tPX0O3kzpylnUk2WU-HE=",)
