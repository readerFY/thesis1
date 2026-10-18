import copy
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from django.conf import settings
from django.utils import timezone

from .view_helpers.names import formal_user_full_name


WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
ET.register_namespace("w", WORD_NS)

TEMPLATE_DIR = Path(settings.BASE_DIR) / "core" / "report_templates"
ANNEX_TEMPLATES = {
    "c": TEMPLATE_DIR / "annexC.docx",
    "d": TEMPLATE_DIR / "annexD.docx",
    "set_summary": TEMPLATE_DIR / "set_summary.docx",
}


def _text_nodes(element):
    return list(element.iter(f"{{{WORD_NS}}}t"))


def _combined_text(element):
    return "".join(node.text or "" for node in _text_nodes(element))


def _resolve_value(context, expression):
    value = context
    for part in expression.strip().split("."):
        part = part.strip()
        if isinstance(value, dict):
            value = value.get(part, "")
        else:
            value = getattr(value, part, "")
        if value is None:
            return ""
    return value


def _replace_placeholders(text, context):
    def repl(match):
        value = _resolve_value(context, match.group(1))
        return str(value if value is not None else "")

    return re.sub(r"\{\{\s*([^{}]+?)\s*\}\}", repl, text)


def _render_text_in_element(element, context):
    for paragraph in element.iter(f"{{{WORD_NS}}}p"):
        nodes = _text_nodes(paragraph)
        if not nodes:
            continue
        original = "".join(node.text or "" for node in nodes)
        if "{{" not in original and "{%" not in original:
            continue
        rendered = _replace_placeholders(original, context)
        nodes[0].text = rendered
        for node in nodes[1:]:
            node.text = ""


def _render_docx_loops(root, context):
    loop_pattern = re.compile(r"\{%tr\s+for\s+(\w+)\s+in\s+(\w+)\s+%\}")
    end_marker = "{%tr endfor %}"

    for parent in list(root.iter()):
        children = list(parent)
        idx = 0
        while idx < len(children):
            child = children[idx]
            if child.tag != f"{{{WORD_NS}}}tr":
                idx += 1
                continue

            child_text = _combined_text(child)
            match = loop_pattern.search(child_text)
            if not match:
                idx += 1
                continue

            loop_var, list_name = match.groups()
            end_idx = None
            for probe_idx in range(idx + 1, len(children)):
                probe = children[probe_idx]
                if probe.tag == f"{{{WORD_NS}}}tr" and end_marker in _combined_text(probe):
                    end_idx = probe_idx
                    break
            if end_idx is None:
                idx += 1
                continue

            template_rows = children[idx + 1 : end_idx]
            rendered_rows = []
            for item in context.get(list_name, []):
                loop_context = {**context, loop_var: item}
                for template_row in template_rows:
                    new_row = copy.deepcopy(template_row)
                    _render_text_in_element(new_row, loop_context)
                    rendered_rows.append(new_row)

            parent.remove(children[idx])
            for stale in template_rows:
                parent.remove(stale)
            parent.remove(children[end_idx])

            insert_at = idx
            for new_row in rendered_rows:
                parent.insert(insert_at, new_row)
                insert_at += 1

            children = list(parent)
            idx = insert_at


def _format_number(value, decimals=2, use_grouping=False, trim=False):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    text = f"{number:,.{decimals}f}" if use_grouping else f"{number:.{decimals}f}"
    if trim:
        text = text.rstrip("0").rstrip(".")
    return text


def _period_label(period):
    if not period:
        return "N/A"
    semester = period.get_semester_display() if hasattr(period, "get_semester_display") else str(period.semester_ref or "")
    academic_year = (getattr(period, "academic_year", "") or "").strip()
    return f"{semester} / {academic_year}" if academic_year else semester


def _profile_value(profile, attr):
    value = getattr(profile, attr, None)
    return str(value).strip() if value else ""


def _comment_rows(comment_groups):
    rows = []
    seq = 1
    for group in comment_groups or []:
        for comment in group.get("comments") or []:
            rows.append({"seq": seq, "text": comment})
            seq += 1
    return rows


def _sentiment_context(prefix, sentiment):
    sentiment = sentiment or {}
    return {
        f"{prefix}_total": int(sentiment.get("total") or 0),
        f"{prefix}_neg": int(sentiment.get("negative") or 0),
        f"{prefix}_pos": int(sentiment.get("positive") or 0),
        f"{prefix}_rate": f"{float(sentiment.get('positive_rate') or 0.0):.2f}%",
    }


