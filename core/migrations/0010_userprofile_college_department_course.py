from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0009_evaluationperiod_academic_year_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="userprofile",
            name="college",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
        migrations.AddField(
            model_name="userprofile",
            name="course",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
        migrations.AddField(
            model_name="userprofile",
            name="department",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
    ]
