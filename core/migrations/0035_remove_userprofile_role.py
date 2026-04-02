# Generated manually to remove legacy text role from user profile.

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0034_role_and_userrole"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="userprofile",
            name="role",
        ),
    ]
