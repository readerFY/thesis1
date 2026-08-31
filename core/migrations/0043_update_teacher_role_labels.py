from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0042_userprofile_identity_ids"),
    ]

    operations = [
        migrations.AlterField(
            model_name="allowedemail",
            name="allowed_type",
            field=models.CharField(
                choices=[
                    ("student", "Student"),
                    ("teacher", "Instructor"),
                    ("admin", "Admin/Secretary"),
                    ("supervisor", "Supervisor/Dean/Chair"),
                    ("superadmin", "Superadmin"),
                ],
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="role",
            name="role_name",
            field=models.CharField(
                choices=[
                    ("student", "Student"),
                    ("teacher", "Instructor"),
                    ("admin", "Secretary/Admin"),
                    ("supervisor", "Supervisor"),
                    ("superadmin", "Superadmin"),
                ],
                max_length=30,
                unique=True,
            ),
        ),
    ]
