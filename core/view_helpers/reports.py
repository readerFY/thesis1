import re
from datetime import datetime

from django.db.models import Avg, Q


ENABLE_ASPECT_EXTRACTION = False

ASPECT_KEYWORDS = {
    "Explanation": [
        "explain",
        "explains",
        "explained",
        "explanation",
        "clarity",
        "clear",
        "understand",
        "understandable",
        "examples",
        "concept",
        "concepts",
    ],
    "Engagement": [
        "engage",
        "engaging",
        "interactive",
        "interaction",
        "participate",
        "participation",
        "discussion",
        "activities",
        "motivating",
        "interest",
    ],
    "Grading": [
        "grade",
        "grading",
        "score",
        "scores",
        "rubric",
        "fair",
        "feedback",
        "assessment",
        "marking",
        "marks",
    ],
    "Pacing": [
        "pace",
        "pacing",
        "fast",
        "slow",
        "rushed",
        "too fast",
        "too slow",
        "time",
        "timing",
        "deadline",
    ],
    "Helpfulness": [
        "helpful",
        "helpfulness",
        "support",
        "approachable",
        "guidance",
        "assist",
        "available",
        "responsive",
        "patient",
        "kind",
    ],
    "Organization": [
        "organized",
        "organization",
        "structure",
        "structured",
        "prepared",
        "planning",
        "syllabus",
        "materials",
        "instructions",
        "arranged",
    ],
}


def analyzed_sentiment_filter():
    return Q(predicted_label__iexact="positive") | Q(predicted_label__iexact="negative")


def report_filename(prefix, period, extension):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    period_part = f"period_{period.id}" if period else "no_period"
    return f"{prefix}_{period_part}_{stamp}.{extension}"


def empty_aspect_summary():
    return {
        "rows": [],
        "top_strengths": [],
        "top_concerns": [],
        "total_comments": 0,
        "categorized_comments": 0,
        "uncategorized_comments": 0,
    }


def extract_comment_aspects(text):
    normalized = " ".join((text or "").lower().split())
    if not normalized:
        return set()

    words = set(re.findall(r"[a-z]+(?:'[a-z]+)?", normalized))
    matched = set()

    for aspect, keywords in ASPECT_KEYWORDS.items():
        for keyword in keywords:
            key = keyword.lower().strip()
            if not key:
                continue
            if " " in key:
                if key in normalized:
                    matched.add(aspect)
                    break
            elif key in words:
                matched.add(aspect)
                break

    return matched


def build_aspect_summary(feedback_qs, top_n=3):
    if not ENABLE_ASPECT_EXTRACTION:
        return empty_aspect_summary()

    counts_by_aspect = {
        aspect: {"aspect": aspect, "total": 0, "positive": 0, "negative": 0}
        for aspect in ASPECT_KEYWORDS
    }
    uncategorized_total = 0
    total_comments = 0
    categorized_comments = 0

    for text, predicted_label in feedback_qs.values_list("text", "predicted_label"):
        normalized_text = (text or "").strip()
        if not normalized_text or normalized_text.lower() == "no additional comments.":
            continue

        total_comments += 1
        sentiment = (predicted_label or "").strip().lower()
        is_positive = sentiment == "positive"
        is_negative = sentiment == "negative"

        matched_aspects = extract_comment_aspects(normalized_text)
        if matched_aspects:
            categorized_comments += 1
            for aspect in matched_aspects:
                row = counts_by_aspect[aspect]
                row["total"] += 1
                if is_positive:
                    row["positive"] += 1
                elif is_negative:
                    row["negative"] += 1
        else:
            uncategorized_total += 1

    rows = [row for row in counts_by_aspect.values() if row["total"] > 0]
    rows.sort(key=lambda row: (-row["total"], row["aspect"]))

    strengths = [row for row in rows if row["positive"] > 0]
    strengths.sort(
        key=lambda row: (-(row["positive"] - row["negative"]), -row["positive"], -row["total"], row["aspect"])
    )

    concerns = [row for row in rows if row["negative"] > 0]
    concerns.sort(
        key=lambda row: (-(row["negative"] - row["positive"]), -row["negative"], -row["total"], row["aspect"])
    )

    return {
        "rows": rows,
        "top_strengths": strengths[:top_n],
        "top_concerns": concerns[:top_n],
        "total_comments": total_comments,
        "categorized_comments": categorized_comments,
        "uncategorized_comments": uncategorized_total,
    }


