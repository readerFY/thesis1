# Generated manually to backfill curriculum year/semester from existing offerings.

from django.db import migrations
from django.db.models import Q


def _normalize_semester(raw_value):
    normalized = (raw_value or "").strip().lower()
    if normalized in {"1", "1st", "first", "first semester"}:
        return "1"
    if normalized in {"2", "2nd", "second", "second semester"}:
        return "2"
    if normalized == "summer":
        return "summer"
    return (raw_value or "").strip()


def _most_common(values_count):
    if not values_count:
        return ""
    return sorted(values_count.items(), key=lambda item: (-item[1], item[0]))[0][0]


def backfill_subject_year_semester_from_offerings(apps, schema_editor):
    AcademicSubject = apps.get_model("core", "AcademicSubject")
    CourseOffering = apps.get_model("core", "CourseOffering")

    subjects = AcademicSubject.objects.filter(
        Q(year_level__isnull=True)
        | Q(year_level="")
        | Q(semester__isnull=True)
        | Q(semester="")
    )

    for subject in subjects.iterator():
        offerings = CourseOffering.objects.filter(subject_id=subject.pk).select_related("semester_ref")

        year_counts = {}
        semester_counts = {}
        for offering in offerings:
            year_value = (getattr(offering, "year_level", "") or "").strip()
            if year_value:
                year_counts[year_value] = year_counts.get(year_value, 0) + 1

            semester_raw = ""
            semester_ref = getattr(offering, "semester_ref", None)
            if semester_ref is not None:
                semester_raw = (getattr(semester_ref, "semester_name", "") or "").strip()
            semester_value = _normalize_semester(semester_raw)
            if semester_value:
                semester_counts[semester_value] = semester_counts.get(semester_value, 0) + 1

        best_year = _most_common(year_counts)
        best_semester = _most_common(semester_counts)

        update_fields = []
        if (not (subject.year_level or "").strip()) and best_year:
            subject.year_level = best_year
            update_fields.append("year_level")
        if (not (subject.semester or "").strip()) and best_semester:
            subject.semester = best_semester
            update_fields.append("semester")

        if update_fields:
            subject.save(update_fields=update_fields)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0032_alter_academicsubject_options_and_more"),
    ]

    operations = [
        migrations.RunPython(backfill_subject_year_semester_from_offerings, migrations.RunPython.noop),
    ]
