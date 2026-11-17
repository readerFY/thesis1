from django.contrib.auth import get_user_model

from django.core.management.base import BaseCommand
from django.db import transaction

from core.models import (
    AcademicCourse,
    AllowedEmail,
    UserProfile,
    assign_user_role,
    primary_role_for_user,
)


User = get_user_model()


class Command(BaseCommand):
    help = "Fill missing reusable test-user details and authorize existing users for User Management."

    def add_arguments(self, parser):
        parser.add_argument(
            "--commit",
            action="store_true",
            help="Apply changes. Without this flag, only prints what would change.",
        )

    def handle(self, *args, **options):
        commit = options["commit"]
        courses = list(
            AcademicCourse.objects.select_related("department", "department__college").order_by(
                "department__college__name",
                "department__name",
                "name",
                "id",
            )
        )
        if not courses:
            self.stderr.write(self.style.ERROR("No academic courses found. Add courses before repairing users."))
            return

        stats = {
            "users_seen": 0,
            "emails_filled": 0,
            "profiles_created": 0,
            "profiles_updated": 0,
            "roles_assigned": 0,
            "allowed_created": 0,
            "allowed_updated": 0,
        }

        existing_student_ids = set(
            UserProfile.objects.exclude(student_id__isnull=True)
            .exclude(student_id="")
            .values_list("student_id", flat=True)
        )
        existing_faculty_ids = set(
            UserProfile.objects.exclude(faculty_id__isnull=True)
            .exclude(faculty_id="")
            .values_list("faculty_id", flat=True)
        )
        existing_emails = {
            (email or "").strip().lower()
            for email in User.objects.exclude(email="").values_list("email", flat=True)
        }

        pending = []
        users = list(User.objects.order_by("id"))
        for index, user in enumerate(users, start=1):
            stats["users_seen"] += 1
            role_name = primary_role_for_user(user)
            course = courses[(index - 1) % len(courses)]
            changes = []

            email = (user.email or "").strip()
            if not email:
                email = self._unique_email(user.username, existing_emails)
                existing_emails.add(email.lower())
                changes.append(("user", "email", email))
                stats["emails_filled"] += 1

            profile = getattr(user, "userprofile", None)
            created_profile = False
            if profile is None:
                profile = UserProfile(user=user)
                created_profile = True
                stats["profiles_created"] += 1

            profile_fields = []
            if role_name == "student":
                if not profile.student_id:
                    student_id = self._unique_code("STU", user.id, existing_student_ids)
                    existing_student_ids.add(student_id)
                    profile.student_id = student_id
                    profile_fields.append("student_id")
                if not profile.course_id:
                    profile.course = course
                    profile.department = course.department
                    profile.college = course.department.college
                    profile_fields.extend(["course", "department", "college"])

            elif role_name in {"teacher", "supervisor"}:
                if not profile.faculty_id:
                    faculty_id = self._unique_code("FAC", user.id, existing_faculty_ids)
                    existing_faculty_ids.add(faculty_id)
                    profile.faculty_id = faculty_id
                    profile_fields.append("faculty_id")
                if not profile.course_id:
                    profile.course = course
                    profile.department = course.department
                    profile.college = course.department.college
                    profile_fields.extend(["course", "department", "college"])
                if not profile.faculty_rank:
                    profile.faculty_rank = "instructor_i"
                    profile_fields.append("faculty_rank")
                if role_name == "supervisor" and not profile.supervisor_type:
                    profile.supervisor_type = "chairperson"
                    profile_fields.append("supervisor_type")

            elif role_name == "admin":
                if not profile.college_id:
                    profile.college = course.department.college
                    profile.department = course.department
                    profile_fields.extend(["college", "department"])

            if profile_fields:
                changes.append(("profile", "fields", sorted(set(profile_fields))))
                stats["profiles_updated"] += 1

            allowed_type = role_name
            if allowed_type not in {choice[0] for choice in AllowedEmail.ROLE_CHOICES}:
                allowed_type = "student"

            allowed = AllowedEmail.objects.filter(email__iexact=email).first()
            if allowed is None:
                changes.append(("allowed_email", "create", allowed_type))
                stats["allowed_created"] += 1
            elif allowed.allowed_type != allowed_type or not allowed.is_registered:
                changes.append(("allowed_email", "update", allowed_type))
                stats["allowed_updated"] += 1

            if changes:
                pending.append((user, email, role_name, profile, created_profile, profile_fields, allowed, allowed_type, changes))

        self.stdout.write(f"Users scanned: {stats['users_seen']}")
        self.stdout.write(f"Users needing changes: {len(pending)}")
        for key, value in stats.items():
            if key != "users_seen":
                self.stdout.write(f"{key}: {value}")

        if not commit:
            self.stdout.write(self.style.WARNING("Dry run only. Re-run with --commit to apply these changes."))
            return

        with transaction.atomic():
            for user, email, role_name, profile, created_profile, profile_fields, allowed, allowed_type, _changes in pending:
                if (user.email or "").strip() != email:
                    user.email = email
                    user.save(update_fields=["email"])

                assign_user_role(
                    user,
                    role_name,
                    supervisor_type=profile.supervisor_type if role_name == "supervisor" else "",
                )

                if created_profile:
                    profile.save()
                elif profile_fields:
                    profile.save(
                        update_fields=[
                            "student_id",
                            "faculty_id",
                            "supervisor_type",
                            "college",
                            "department",
                            "course",
                            "faculty_rank",
                        ]
                    )

                if allowed is None:
                    AllowedEmail.objects.create(
                        email=email,
                        allowed_type=allowed_type,
                        is_registered=True,
                    )
                else:
                    update_fields = []
                    if allowed.allowed_type != allowed_type:
                        allowed.allowed_type = allowed_type
                        update_fields.append("allowed_type")
                    if not allowed.is_registered:
                        allowed.is_registered = True
                        update_fields.append("is_registered")
                    if update_fields:
                        allowed.save(update_fields=update_fields)

        self.stdout.write(self.style.SUCCESS("Existing users repaired and authorized for User Management."))

    def _unique_email(self, username, existing_emails):
        base = "".join(ch.lower() if ch.isalnum() else "." for ch in (username or "user")).strip(".") or "user"
        candidate = f"{base}@bisu.test"
        counter = 1
        while candidate.lower() in existing_emails:
            candidate = f"{base}.{counter}@bisu.test"
            counter += 1
        return candidate

    def _unique_code(self, prefix, user_id, existing_codes):
        candidate = f"{prefix}-{user_id:05d}"
        counter = 1
        while candidate in existing_codes:
            candidate = f"{prefix}-{user_id:05d}-{counter}"
            counter += 1
        return candidate
