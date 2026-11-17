from django.conf import settings
from django.db import migrations


def copy_middle_names_to_users(apps, schema_editor):
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    Profile = apps.get_model("core", "UserProfile")
    alias = schema_editor.connection.alias
    for profile in Profile.objects.using(alias).exclude(middle_name="").iterator(chunk_size=500):
        User.objects.using(alias).filter(pk=profile.user_id, middle_name="").update(
            middle_name=profile.middle_name
        )


def restore_middle_names_to_profiles(apps, schema_editor):
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    Profile = apps.get_model("core", "UserProfile")
    alias = schema_editor.connection.alias
    for user in User.objects.using(alias).exclude(middle_name="").iterator(chunk_size=500):
        Profile.objects.using(alias).filter(user_id=user.pk).update(middle_name=user.middle_name)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0052_commentsummary"),
        ("accounts", "0002_user_middle_name"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(copy_middle_names_to_users, restore_middle_names_to_profiles),
        migrations.RemoveField(model_name="userprofile", name="middle_name"),
    ]
