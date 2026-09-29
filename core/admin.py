from django.contrib import admin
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
admin.site.register(QuestionnaireQuestion)
admin.site.register(QuestionnaireResponse)
admin.site.register(QuestionnaireVersion)
admin.site.register(EvaluationPeriodQuestionnaire)
admin.site.register(AcademicCollege)
admin.site.register(AcademicDepartment)
admin.site.register(AcademicCourse)
admin.site.register(AcademicCurriculum)
admin.site.register(AcademicSubject)
admin.site.register(AcademicYear)
admin.site.register(Semester)
admin.site.register(EvaluationPeriodCurriculum)
admin.site.register(EvaluationReportApproval)
