from cryptography.fernet import Fernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import migrations

import core.fields


def _primary_fernet():
    keys = getattr(settings, "COMMENT_ENCRYPTION_KEYS", ())
    if isinstance(keys, str):
        keys = [key.strip() for key in keys.split(",") if key.strip()]
    if not keys:
        raise ImproperlyConfigured(
            "Set COMMENT_ENCRYPTION_KEYS before applying the comment-encryption migration."
        )
    try:
        return Fernet(keys[0].encode("utf-8") if isinstance(keys[0], str) else keys[0])
    except (TypeError, ValueError) as exc:
        raise ImproperlyConfigured("COMMENT_ENCRYPTION_KEYS contains an invalid Fernet key.") from exc


def encrypt_existing_comments(apps, schema_editor):
    Feedback = apps.get_model("core", "Feedback")
    alias = schema_editor.connection.alias
    fernet = _primary_fernet()
    for feedback_id, text in Feedback.objects.using(alias).values_list("pk", "text").iterator(chunk_size=250):
        ciphertext = fernet.encrypt((text or "").encode("utf-8")).decode("ascii")
        Feedback.objects.using(alias).filter(pk=feedback_id).update(text=ciphertext)


def decrypt_existing_comments(apps, schema_editor):
    Feedback = apps.get_model("core", "Feedback")
    alias = schema_editor.connection.alias
    fernet = _primary_fernet()
    for feedback_id, text in Feedback.objects.using(alias).values_list("pk", "text").iterator(chunk_size=250):
        try:
            plaintext = fernet.decrypt((text or "").encode("utf-8")).decode("utf-8")
        except Exception as exc:
            raise ImproperlyConfigured(
                "Cannot reverse comment encryption without the original COMMENT_ENCRYPTION_KEYS key."
            ) from exc
        Feedback.objects.using(alias).filter(pk=feedback_id).update(text=plaintext)


class Migration(migrations.Migration):
    dependencies = [("core", "0053_move_middle_name_to_user")]

    operations = [
        migrations.RunPython(encrypt_existing_comments, decrypt_existing_comments),
        migrations.AlterField(
            model_name="feedback",
            name="text",
            field=core.fields.EncryptedTextField(),
        ),
    ]
