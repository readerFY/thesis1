import re
from collections import Counter


_THEMES = (
    (
        "Clarity of explanations",
        ("clear", "clarity", "explain", "explanation", "understand", "understandable"),
    ),
    (
        "Approachability and support",
        ("approachable", "kind", "patient", "helpful", "support", "considerate", "friendly"),
    ),
    (
        "Class organization",
        ("organized", "prepared", "structure", "schedule", "lesson plan", "instruction"),
    ),
    (
        "Student engagement",
        ("engage", "interactive", "participation", "discussion", "activity", "activities"),
    ),
    (
        "Use of examples",
        ("example", "examples", "demonstration", "practical", "application"),
    ),
    (
        "Lesson pacing",
        ("pace", "pacing", "fast", "slow", "rushed", "time"),
    ),
    (
        "Feedback and assessment",
        ("feedback", "quiz", "exam", "assessment", "grade", "grading", "requirement"),
    ),
    (
        "Communication",
        ("communicate", "communication", "announcement", "instruction", "reminder"),
    ),
)


def _clean_text(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _normalize_sentiment(value):
    label = _clean_text(value).lower()
    if label in {"positive", "negative"}:
        return label
    return "other"


def _keyword_in_text(text, keyword):
    keyword = _clean_text(keyword).lower()
    if not keyword:
        return False
    if " " in keyword:
        return re.search(rf"\b{re.escape(keyword)}\b", text) is not None
    return re.search(rf"\b{re.escape(keyword)}(?:s|es|ed|ing|ation|ations|able)?\b", text) is not None


def _theme_counts(comments):
    positive_counts = Counter()
    negative_counts = Counter()
    all_counts = Counter()

    for comment in comments:
        text = _clean_text(comment.get("text")).lower()
        sentiment = _normalize_sentiment(comment.get("sentiment"))
        if not text:
            continue

        for theme, keywords in _THEMES:
            if any(_keyword_in_text(text, keyword) for keyword in keywords):
                all_counts[theme] += 1
                if sentiment == "positive":
                    positive_counts[theme] += 1
                elif sentiment == "negative":
                    negative_counts[theme] += 1

    return positive_counts, negative_counts, all_counts


def _top_labels(counter, limit=3):
    return [label for label, _count in counter.most_common(limit)]


def _readable_series(items):
    values = [str(item).strip().lower() for item in items if str(item).strip()]
    if not values:
        return ""
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return " and ".join(values)
    return ", ".join(values[:-1]) + f", and {values[-1]}"


def generate_comment_summary(comments):
    cleaned_comments = []
    sentiment_counts = Counter()
    for comment in comments or []:
        text = _clean_text(comment.get("text") if isinstance(comment, dict) else comment)
        if not text:
            continue
        sentiment = _normalize_sentiment(comment.get("sentiment") if isinstance(comment, dict) else "")
        cleaned_comments.append({"text": text, "sentiment": sentiment})
        sentiment_counts[sentiment] += 1

    total = len(cleaned_comments)
    if not total:
        return {
            "has_summary": False,
            "overview": "",
            "strengths": [],
            "areas_for_improvement": [],
            "suggested_focus": "",
            "basis_note": "",
        }

    positive_themes, negative_themes, all_themes = _theme_counts(cleaned_comments)
    strengths = _top_labels(positive_themes)
    raw_areas_for_improvement = _top_labels(negative_themes, limit=5)
    areas_for_improvement = [
        label for label in raw_areas_for_improvement
        if label not in strengths
    ][:3]

    if not strengths and sentiment_counts["positive"]:
        strengths = ["General positive feedback"]
    if not areas_for_improvement and sentiment_counts["negative"]:
        areas_for_improvement = ["General concerns from submitted comments"]

    if sentiment_counts["positive"] > sentiment_counts["negative"]:
        sentiment_phrase = "mostly positive"
    elif sentiment_counts["negative"] > sentiment_counts["positive"]:
        sentiment_phrase = "mostly concern-focused"
    else:
        sentiment_phrase = "mixed"

    recurring_themes = _top_labels(all_themes, limit=2)
    if recurring_themes:
        overview = (
            f"Based on {total} submitted comment{'s' if total != 1 else ''}, feedback appears "
            f"{sentiment_phrase}. Recurring themes mention {_readable_series(recurring_themes)}."
        )
    else:
        overview = (
            f"Based on {total} submitted comment{'s' if total != 1 else ''}, feedback appears "
            f"{sentiment_phrase}. No repeated keyword theme stood out clearly."
        )

    if areas_for_improvement:
        suggested_focus = f"Prioritize {_readable_series(areas_for_improvement[:2])} while preparing the development plan."
    elif strengths:
        suggested_focus = f"Sustain {_readable_series(strengths[:2])} and continue monitoring future comments."
    else:
        suggested_focus = "Review the raw comments alongside SET and SEF ratings before finalizing the development plan."

    return {
        "has_summary": True,
        "overview": overview,
        "strengths": strengths,
        "areas_for_improvement": areas_for_improvement,
        "suggested_focus": suggested_focus,
        "basis_note": "Based on recurring keywords and existing sentiment labels from submitted comments.",
    }
