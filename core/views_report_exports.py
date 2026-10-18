import re
import zipfile
from datetime import datetime
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Avg
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from .exports.set_detailed_rating import SetDetailedRatingExportError, build_set_detailed_rating_workbook
from .models import CourseOffering, EvaluationReportApproval, Feedback
from .report_docx_exports import build_annex_docx_context, render_annex_docx
from .view_helpers.names import formal_user_full_name
from .view_helpers.roles import access_required
from .views import (
    _admin_actor_college,
    _build_ifer_data,
    _build_individual_faculty_report_pdf_lines,
    _build_individual_faculty_report_styled_pdf,
    _build_excel_xml,
    _build_pdf_from_lines,
    _append_excel_comments,
    _append_excel_sentiment_summary,
    _build_pdf_table_lines,
    _can_access_teacher_panel,
    _development_plan_for_teacher,
    _faculty_report_offerings_qs,
    _faculty_report_teachers_qs,
    _filter_offerings_to_period_term,
    _period_label,
    _is_secretary_role,
    _report_filename,
    _secretary_can_access_report_output,
    _selected_period_from_request,
    _selected_released_report,
)


def _safe_filename(value, fallback="report"):
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", (value or "").strip()).strip("._-")
    return filename or fallback


def _secretary_faculty_export_context(request, teacher_id):
    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        raise SetDetailedRatingExportError("Assign a college to this secretary account before exporting reports.")

    faculty_qs = _faculty_report_teachers_qs(period=period, actor_college=actor_college)
    teacher = get_object_or_404(faculty_qs, id=teacher_id)
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    if not _secretary_can_access_report_output(teacher, period, teaching_user_ids, actor_college=actor_college):
        raise SetDetailedRatingExportError(
            "Report export is available only after sentiment analysis and required dean approvals are complete."
        )
    return period, actor_college, teacher


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_ifer_report_export_pdf(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")
    ifer = _build_ifer_data(request.user, period) if period else {}
    filename_prefix = "evaluation_report"
    try:
        pdf_content = _build_individual_faculty_report_styled_pdf(request.user, period, ifer)
    except Exception:
        # Safety fallback: preserve export availability if styled renderer hits unexpected edge cases.
        lines = _build_individual_faculty_report_pdf_lines(request.user, period, ifer)
        pdf_content = _build_pdf_from_lines(lines)
    response = HttpResponse(pdf_content, content_type="application/pdf")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename(filename_prefix, period, 'pdf')}\""
    )
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_ifer_report_export_docx(request, annex):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    annex = (annex or "").strip().lower()
    if annex not in {"c", "d"}:
        return HttpResponse("Unknown document export.", status=404)

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")

    ifer = _build_ifer_data(request.user, period) if period else {}
    development_plan = _development_plan_for_teacher(request.user, period)
    approval = EvaluationReportApproval.objects.filter(
        teacher=request.user,
        period=period,
        status="approved",
    ).select_related("approved_by").first()
    context = build_annex_docx_context(
        request.user,
        period,
        ifer,
        development_plan=development_plan,
        approval=approval,
    )
    content = render_annex_docx(annex, context)
    response = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    filename_prefix = (
        "individual_faculty_evaluation_report"
        if annex == "c"
        else "faculty_evaluation_and_development_acknowledgment_form"
    )
    response["Content-Disposition"] = f"attachment; filename=\"{_report_filename(filename_prefix, period, 'docx')}\""
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_ifer_report_export_excel(request):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")
    ifer = _build_ifer_data(request.user, period) if period else None
    subtitle = f"Semester/Term: {_period_label(period)}"
    export_rows = []
    if ifer:
        for row in ifer["rows"]:
            offering = row["offering"]
            year_level = (getattr(offering, "year_level", "") or "").strip()
            section = (getattr(offering, "section", "") or "").strip()
            class_section = f"{year_level}{section}" if (year_level or section) else "-"
            export_rows.append(
                [
                    row["seq"],
                    offering.course_code,
                    class_section,
                    row["num_students"],
                    round(row["avg_set_rating"], 2),
                    round(row["weighted_set_score"], 2),
                ]
            )
        export_rows.append(
            [
                "TOTAL",
                "",
                "",
                ifer["total_students"],
                "",
                round(ifer["total_weighted_set_score"], 2),
            ]
        )
        export_rows.append([])
        export_rows.append(["Overall SET Rating", round(ifer["overall_set_rating"], 2)])
        export_rows.append(["SEF Rating", round(ifer["sef_rating"], 2)])
        _append_excel_sentiment_summary(export_rows, ifer.get("sentiment_summary"), title="Sentiment Summary")
        _append_excel_comments(
            export_rows,
            ifer.get("comment_summaries"),
            title="Summarized Comments and Suggestions",
        )

    excel_xml = _build_excel_xml(
        sheet_name="Evaluation Report",
        title="Individual Faculty Evaluation Report",
        subtitle=subtitle,
        headers=[
            "Seq",
            "Course Code",
            "Class Section",
            "Students",
            "Avg SET",
            "Weighted SET",
        ],
        rows=export_rows,
    )
    filename_prefix = "evaluation_report"

    response = HttpResponse(excel_xml, content_type="application/vnd.ms-excel; charset=utf-8")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename(filename_prefix, period, 'xls')}\""
    )
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_subject_report_export_pdf(request, offering_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")

    offering_qs = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=request.user),
        period,
    )
    offering = get_object_or_404(offering_qs, id=offering_id)

    feedbacks = Feedback.objects.filter(
        teacher=request.user,
        evaluator_role="student",
        offering=offering,
        period=period,
    ).order_by("-created_at")

    total_responses = feedbacks.count()
    avg_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
    avg_score = feedbacks.aggregate(avg=Avg("total_questionnaire_score"))["avg"] or 0.0
    positive_count = feedbacks.filter(predicted_label__iexact="positive").count()
    negative_count = feedbacks.filter(predicted_label__iexact="negative").count()

    teacher_name = formal_user_full_name(request.user)
    subject_name = f"{offering.course_code} - {offering.course_name}"
    semester_label = offering.get_semester_display()
    period_label = _period_label(period)

    lines = [
        "Per-Subject Evaluation Report",
        f"Faculty: {teacher_name}",
        f"Subject: {subject_name}",
        f"Semester: {semester_label}",
        f"Period: {period_label}",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "Summary",
        f"Total student responses: {total_responses}",
        f"Average SET rating: {avg_rating:.2f}",
        f"Average questionnaire score: {avg_score:.2f}",
        (
            "Sentiment counts: "
            f"Positive={positive_count}, Negative={negative_count}"
        ),
        "",
    ]

    submission_rows = []
    for idx, fb in enumerate(feedbacks, start=1):
        sentiment = (fb.predicted_label or "-").title()
        submission_rows.append(
            [
                str(idx),
                str(fb.total_questionnaire_score or 0),
                f"{fb.computed_rating:.2f}",
                sentiment,
                fb.created_at.strftime("%Y-%m-%d"),
            ]
        )

    lines.extend(
        _build_pdf_table_lines(
            title="Per-Submission Results",
            subtitle="",
            headers=["#", "Score", "Rating", "Sentiment", "Date"],
            rows=submission_rows,
            column_widths=[4, 10, 10, 14, 14],
        )
    )

    comment_rows = [
        fb.text.strip()
        for fb in feedbacks
        if fb.text and fb.text.strip() and fb.text.strip().lower() != "no additional comments."
    ][:8]
    if comment_rows:
        lines.append("")
        lines.append("Sample Comments")
        for idx, text in enumerate(comment_rows, start=1):
            flattened = " ".join(text.split())
            lines.append(f"{idx}. {flattened[:160]}")

    pdf_content = _build_pdf_from_lines(lines)
    response = HttpResponse(pdf_content, content_type="application/pdf")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('subject_report', period, 'pdf')}\""
    )
    return response


