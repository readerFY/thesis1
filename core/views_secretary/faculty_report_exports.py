from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Avg
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from core.models import EvaluationReportApproval, Feedback
from core.report_docx_exports import build_annex_docx_context, render_annex_docx
from core.view_helpers.reports import (
    append_excel_sentiment_summary as _append_excel_sentiment_summary,
    build_pdf_table_lines as _build_pdf_table_lines,
    report_filename as _report_filename,
)
from core.view_helpers.roles import access_required
from core.view_helpers.roles import is_secretary_role as _is_secretary_role


def _admin_actor_college(*args, **kwargs):
    from core.views import _admin_actor_college as helper

    return helper(*args, **kwargs)


def _append_excel_comments(*args, **kwargs):
    from core.views import _append_excel_comments as helper

    return helper(*args, **kwargs)


def _build_excel_xml(*args, **kwargs):
    from core.views import _build_excel_xml as helper

    return helper(*args, **kwargs)


def _build_faculty_report_rows(*args, **kwargs):
    from core.views import _build_faculty_report_rows as helper

    return helper(*args, **kwargs)


def _build_ifer_data(*args, **kwargs):
    from core.views import _build_ifer_data as helper

    return helper(*args, **kwargs)


def _build_individual_faculty_report_pdf_lines(*args, **kwargs):
    from core.views import _build_individual_faculty_report_pdf_lines as helper

    return helper(*args, **kwargs)


def _build_individual_faculty_report_styled_pdf(*args, **kwargs):
    from core.views import _build_individual_faculty_report_styled_pdf as helper

    return helper(*args, **kwargs)


def _build_pdf_from_lines(*args, **kwargs):
    from core.views import _build_pdf_from_lines as helper

    return helper(*args, **kwargs)


def _development_plan_for_teacher(*args, **kwargs):
    from core.views import _development_plan_for_teacher as helper

    return helper(*args, **kwargs)


def _faculty_report_offerings_qs(*args, **kwargs):
    from core.views import _faculty_report_offerings_qs as helper

    return helper(*args, **kwargs)


def _faculty_report_teachers_qs(*args, **kwargs):
    from core.views import _faculty_report_teachers_qs as helper

    return helper(*args, **kwargs)


def _filter_faculty_report_rows_for_export(*args, **kwargs):
    from core.views import _filter_faculty_report_rows_for_export as helper

    return helper(*args, **kwargs)


def _period_label(*args, **kwargs):
    from core.views import _period_label as helper

    return helper(*args, **kwargs)


def _secretary_can_access_report_output(*args, **kwargs):
    from core.views import _secretary_can_access_report_output as helper

    return helper(*args, **kwargs)