def fit_pdf_cell(value, width):
    text = "" if value is None else str(value)
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if len(text) > width:
        if width > 3:
            text = text[: width - 3] + "..."
        else:
            text = text[:width]
    return text.ljust(width)


def build_pdf_table_lines(title, subtitle, headers, rows, column_widths):
    lines = [title]
    if subtitle:
        lines.append(subtitle)
    lines.append(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")

    header_line = " | ".join(fit_pdf_cell(h, w) for h, w in zip(headers, column_widths))
    separator = "-+-".join("-" * w for w in column_widths)
    lines.append(header_line)
    lines.append(separator)

    if rows:
        for row in rows:
            lines.append(" | ".join(fit_pdf_cell(value, width) for value, width in zip(row, column_widths)))
    else:
        lines.append("(No rows available)")

    return lines


def build_pdf_compact_table_lines(headers, rows, column_widths):
    header_line = " | ".join(fit_pdf_cell(h, w) for h, w in zip(headers, column_widths))
    separator = "-+-".join("-" * w for w in column_widths)
    lines = [header_line, separator]

    if rows:
        for row in rows:
            lines.append(" | ".join(fit_pdf_cell(value, width) for value, width in zip(row, column_widths)))
    else:
        lines.append("(No rows available)")
    return lines


def append_pdf_aspect_summary(lines, aspect_summary, title="Keyword-Based Aspect Summary"):
    if not ENABLE_ASPECT_EXTRACTION or not aspect_summary:
        return

    lines.extend(
        [
            "",
            title,
            (
                "Comments analyzed: "
                f"{aspect_summary['total_comments']} | "
                f"Aspect-tagged: {aspect_summary['categorized_comments']} | "
                f"No aspect match: {aspect_summary['uncategorized_comments']}"
            ),
            "",
        ]
    )

    rows = [
        [row["aspect"], str(row["positive"]), str(row["negative"]), str(row["total"])]
        for row in aspect_summary["rows"]
    ]
    lines.extend(
        build_pdf_table_lines(
            title="Aspect Counts",
            subtitle="",
            headers=["Aspect", "Positive", "Negative", "Total"],
            rows=rows,
            column_widths=[20, 10, 10, 8],
        )
    )

    if aspect_summary["top_strengths"]:
        strengths = ", ".join(row["aspect"] for row in aspect_summary["top_strengths"])
        lines.append(f"Top strengths: {strengths}")
    if aspect_summary["top_concerns"]:
        concerns = ", ".join(row["aspect"] for row in aspect_summary["top_concerns"])
        lines.append(f"Top concerns: {concerns}")


def append_excel_aspect_summary(rows, aspect_summary, title="Keyword-Based Aspect Summary"):
    if not ENABLE_ASPECT_EXTRACTION or not aspect_summary:
        return

    rows.extend(
        [
            [],
            [title],
            ["Comments analyzed", aspect_summary["total_comments"]],
            ["Aspect-tagged comments", aspect_summary["categorized_comments"]],
            ["No aspect match", aspect_summary["uncategorized_comments"]],
            [],
            ["Aspect", "Positive", "Negative", "Total"],
        ]
    )

    if aspect_summary["rows"]:
        for row in aspect_summary["rows"]:
            rows.append([row["aspect"], row["positive"], row["negative"], row["total"]])
    else:
        rows.append(["No matched aspects", "", "", ""])

    if aspect_summary["top_strengths"]:
        rows.extend([[], ["Top strengths", ", ".join(row["aspect"] for row in aspect_summary["top_strengths"])]])
    if aspect_summary["top_concerns"]:
        rows.extend([["Top concerns", ", ".join(row["aspect"] for row in aspect_summary["top_concerns"])]])


def format_report_numeric(value, decimals=2, use_grouping=False, trim_trailing=False):
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        number = 0.0

    format_pattern = f"{{:,.{decimals}f}}" if use_grouping else f"{{:.{decimals}f}}"
    formatted = format_pattern.format(number)
    if trim_trailing and "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    if formatted in {"-0", "-0.0", "-0.00"}:
        return "0"
    return formatted


def build_set_computation_text(total_weighted_set_score, total_students, set_rating):
    weighted_text = format_report_numeric(
        total_weighted_set_score,
        decimals=2,
        use_grouping=True,
        trim_trailing=True,
    )
    if int(total_students or 0) <= 0:
        return (
            "Computation: Calculate the overall SET Rating by dividing the total Weighted SET Score "
            "by the total numbers of students. Total number of students is 0, so the overall SET "
            "rating is shown as 0.00."
        )
    return (
        "Computation: Calculate the overall SET Rating by dividing the total Weighted SET Score "
        "by the total numbers of students. "
        f"In the example above, the total weighted value is {weighted_text} while the total number of "
        f"students is {int(total_students):,}. Therefore, {weighted_text} \u00f7 {int(total_students):,} = "
        f"{float(set_rating or 0.0):.2f}"
    )


def build_label_value_pdf_line(label, value, width=34):
    return f"{fit_pdf_cell(label, width)} : {value}"


def build_sentiment_summary(feedback_qs):
    labeled_qs = feedback_qs.filter(analyzed_sentiment_filter())
    total = labeled_qs.count()
    positive = labeled_qs.filter(predicted_label__iexact="positive").count()
    negative = labeled_qs.filter(predicted_label__iexact="negative").count()
    other = max(total - positive - negative, 0)
    avg_confidence = float(labeled_qs.aggregate(avg=Avg("confidence")).get("avg") or 0.0)
    positive_rate = (positive / total * 100.0) if total else 0.0
    negative_rate = (negative / total * 100.0) if total else 0.0
    other_rate = (other / total * 100.0) if total else 0.0
    return {
        "total": total,
        "positive": positive,
        "negative": negative,
        "other": other,
        "avg_confidence": avg_confidence,
        "positive_rate": positive_rate,
        "negative_rate": negative_rate,
        "other_rate": other_rate,
    }


def append_excel_sentiment_summary(rows, sentiment_summary, title="Sentiment Summary"):
    if not sentiment_summary:
        return

    student_sentiment = sentiment_summary.get("student") or {}
    supervisor_sentiment = sentiment_summary.get("supervisor") or {}
    overall_sentiment = sentiment_summary.get("overall") or {}
    rows.extend(
        [
            [],
            [title],
            ["Source", "Total", "Positive", "Negative", "Positivity Rate"],
            [
                "Student (SET)",
                int(student_sentiment.get("total") or 0),
                int(student_sentiment.get("positive") or 0),
                int(student_sentiment.get("negative") or 0),
                f"{float(student_sentiment.get('positive_rate') or 0.0):.2f}%",
            ],
            [
                "Supervisor (SEF)",
                int(supervisor_sentiment.get("total") or 0),
                int(supervisor_sentiment.get("positive") or 0),
                int(supervisor_sentiment.get("negative") or 0),
                f"{float(supervisor_sentiment.get('positive_rate') or 0.0):.2f}%",
            ],
            [
                "Overall",
                int(overall_sentiment.get("total") or 0),
                int(overall_sentiment.get("positive") or 0),
                int(overall_sentiment.get("negative") or 0),
                f"{float(overall_sentiment.get('positive_rate') or 0.0):.2f}%",
            ],
            ["Average sentiment confidence", f"{float(overall_sentiment.get('avg_confidence') or 0.0):.2f}"],
        ]
    )
