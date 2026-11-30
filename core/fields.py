"""Database fields for sensitive application data."""

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models


class EncryptedTextField(models.TextField):
    """Store text as Fernet ciphertext while returning plaintext to Django."""

    def _fernets(self):
        configured = getattr(settings, "COMMENT_ENCRYPTION_KEYS", ())
        if isinstance(configured, str):
            configured = [key.strip() for key in configured.split(",") if key.strip()]
        if not configured:
            raise ImproperlyConfigured(
                "COMMENT_ENCRYPTION_KEYS must contain a Fernet key before comments can be used."
            )
        try:
            return [Fernet(key.encode("utf-8") if isinstance(key, str) else key) for key in configured]
        except (TypeError, ValueError) as exc:
            raise ImproperlyConfigured("COMMENT_ENCRYPTION_KEYS contains an invalid Fernet key.") from exc

    def get_db_prep_value(self, value, connection, prepared=False):
        value = super().get_db_prep_value(value, connection, prepared)
        if value is None:
            return None
        return self._fernets()[0].encrypt(str(value).encode("utf-8")).decode("ascii")

    def from_db_value(self, value, expression, connection):
        if value is None:
            return None
        token = value.encode("utf-8") if isinstance(value, str) else value
        for fernet in self._fernets():
            try:
                return fernet.decrypt(token).decode("utf-8")
            except InvalidToken:
                continue
        raise ImproperlyConfigured(
            "A stored comment cannot be decrypted with COMMENT_ENCRYPTION_KEYS. "
            "Restore the correct key before accessing comments."
        )