def build_annex_docx_context(teacher, period, ifer, development_plan=None, approval=None):
    ifer = ifer or {}
    profile = getattr(teacher, "userprofile", None)
    teacher_name = formal_user_full_name(teacher)
    department_name = _profile_value(profile, "department")
    college_name = _profile_value(profile, "college")
    department_college = " / ".join(part for part in [department_name, college_name] if part) or "N/A"
    faculty_rank = profile.get_faculty_rank_display() if profile and getattr(profile, "faculty_rank", "") else "N/A"
    course = _profile_value(profile, "course") or "N/A"

    class_ratings = []
    for row in ifer.get("rows") or []:
        offering = row.get("offering")
        year_level = (getattr(offering, "year_level", "") or "").strip()
        section = (getattr(offering, "section", "") or "").strip()
        class_ratings.append(
            {
                "seq": row.get("seq", ""),
                "course_code": getattr(offering, "course_code", ""),
                "year_section": f"{year_level}{section}" if (year_level or section) else "-",
                "student_count": int(row.get("num_students") or 0),
                "average_set": _format_number(row.get("avg_set_rating"), trim=True),
                "weighted_score": _format_number(row.get("weighted_set_score"), trim=True),
            }
        )

    student_summary_comments = [
        {"seq": index, "text": comment}
        for index, comment in enumerate(ifer.get("student_comment_summaries") or [], start=1)
    ]
    supervisor_summary_comments = [
        {"seq": index, "text": comment}
        for index, comment in enumerate(ifer.get("supervisor_comment_summaries") or [], start=1)
    ]
    student_comments = student_summary_comments
    if not student_comments:
        student_comments = [{"seq": index, "text": comment} for index, comment in enumerate(ifer.get("student_comments") or [], start=1)]
    supervisor_comments = supervisor_summary_comments
    if not supervisor_comments:
        supervisor_comments = [
            {"seq": index, "text": comment}
            for index, comment in enumerate(ifer.get("supervisor_comments") or [], start=1)
        ]

    set_rating = float(ifer.get("overall_set_rating") or 0.0)
    sef_rating = float(ifer.get("sef_rating") or 0.0)
    final_rating = (set_rating + sef_rating) / 2.0 if (set_rating or sef_rating) else 0.0
    sentiment = ifer.get("sentiment_summary") or {}
    chairperson_name = ""
    plan_submitted_date = ""
    if development_plan:
        chairperson = getattr(development_plan, "chairperson", None)
        if chairperson:
            chairperson_name = formal_user_full_name(chairperson)
        if development_plan.submitted_at:
            plan_submitted_date = timezone.localtime(development_plan.submitted_at).strftime("%B %d, %Y")

    dean_name = ""
    approval_date = ""
    if approval and approval.approved_by:
        dean_name = formal_user_full_name(approval.approved_by)
    if approval and approval.approved_at:
        approval_date = timezone.localtime(approval.approved_at).strftime("%B %d, %Y")

    context = {
        "faculty_name": teacher_name,
        "faculty_id": getattr(profile, "faculty_id", "") if profile else "",
        "department_college": department_college,
        "department": department_name or "N/A",
        "college": college_name or "N/A",
        "course": course,
        "faculty_rank": faculty_rank,
        "semester_academic_year": _period_label(period),
        "academic_year": (getattr(period, "academic_year", "") or "").strip() if period else "",
        "semester": period.get_semester_display() if period else "",
        "class_ratings": class_ratings,
        "total_classes": len(class_ratings),
        "total_students": int(ifer.get("total_students") or 0),
        "total_weighted_score": _format_number(
            ifer.get("total_weighted_set_score"),
            trim=True,
        ),
        "overall_set_rating": _format_number(set_rating),
        "sef_rating": _format_number(sef_rating),
        "final_rating": _format_number(final_rating),
        "final_rating_description": "",
        "student_comments": student_comments,
        "supervisor_comments": supervisor_comments,
        "chairperson_name": chairperson_name,
        "dean_name": dean_name,
        "approval_date": approval_date,
        "generated_date": timezone.localdate().strftime("%B %d, %Y"),
        "areas_for_improvement": getattr(development_plan, "areas_for_improvement", "") if development_plan else "",
        "development_activities": getattr(development_plan, "development_activities", "") if development_plan else "",
        "action_plan": getattr(development_plan, "action_plan", "") if development_plan else "",
        "plan_submitted_date": plan_submitted_date,
    }

    context.update(_sentiment_context("stu", sentiment.get("student")))
    context.update(_sentiment_context("sup", sentiment.get("supervisor")))
    context.update(_sentiment_context("all", sentiment.get("overall")))
    context.update(
        {
            "student_sentiment_total": context["stu_total"],
            "student_negative_total": context["stu_neg"],
            "student_positive_total": context["stu_pos"],
            "student_positivity_rate": context["stu_rate"],
            "supervisor_sentiment_total": context["sup_total"],
            "supervisor_negative_total": context["sup_neg"],
            "supervisor_positive_total": context["sup_pos"],
            "supervisor_positivity_rate": context["sup_rate"],
            "overall_sentiment_total": context["all_total"],
            "overall_negative_total": context["all_neg"],
            "overall_positive_total": context["all_pos"],
            "overall_positivity_rate": context["all_rate"],
            "stu_pus": context["stu_pos"],
            "sup _total": context["sup_total"],
        }
    )
    return context


def render_annex_docx(annex, context):
    template_path = ANNEX_TEMPLATES[annex.lower()]
    output = io.BytesIO()
    with zipfile.ZipFile(template_path, "r") as source, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "word/document.xml":
                root = ET.fromstring(data)
                _render_docx_loops(root, context)
                _render_text_in_element(root, context)
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            target.writestr(item, data)
    return output.getvalue()
