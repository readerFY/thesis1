# Generated manually to normalize user roles into dedicated role tables.

from django.conf import settings
from django.db import migrations, models


ROLE_VALUES = ("student", "teacher", "admin", "supervisor", "superadmin")


def forwards_backfill_user_roles(apps, schema_editor):
    Role = apps.get_model("core", "Role")
    UserRole = apps.get_model("core", "UserRole")
    UserProfile = apps.get_model("core", "UserProfile")
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))

    role_map = {}
    for role_name in ROLE_VALUES:
        role_obj, _ = Role.objects.get_or_create(role_name=role_name)
        role_map[role_name] = role_obj

    for profile in UserProfile.objects.all().iterator():
        role_name = (getattr(profile, "role", "") or "").strip().lower()
        if role_name not in role_map:
            continue

        supervisor_type = ""
        if role_name == "supervisor":
            raw_type = (getattr(profile, "supervisor_type", "") or "").strip().lower()
            supervisor_type = raw_type if raw_type in {"chairperson", "dean"} else "chairperson"

        UserRole.objects.get_or_create(
            user_id=profile.user_id,
            role_id=role_map[role_name].role_id,
            defaults={"supervisor_type": supervisor_type},
        )

        if role_name == "supervisor":
            UserRole.objects.get_or_create(
                user_id=profile.user_id,
                role_id=role_map["teacher"].role_id,
                defaults={"supervisor_type": ""},
            )

    for user in User.objects.filter(is_superuser=True).only("id").iterator():
        UserRole.objects.get_or_create(
            user_id=user.id,
            role_id=role_map["superadmin"].role_id,
            defaults={"supervisor_type": ""},
        )
    for user in User.objects.filter(is_staff=True, is_superuser=False).only("id").iterator():
        UserRole.objects.get_or_create(
            user_id=user.id,
            role_id=role_map["admin"].role_id,
            defaults={"supervisor_type": ""},
        )

    user_ids_with_roles = UserRole.objects.values_list("user_id", flat=True).distinct()
    for user in User.objects.exclude(id__in=user_ids_with_roles).only("id", "is_superuser", "is_staff").iterator():
        default_role = "superadmin" if user.is_superuser else "admin" if user.is_staff else "student"
        UserRole.objects.get_or_create(
            user_id=user.id,
            role_id=role_map[default_role].role_id,
            defaults={"supervisor_type": ""},
        )


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0033_backfill_subject_year_semester_from_offerings"),
    ]

    operations = [
        migrations.CreateModel(
            name="Role",
            fields=[
                ("role_id", models.AutoField(primary_key=True, serialize=False)),
                (
                    "role_name",
                    models.CharField(
                        choices=[
                            ("student", "Student"),
                            ("teacher", "Teacher"),
                            ("admin", "Secretary/Admin"),
                            ("supervisor", "Supervisor"),
                            ("superadmin", "Superadmin"),
                        ],
                        max_length=30,
                        unique=True,
                    ),
                ),
            ],
            options={
                "ordering": ("role_name",),
            },
        ),
        migrations.CreateModel(
            name="UserRole",
            fields=[
                ("user_role_id", models.AutoField(primary_key=True, serialize=False)),
                (
                    "supervisor_type",
                    models.CharField(
                        blank=True,
                        choices=[("chairperson", "Chairperson"), ("dean", "Dean")],
                        default="",
                        max_length=20,
                    ),
                ),
                (
                    "role",
                    models.ForeignKey(
                        on_delete=models.deletion.PROTECT,
                        related_name="user_assignments",
                        to="core.role",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=models.deletion.CASCADE,
                        related_name="role_assignments",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ("user_id", "role__role_name"),
            },
        ),
        migrations.AddConstraint(
            model_name="userrole",
            constraint=models.UniqueConstraint(
                fields=("user", "role"),
                name="unique_user_role_assignment",
            ),
        ),
        migrations.RunPython(forwards_backfill_user_roles, migrations.RunPython.noop),
    ]