def _selected_period_from_request(*args, **kwargs):
    from core.views import _selected_period_from_request as helper

    return helper(*args, **kwargs)


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_reports_export_pdf(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting faculty reports.")
        return redirect("admin_faculty_reports")
    rows = _build_faculty_report_rows(period, actor_college=actor_college)
    rows, export_error = _filter_faculty_report_rows_for_export(request, rows)
    if export_error:
        messages.error(request, export_error)
        return redirect("admin_faculty_reports")
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    if any(
        not _secretary_can_access_report_output(row["teacher"], period, teaching_user_ids, actor_college=actor_college)
        for row in rows
    ):
        messages.error(
            request,
            "Report export is available only after sentiment analysis and required dean approvals are complete.",
        )
        return redirect("admin_faculty_reports")
    if (request.GET.get("teacher") or "").strip() and len(rows) == 1:
        teacher = rows[0]["teacher"]
        ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else {}
        try:
            pdf_content = _build_individual_faculty_report_styled_pdf(teacher, period, ifer)
        except Exception:
            lines = _build_individual_faculty_report_pdf_lines(teacher, period, ifer)
            pdf_content = _build_pdf_from_lines(lines)
        response = HttpResponse(pdf_content, content_type="application/pdf")
        response["Content-Disposition"] = (
            f"attachment; filename=\"{_report_filename('evaluation_report', period, 'pdf')}\""
        )
        return response

    subtitle = f"Period: {_period_label(period)}" if period else "Period: N/A"

    export_rows = []
    for row in rows:
        teacher_name = row["teacher"].get_full_name() or row["teacher"].username
        export_rows.append(
            [
                teacher_name,
                f"{row['overall_set_rating']:.2f}",
                f"{row['sef_rating']:.2f}",
                str(row["total_students"]),
            ]
        )

    lines = _build_pdf_table_lines(
        title="Faculty Evaluation Report (FER)",
        subtitle=subtitle,
        headers=["Faculty", "SET Rating", "SEF Rating", "SET Respondents"],
        rows=export_rows,
        column_widths=[32, 12, 12, 16],
    )
    pdf_content = _build_pdf_from_lines(lines)

    response = HttpResponse(pdf_content, content_type="application/pdf")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('faculty_report', period, 'pdf')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_reports_export_docx(request, annex):
    if not _is_secretary_role(request.user):
        return redirect("home")

    annex = (annex or "").strip().lower()
    if annex not in {"c", "d"}:
        return HttpResponse("Unknown document export.", status=404)

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting faculty reports.")
        return redirect("admin_faculty_reports")
    rows = _build_faculty_report_rows(period, actor_college=actor_college)
    rows, export_error = _filter_faculty_report_rows_for_export(request, rows)
    if export_error:
        messages.error(request, export_error)
        return redirect("admin_faculty_reports")
    if not (request.GET.get("teacher") or "").strip() or len(rows) != 1:
        messages.error(
            request,
            "Please select one faculty member before exporting an evaluation report document.",
        )
        return redirect("admin_faculty_reports")

    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    teacher = rows[0]["teacher"]
    if not _secretary_can_access_report_output(teacher, period, teaching_user_ids, actor_college=actor_college):
        messages.error(
            request,
            "Report export is available only after sentiment analysis and required dean approvals are complete.",
        )
        return redirect("admin_faculty_reports")

    ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else {}
    development_plan = _development_plan_for_teacher(teacher, period)
    approval = EvaluationReportApproval.objects.filter(
        teacher=teacher,
        period=period,
        status="approved",
    ).select_related("approved_by").first()
    context = build_annex_docx_context(
        teacher,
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
@access_required(lambda user: _is_secretary_role(user))
def admin_faculty_reports_export_excel(request):
    if not _is_secretary_role(request.user):
        return redirect("home")

    period = _selected_period_from_request(request)
    actor_college = _admin_actor_college(request.user)
    if actor_college is None:
        messages.error(request, "Assign a college to this secretary account before exporting faculty reports.")
        return redirect("admin_faculty_reports")
    rows = _build_faculty_report_rows(period, actor_college=actor_college)
    rows, export_error = _filter_faculty_report_rows_for_export(request, rows)
    if export_error:
        messages.error(request, export_error)
        return redirect("admin_faculty_reports")
    teaching_user_ids = set(
        _faculty_report_offerings_qs(period=period, actor_college=actor_college).values_list(
            "teacher_id",
            flat=True,
        )
    )
    if any(
        not _secretary_can_access_report_output(row["teacher"], period, teaching_user_ids, actor_college=actor_college)
        for row in rows
    ):
        messages.error(
            request,
            "Report export is available only after sentiment analysis and required dean approvals are complete.",
        )
        return redirect("admin_faculty_reports")
    if (request.GET.get("teacher") or "").strip() and len(rows) == 1:
        teacher = rows[0]["teacher"]
        ifer = _build_ifer_data(teacher, period, actor_college=actor_college) if period else None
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
        response = HttpResponse(excel_xml, content_type="application/vnd.ms-excel; charset=utf-8")
        response["Content-Disposition"] = (
            f"attachment; filename=\"{_report_filename('evaluation_report', period, 'xls')}\""
        )
        return response

    subtitle = f"Period: {_period_label(period)}" if period else "Period: N/A"

    export_rows = []
    for row in rows:
        teacher_name = row["teacher"].get_full_name() or row["teacher"].username
        export_rows.append(
            [
                teacher_name,
                round(row["overall_set_rating"], 2),
                round(row["sef_rating"], 2),
                row["total_students"],
            ]
        )

    excel_xml = _build_excel_xml(
        sheet_name="FER Report",
        title="Faculty Evaluation Report (FER)",
        subtitle=subtitle,
        headers=["Faculty", "SET Rating", "SEF Rating", "SET Respondents"],
        rows=export_rows,
    )

    response = HttpResponse(excel_xml, content_type="application/vnd.ms-excel; charset=utf-8")
    response["Content-Disposition"] = (
        f"attachment; filename=\"{_report_filename('faculty_report', period, 'xls')}\""
    )
    return response


@login_required
@access_required(lambda user: _is_secretary_role(user))
def admin_teacher_subject_report_export_pdf(request, teacher_id, offering_id):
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
            "Subject report export is available only after sentiment analysis and required dean approval.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?period={period.id if period else ''}&teacher={teacher.id}")

    feedbacks = Feedback.objects.filter(
        teacher=teacher,
        evaluator_role="student",
        offering=offering,
    ).order_by("-created_at")
    if period:
        feedbacks = feedbacks.filter(period=period)

    total_responses = feedbacks.count()
    avg_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
    avg_score = feedbacks.aggregate(avg=Avg("total_questionnaire_score"))["avg"] or 0.0
    positive_count = feedbacks.filter(predicted_label__iexact="positive").count()
    negative_count = feedbacks.filter(predicted_label__iexact="negative").count()

    teacher_name = teacher.get_full_name() or teacher.username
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
@access_required(lambda user: _is_secretary_role(user))
def admin_teacher_subject_report_export_excel(request, teacher_id, offering_id):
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
            "Subject report export is available only after sentiment analysis and required dean approval.",
        )
        return redirect(f"{reverse('admin_faculty_reports')}?period={period.id if period else ''}&teacher={teacher.id}")

    feedbacks = Feedback.objects.filter(
        teacher=teacher,
        evaluator_role="student",
        offering=offering,
    ).order_by("-created_at")
    if period:
        feedbacks = feedbacks.filter(period=period)

    total_responses = feedbacks.count()
    avg_rating = feedbacks.aggregate(avg=Avg("computed_rating"))["avg"] or 0.0
    avg_score = feedbacks.aggregate(avg=Avg("total_questionnaire_score"))["avg"] or 0.0
    positive_count = feedbacks.filter(predicted_label__iexact="positive").count()
    negative_count = feedbacks.filter(predicted_label__iexact="negative").count()
    other_count = max(total_responses - positive_count - negative_count, 0)

    teacher_name = teacher.get_full_name() or teacher.username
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
