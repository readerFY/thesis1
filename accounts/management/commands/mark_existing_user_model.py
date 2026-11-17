from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections
from django.db.migrations.recorder import MigrationRecorder


class Command(BaseCommand):
    help = "Record the verified legacy auth_user table as accounts.User on the original database."
    requires_system_checks = []

    expected_user_count = 528
    required_tables = {
        "auth_user",
        "auth_user_groups",
        "auth_user_user_permissions",
        "core_userprofile",
        "core_feedback",
        "django_migrations",
    }

    def handle(self, *args, **options):
        connection = connections["default"]
        if settings.AUTH_USER_MODEL != "accounts.User":
            raise CommandError("Use the main project settings for this one-time step.")
        if connection.settings_dict.get("NAME") != "eval_system_db":
            raise CommandError("Refusing to run: the database must be exactly eval_system_db.")

        tables = set(connection.introspection.table_names())
        missing = self.required_tables - tables
        if missing:
            raise CommandError(f"Refusing to run: expected tables are missing: {', '.join(sorted(missing))}.")

        with connection.cursor() as cursor:
            user_columns = {
                column.name
                for column in connection.introspection.get_table_description(cursor, "auth_user")
            }
            profile_columns = {
                column.name
                for column in connection.introspection.get_table_description(cursor, "core_userprofile")
            }
            cursor.execute("SELECT COUNT(*) FROM auth_user")
            user_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM core_feedback")
            feedback_count = cursor.fetchone()[0]

        expected_columns = {
            "id", "password", "last_login", "is_superuser", "username",
            "first_name", "last_name", "email", "is_staff", "is_active", "date_joined",
        }
        if not expected_columns.issubset(user_columns) or "middle_name" in user_columns:
            raise CommandError("Refusing to run: auth_user is not the expected unmodified built-in user table.")
        if "middle_name" not in profile_columns:
            raise CommandError("Refusing to run: core_userprofile has no middle_name column to migrate.")
        if user_count != self.expected_user_count or feedback_count < 1:
            raise CommandError(
                "Refusing to run: expected the original database (528 users and feedback records); "
                f"found {user_count} users and {feedback_count} feedback records."
            )

        recorder = MigrationRecorder(connection)
        if recorder.migration_qs.filter(app="accounts", name="0001_initial").exists():
            self.stdout.write(self.style.WARNING("accounts.0001_initial is already recorded; no change made."))
            return

        recorder.record_applied("accounts", "0001_initial")
        self.stdout.write(
            self.style.SUCCESS(
                "Recorded accounts.0001_initial for eval_system_db. No application data rows were changed."
            )
        )
