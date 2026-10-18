from django.contrib import admin
from .view_helpers.roles import is_superadmin_role
from .models import (
    AcademicYear,
    AcademicCurriculum,
    AcademicCollege,
    AcademicCourse,
    AcademicDepartment,
    AcademicSubject,
    EvaluationPeriod,
    EvaluationPeriodCurriculum,
    EvaluationPeriodQuestionnaire,
    EvaluationReportApproval,
    QuestionnaireQuestion,
    QuestionnaireResponse,
    QuestionnaireVersion,
    Semester,
    UserProfile,
)


@admin.register(EvaluationPeriod)
class EvaluationPeriodAdmin(admin.ModelAdmin):
    # Opening a period must use the validated application workflow.
    readonly_fields = ("is_open",)
    list_display = (
        "name",
        "semester",
        "academic_year",
        "start_date",
        "end_date",
        "is_open",
    )
    list_filter = ("semester_ref", "academic_year_ref", "is_open")
    search_fields = ("name", "academic_year_ref__ay_name", "semester_ref__semester_name")

admin.site.register(UserProfile)


@admin.register(QuestionnaireQuestion, QuestionnaireResponse, QuestionnaireVersion, EvaluationPeriodQuestionnaire)
class SuperadminQuestionnaireAdmin(admin.ModelAdmin):
    """Keep the Django admin from bypassing questionnaire ownership."""

    def has_module_permission(self, request):
        return is_superadmin_role(request.user) and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return is_superadmin_role(request.user) and super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        if self.model is EvaluationPeriodQuestionnaire:
            return False
        return is_superadmin_role(request.user) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        if self.model is EvaluationPeriodQuestionnaire:
            return False
        return is_superadmin_role(request.user) and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if self.model is EvaluationPeriodQuestionnaire:
            return False
        return is_superadmin_role(request.user) and super().has_delete_permission(request, obj)


admin.site.register(AcademicCollege)
admin.site.register(AcademicDepartment)
admin.site.register(AcademicCourse)
admin.site.register(AcademicCurriculum)
admin.site.register(AcademicSubject)
admin.site.register(AcademicYear)
admin.site.register(Semester)
admin.site.register(EvaluationPeriodCurriculum)
admin.site.register(EvaluationReportApproval)