@login_required
@access_required(lambda user: _can_access_teacher_panel(user))
def teacher_subject_report_export_excel(request, offering_id):
    if not _can_access_teacher_panel(request.user):
        return redirect("home")

    period, selected_release, _, _ = _selected_released_report(request, request.user)
    if not period or not selected_release:
        messages.error(
            request,
            "No released evaluation report is available yet. Please wait for the secretary to send it.",
        )
        return redirect("teacher_ifer_report")

    offering_qs = _filter_offerings_to_period_term(
        CourseOffering.objects.filter(teacher=request.user),
        period,
    )
    offering = get_object_or_404(offering_qs, id=offering_id)

    feedbacks = Feedback.objects.filter(
        teacher=request.user,
        evaluator_role="student",
        offering=offering,
        period=period,
    ).order_by("-created_at")

    total_responses = feedbacks.count()
    avg_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
    avg_score = feedbacks.aggregate(avg=Avg("total_questionnaire_score"))["avg"] or 0.0
    positive_count = feedbacks.filter(predicted_label__iexact="positive").count()
    negative_count = feedbacks.filter(predicted_label__iexact="negative").count()

    teacher_name = formal_user_full_name(request.user)
    subject_name = f"{offering.course_code} - {offering.course_name}"
    semester_label = offering.get_semester_display()
    period_label = _period_label(period)

    export_rows = []
    for idx, fb in enumerate(feedbacks, start=1):
        sentiment = (fb.predicted_label or "-").title()
        comment = " ".join((fb.text or "").split())
        export_rows.append(
            [
                idx,
                fb.total_questionnaire_score or 0,
                round(fb.computed_rating or 0, 2),
                sentiment,
                fb.created_at.strftime("%Y-%m-%d"),
                comment[:220],
            ]
        )

    export_rows.extend(
        [
            [],
            ["Summary"],
            ["Total student responses", total_responses],
            ["Average SET rating", round(avg_rating, 2)],
            ["Average questionnaire score", round(avg_score, 2)],
            ["Positive sentiment", positive_count],
            ["Negative sentiment", negative_count],
        ]
    )

    subtitle = (
        f"{teacher_name} | {subject_name} | Semester: {semester_label} | Period: {period_label}"
    )
    excel_xml = _build_excel_xml(
        sheet_name="Subject Report",
        title="Per-Subject Evaluation Report",
        subtitle=subtitle,
        headers=["#", "Score", "Rating", "Sentiment", "Date", "Comment"],
        rows=export_rows,
    )

    response = HttpResponse(
        excel_xml,
        content_type="application/vnd.ms-excel; charset=utf-8",
    )
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('subject_report', period, 'xls')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_teacher_subject_set_detailed_rating_export(request, teacher_id, offering_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting subject reports.")
        return redirect("admin_faculty_reports")

    faculty_qs = _faculty_report_teachers_qs(period=period, actor_college=actor_college)
    teacher = get_object_or_404(faculty_qs, id=teacher_id)
    offering_qs = _faculty_report_offerings_qs(period=period, actor_college=actor_college)
    offering = get_object_or_404(offering_qs, id=offering_id, teacher=teacher)

    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    if not _secretary_can_access_report_output(teacher, period, teaching_user_ids, actor_college=actor_college):
        messages.error(
            request,
            "Detailed SET rating export is available only after sentiment analysis and required dean approval.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?period={period.id if period else ''}&teacher={teacher.id}")

    try:
        workbook_bytes = build_set_detailed_rating_workbook(teacher, offering, period)
    except SetDetailedRatingExportError as exc:
        messages.error(request, str(exc))
        return redirect(f"{reverse('admin_faculty_report_detail', args=[teacher.id])}?period={period.id if period else ''}")

    response = HttpResponse(
        workbook_bytes,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('set_detailed_rating', period, 'xlsx')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_set_summary_export(request, teacher_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    try:
        period, actor_college, teacher = _secretary_faculty_export_context(request, teacher_id)
    except SetDetailedRatingExportError as exc:
        messages.error(request, str(exc))
        return redirect("admin_faculty_reports")

    ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else {}
    context = build_annex_docx_context(teacher, period, ifer)
    content = render_annex_docx("set_summary", context)
    response = HttpResponse(
        content,
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('set_summary', period, 'docx')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_report_download_all(request, teacher_id):
    if not _is_secretary_role(request.user):
        return redirect("home")

    try:
        period, actor_college, teacher = _secretary_faculty_export_context(request, teacher_id)
    except SetDetailedRatingExportError as exc:
        messages.error(request, str(exc))
        return redirect("admin_faculty_reports")

    teacher_name = teacher.get_full_name() or teacher.username
    teacher_part = _safe_filename(teacher_name, fallback=f"faculty_{teacher.id}")
    output = BytesIO()

    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else {}
        development_plan = _development_plan_for_teacher(teacher, period)
        approval = EvaluationReportApproval.objects.filter(
            teacher=teacher,
            period=period,
            status="approved",
        ).select_related("approved_by").first()
        annex_context = build_annex_docx_context(
            teacher,
            period,
            ifer,
            development_plan=development_plan,
            approval=approval,
        )
        annex_filenames = {
            "c": "Individual_Faculty_Evaluation_Report.docx",
            "d": "Faculty_Evaluation_and_Development_Acknowledgment_Form.docx",
        }
        for annex in ("c", "d"):
            content = render_annex_docx(annex, annex_context)
            archive.writestr(
                f"{teacher_part}/{annex_filenames[annex]}",
                content,
            )
        set_summary = render_annex_docx("set_summary", annex_context)
        archive.writestr(f"{teacher_part}/SET_Summary.docx", set_summary)

        offerings = (
            _faculty_report_offerings_qs(period=period, actor_college=actor_college)
            .filter(teacher=teacher)
            .select_related("subject", "course")
            .order_by("subject__subject_code", "year_level", "section", "id")
        )
        for offering in offerings:
            try:
                workbook = build_set_detailed_rating_workbook(teacher, offering, period)
            except SetDetailedRatingExportError:
                continue
            subject_part = _safe_filename(
                "_".join(
                    part
                    for part in [
                        getattr(offering, "course_code", "") or f"subject_{offering.id}",
                        getattr(offering, "year_level", ""),
                        getattr(offering, "section", ""),
                    ]
                    if part
                ),
                fallback=f"subject_{offering.id}",
            )
            archive.writestr(f"{teacher_part}/subjects/{subject_part}_SET_Detailed.xlsx", workbook)

    output.seek(0)
    response = HttpResponse(output.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('faculty_report_bundle', period, 'zip')}\""
    )
    return response
