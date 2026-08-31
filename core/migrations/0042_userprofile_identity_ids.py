from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0041_userprofile_faculty_rank"),
    ]

    operations = [
        migrations.AddField(
            model_name="userprofile",
            name="student_id",
            field=models.CharField(blank=True, max_length=50, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="userprofile",
            name="faculty_id",
            field=models.CharField(blank=True, max_length=50, null=True, unique=True),
        ),
    ]
