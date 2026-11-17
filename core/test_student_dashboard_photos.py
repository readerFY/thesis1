from django.contrib.auth import get_user_model

from django.test import TestCase
from django.urls import reverse

from core.models import (
    AcademicSubject,
    CourseOffering,
    EvaluationPeriod,
    StudentEnrollment,
    UserProfile,
    assign_user_role,
)


User = get_user_model()


class StudentDashboardInstructorPhotoTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(username="student-photo-check", password="test-pass")
        assign_user_role(self.student, "student")
        UserProfile.objects.create(
            user=self.student,
            profile_photo="profile_photos/student-photo-check.jpg",
        )
        self.instructor_with_photo = User.objects.create_user(
            username="faculty-photo-check",
            password="test-pass",
            first_name="Faculty",
            last_name="WithPhoto",
        )
        UserProfile.objects.create(
            user=self.instructor_with_photo,
            profile_photo="profile_photos/faculty-photo-check.jpg",
        )
        self.instructor_without_photo = User.objects.create_user(
            username="faculty-no-photo-check",
            password="test-pass",
            first_name="Faculty",
            last_name="NoPhoto",
        )
        self.period = EvaluationPeriod.objects.create(name="Photo UI period", is_open=True)

        self.long_subject = AcademicSubject.objects.create(
            subject_code="CS 314",
            subject_title=(
                "Methods of Research with an intentionally long subject title "
                "to verify that the card header wraps without colliding with the instructor photo"
            ),
        )
        self.offering_with_photo = CourseOffering.objects.create(
            teacher=self.instructor_with_photo,
            subject=self.long_subject,
        )
        self.offering_without_photo = CourseOffering.objects.create(
            teacher=self.instructor_without_photo,
            subject=AcademicSubject.objects.create(
                subject_code="CS 315",
                subject_title="Software Engineering",
            ),
        )
        StudentEnrollment.objects.create(
            student=self.student,
            offering=self.offering_with_photo,
            period=self.period,
        )
        StudentEnrollment.objects.create(
            student=self.student,
            offering=self.offering_without_photo,
            period=self.period,
        )
        self.client.force_login(self.student)

    def test_pending_cards_show_assigned_instructor_photo_and_fallback_for_missing_photo(self):
        response = self.client.get(reverse("student_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/media/profile_photos/faculty-photo-check.jpg")
        self.assertContains(response, "Photo of Faculty WithPhoto")
        self.assertContains(response, "Faculty NoPhoto")
        self.assertContains(response, 'class="instructor-avatar-fallback" aria-hidden="true"')
        self.assertContains(response, "Start Evaluation")
        self.assertNotContains(response, "Photo of student-photo-check")

    def test_photo_failure_has_a_fallback_and_long_subject_is_wrappable_on_mobile(self):
        response = self.client.get(reverse("student_dashboard"))

        self.assertContains(response, "data-avatar-fallback hidden")
        self.assertContains(response, 'photo.addEventListener("error", showFallback')
        self.assertContains(response, "object-fit: cover")
        self.assertContains(response, "object-position: center")
        self.assertContains(response, "@media (max-width: 575.98px)")
        self.assertContains(response, "intentionally long subject title")
