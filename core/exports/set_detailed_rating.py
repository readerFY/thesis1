from copy import copy
from io import BytesIO
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.formula.translate import Translator

from core.models import Feedback
from core.view_helpers.names import formal_user_full_name
from core.view_helpers.questionnaires import QuestionnaireConfigurationError, questionnaire_questions_for_period


TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "report_templates" / "SET_Dynamic_Loop_Template.xlsx"
SHEET_NAME = "SET Report"
TEMPLATE_ROW = 7
FIRST_RATING_ROW = 7
MAX_SET_SCORE = 75
NO_COMMA_DECIMAL_FORMAT = "0.####"
QUESTION_COLUMNS = {
    1: "C",
    2: "D",
    3: "E",
    4: "F",
    5: "G",
    6: "H",
    7: "K",
    8: "L",
    9: "M",
    10: "N",
    11: "O",
    12: "R",
    13: "S",
    14: "T",
    15: "U",
}


class SetDetailedRatingExportError(ValueError):
    pass


def _section_label(offering):
    parts = [getattr(offering, "year_level", ""), getattr(offering, "section", "")]
    return "".join((part or "").strip() for part in parts) or "-"


def _copy_template_row(ws, template_cells, target_row):
    ws.row_dimensions[target_row].height = ws.row_dimensions[TEMPLATE_ROW].height
    for template_cell in template_cells:
        target_cell = ws.cell(row=target_row, column=template_cell.column)
        if template_cell.has_style:
            target_cell._style = copy(template_cell._style)
        if template_cell.number_format:
            target_cell.number_format = template_cell.number_format
        if template_cell.font:
            target_cell.font = copy(template_cell.font)
        if template_cell.fill:
            target_cell.fill = copy(template_cell.fill)
        if template_cell.border:
            target_cell.border = copy(template_cell.border)
        if template_cell.alignment:
            target_cell.alignment = copy(template_cell.alignment)
        if template_cell.protection:
            target_cell.protection = copy(template_cell.protection)

        value = template_cell.value
        if isinstance(value, str) and value.startswith("="):
            target_cell.value = Translator(value, origin=template_cell.coordinate).translate_formula(
                target_cell.coordinate
            )
        else:
            target_cell.value = None


def _copy_cell_style(source_cell, target_cell):
    if source_cell.has_style:
        target_cell._style = copy(source_cell._style)
    if source_cell.number_format:
        target_cell.number_format = source_cell.number_format
    if source_cell.font:
        target_cell.font = copy(source_cell.font)
    if source_cell.fill:
        target_cell.fill = copy(source_cell.fill)
    if source_cell.border:
        target_cell.border = copy(source_cell.border)
    if source_cell.alignment:
        target_cell.alignment = copy(source_cell.alignment)
    if source_cell.protection:
        target_cell.protection = copy(source_cell.protection)


def _clean_number(value, decimals=4):
    rounded = round(float(value or 0), decimals)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.{decimals}f}".rstrip("0").rstrip(".")


def _write_clean_decimal(cell, value):
    cell.value = _clean_number(value)
    cell.number_format = NO_COMMA_DECIMAL_FORMAT


def _student_question_orders_for_period(period):
    try:
        questions = questionnaire_questions_for_period(period, "student")
    except QuestionnaireConfigurationError as exc:
        raise SetDetailedRatingExportError(str(exc)) from exc
    question_orders = list(questions.values_list("id", "order"))
    if len(question_orders) != 15:
        raise SetDetailedRatingExportError(
            "The detailed SET rating sheet requires exactly 15 active student SET questions."
        )
    return {question_id: order for question_id, order in question_orders}


def _feedback_rating_rows(teacher, offering, period):
    question_order_by_id = _student_question_orders_for_period(period)
    feedbacks = (
        Feedback.objects.filter(
            teacher=teacher,
            offering=offering,
            period=period,
            evaluator_role="student",
        )
        .prefetch_related("questionnaire_responses__question")
        .order_by("created_at", "id")
    )

    rows = []
    skipped = 0
    for feedback in feedbacks:
        ratings = {}
        for response in feedback.questionnaire_responses.all():
            order = question_order_by_id.get(response.question_id)
            if order:
                ratings[order] = response.rating
        if len(ratings) != 15:
            skipped += 1
            continue
        rows.append([ratings[order] for order in range(1, 16)])

    if not rows:
        raise SetDetailedRatingExportError(
            "No complete item-by-item SET responses are available for this subject and period."
        )
    return rows, skipped


def build_set_detailed_rating_workbook(teacher, offering, period):
    if not TEMPLATE_PATH.exists():
        raise SetDetailedRatingExportError("The detailed SET rating template file is missing.")

    rating_rows, skipped_count = _feedback_rating_rows(teacher, offering, period)
    workbook = load_workbook(TEMPLATE_PATH)
    ws = workbook[SHEET_NAME] if SHEET_NAME in workbook.sheetnames else workbook.active

    for merged_range in list(ws.merged_cells.ranges):
        if merged_range.min_row > TEMPLATE_ROW:
            ws.unmerge_cells(str(merged_range))
    ws.delete_rows(TEMPLATE_ROW + 1, max(ws.max_row - TEMPLATE_ROW, 0))
    template_cells = [copy(cell) for cell in ws[TEMPLATE_ROW]]

    teacher_name = formal_user_full_name(teacher)
    course_code = getattr(offering, "course_code", "") or "-"
    section = _section_label(offering)

    ws["C4"] = course_code
    ws["C5"] = section
    ws["P5"] = len(rating_rows)

    set_ratings = []
    last_rating_row = FIRST_RATING_ROW + len(rating_rows) - 1
    for row_offset, ratings in enumerate(rating_rows):
        row_number = FIRST_RATING_ROW + row_offset
        _copy_template_row(ws, template_cells, row_number)
        ws.cell(row=row_number, column=1).value = row_offset + 1
        for question_order, rating in enumerate(ratings, start=1):
            ws[f"{QUESTION_COLUMNS[question_order]}{row_number}"] = rating
        total_score = sum(ratings)
        subtotal_a = sum(ratings[:6])
        subtotal_b = sum(ratings[6:11])
        subtotal_c = sum(ratings[11:])
        set_rating = (total_score / MAX_SET_SCORE) * 100
        set_ratings.append(set_rating)
        ws[f"I{row_number}"] = subtotal_a
        ws[f"P{row_number}"] = subtotal_b
        ws[f"V{row_number}"] = subtotal_c
        ws[f"X{row_number}"] = total_score
        _write_clean_decimal(ws[f"Y{row_number}"], set_rating)

    total_score = sum(set_ratings)
    average_set_rating = total_score / len(set_ratings)
    total_row = last_rating_row + 1

    ws.merge_cells(start_row=total_row, start_column=18, end_row=total_row, end_column=24)
    _copy_cell_style(ws["R7"], ws.cell(row=total_row, column=18))
    _copy_cell_style(ws["Y7"], ws.cell(row=total_row, column=25))
    ws.cell(row=total_row, column=18).value = "TOTAL SCORE"
    _write_clean_decimal(ws.cell(row=total_row, column=25), total_score)
    _write_clean_decimal(ws["X6"], average_set_rating)

    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.freeze_panes = "B8"

    metadata_sheet = workbook["Integration Guide"] if "Integration Guide" in workbook.sheetnames else None
    if metadata_sheet:
        metadata_sheet["A27"] = "Generated For"
        metadata_sheet["B27"] = teacher_name
        metadata_sheet["A28"] = "Skipped incomplete test rows"
        metadata_sheet["B28"] = skipped_count

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output.getvalue()
