from django.contrib import admin
from .models import (
    AcademicYear,
    AcademicCollege,
    AcademicCourse,
    AcademicDepartment,
    AcademicSubject,
    EvaluationPeriod,
    EvaluationReportApproval,
    Invite,
    QuestionnaireQuestion,
    QuestionnaireResponse,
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
    list_filter = ("semester", "is_open")
    search_fields = ("name", "academic_year")

admin.site.register(Invite)
admin.site.register(UserProfile)
admin.site.register(QuestionnaireQuestion)
admin.site.register(QuestionnaireResponse)
admin.site.register(AcademicCollege)
admin.site.register(AcademicDepartment)
admin.site.register(AcademicCourse)
admin.site.register(AcademicSubject)
admin.site.register(AcademicYear)
admin.site.register(Semester)
admin.site.register(EvaluationReportApproval)
