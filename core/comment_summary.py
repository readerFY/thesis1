import re
import json
from collections import Counter

import httpx
from django.conf import settings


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


def _summary_sentence_for_theme(theme, sentiment, count):
    theme_lower = str(theme or "").strip().lower()
    qualifier = "Several comments" if count >= 3 else "Some feedback"
    if theme == "Clarity of explanations":
        if sentiment == "positive":
            return f"{qualifier} noted that the instructor's explanations were clear and easy to follow."
        return f"{qualifier} suggested improving the clarity of explanations during discussions."
    if theme == "Approachability and support":
        if sentiment == "positive":
            return f"{qualifier} described the instructor as approachable, supportive, and helpful."
        return f"{qualifier} suggested providing more support and approachability during class interactions."
    if theme == "Class organization":
        if sentiment == "positive":
            return f"{qualifier} recognized the instructor's preparation and organization of class activities."
        return f"{qualifier} suggested improving class organization, preparation, or instructions."
    if theme == "Student engagement":
        if sentiment == "positive":
            return f"{qualifier} appreciated interactive activities and opportunities for participation."
        return f"{qualifier} suggested using more engaging activities and class participation."
    if theme == "Use of examples":
        if sentiment == "positive":
            return f"{qualifier} appreciated the use of examples and practical applications."
        return f"{qualifier} suggested adding more examples or practical applications."
    if theme == "Lesson pacing":
        if sentiment == "positive":
            return f"{qualifier} indicated that the pacing of lessons was manageable."
        return f"{qualifier} suggested adjusting lesson pacing so discussions do not feel rushed or too slow."
    if theme == "Feedback and assessment":
        if sentiment == "positive":
            return f"{qualifier} appreciated the instructor's feedback, assessments, or grading practices."
        return f"{qualifier} suggested improving feedback, assessments, or clarity of requirements."
    if theme == "Communication":
        if sentiment == "positive":
            return f"{qualifier} noted effective communication of instructions and reminders."
        return f"{qualifier} suggested clearer communication of instructions, reminders, or announcements."
    if sentiment == "positive":
        return f"{qualifier} expressed positive feedback related to {theme_lower}."
    if sentiment == "negative":
        return f"{qualifier} raised concerns related to {theme_lower}."
    return f"{qualifier} mentioned {theme_lower} in the evaluation comments."


def summarize_comments_locally(comments, limit=5):
    cleaned_comments = []
    sentiment_counts = Counter()
    for comment in comments or []:
        text = _clean_text(comment.get("text") if isinstance(comment, dict) else comment)
        if not text:
            continue
        sentiment = _normalize_sentiment(comment.get("sentiment") if isinstance(comment, dict) else "")
        cleaned_comments.append({"text": text, "sentiment": sentiment})
        sentiment_counts[sentiment] += 1

    if not cleaned_comments:
        return []

    positive_themes, negative_themes, all_themes = _theme_counts(cleaned_comments)
    summaries = []
    used_theme_sentiments = set()

    positive_items = positive_themes.most_common(limit)
    negative_items = negative_themes.most_common(limit)
    max_paired = max(len(positive_items), len(negative_items))
    for index in range(max_paired):
        if index < len(positive_items) and len(summaries) < limit:
            theme, count = positive_items[index]
            if (theme, "positive") not in used_theme_sentiments:
                summaries.append(_summary_sentence_for_theme(theme, "positive", count))
                used_theme_sentiments.add((theme, "positive"))
        if index < len(negative_items) and len(summaries) < limit:
            theme, count = negative_items[index]
            if (theme, "negative") not in used_theme_sentiments:
                summaries.append(_summary_sentence_for_theme(theme, "negative", count))
                used_theme_sentiments.add((theme, "negative"))
        if len(summaries) >= limit:
            return summaries

    if not summaries:
        if sentiment_counts["positive"] > sentiment_counts["negative"]:
            summaries.append("The submitted comments were generally positive and reflected satisfaction with the instructor's teaching.")
        elif sentiment_counts["negative"] > sentiment_counts["positive"]:
            summaries.append("The submitted comments raised concerns that may be considered when preparing improvement plans.")
        else:
            summaries.append("The submitted comments reflected a mix of positive feedback and suggestions for improvement.")

    for theme, count in all_themes.most_common(limit):
        if len(summaries) >= limit:
            break
        if any(used_theme == theme for used_theme, _sentiment in used_theme_sentiments):
            continue
        summaries.append(_summary_sentence_for_theme(theme, "other", count))
        used_theme_sentiments.add((theme, "other"))
    return summaries[:limit]


def _extract_json_array(text):
    text = _clean_text(text)
    if not text:
        return []
    match = re.search(r"\[[\s\S]*\]", text)
    candidate = match.group(0) if match else text
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [_clean_text(item) for item in data if _clean_text(item)]


def _remove_mixed_summary_sentences(summaries, minimum=3):
    mixed_markers = (
        " although ",
        " though ",
        " while ",
        " whereas ",
        " but ",
        " however ",
        " alongside ",
        " balanced by ",
    )
    clean_summaries = [
        summary
        for summary in summaries
        if not any(marker in f" {summary.lower()} " for marker in mixed_markers)
    ]
    if len(clean_summaries) >= minimum:
        return clean_summaries
    return summaries


def summarize_comments_with_gemini(comments, limit=5):
    api_key = getattr(settings, "GEMINI_API_KEY", "")
    if not api_key:
        return []
    cleaned = []
    for comment in comments or []:
        text = _clean_text(comment.get("text") if isinstance(comment, dict) else comment)
        if not text:
            continue
        sentiment = _normalize_sentiment(comment.get("sentiment") if isinstance(comment, dict) else "")
        cleaned.append(f"- ({sentiment}) {text}")
    if not cleaned:
        return []

    model = getattr(settings, "GEMINI_SUMMARY_MODEL", "gemini-3.5-flash-lite") or "gemini-3.5-flash-lite"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    prompt = (
        "Summarize these teacher evaluation comments into concise thematic statements for an IFER report.\n"
        f"Return only a JSON array of {min(max(int(limit or 5), 1), 8)} strings.\n"
        "Include recurring positive feedback and recurring negative feedback or suggestions for improvement when both are present.\n"
        "Do not let positive comments hide valid concerns, and do not let one unusual comment dominate the summary.\n"
        "Do not combine praise and concern in the same sentence. Write separate sentences for strengths and separate sentences for concerns or suggestions.\n"
        "Avoid contrast words such as though, although, while, but, however, alongside, or balanced by.\n"
        "Do not include theme labels, bullets, markdown, names, or raw quoted comments.\n"
        "Each string should be one clear sentence. Use neutral wording such as 'Several comments noted...' or 'Some feedback suggested...'.\n\n"
        + "\n".join(cleaned[:120])
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    response = httpx.post(
        url,
        headers={"x-goog-api-key": api_key},
        json=payload,
        timeout=30.0,
    )
    response.raise_for_status()
    data = response.json()
    parts = (
        data.get("candidates", [{}])[0]
        .get("content", {})
        .get("parts", [])
    )
    text = "\n".join(part.get("text", "") for part in parts if isinstance(part, dict))
    return _remove_mixed_summary_sentences(_extract_json_array(text), minimum=min(3, limit))[:limit]


def summarize_evaluator_comments(comments, limit=5):
    summaries, _source, _note = summarize_evaluator_comments_with_status(comments, limit=limit)
    return summaries


def summarize_evaluator_comments_with_status(comments, limit=5):
    backend = getattr(settings, "COMMENT_SUMMARY_BACKEND", "local").strip().lower()
    if backend == "gemini":
        if not getattr(settings, "GEMINI_API_KEY", ""):
            return (
                summarize_comments_locally(comments, limit=limit),
                "local",
                "Gemini is selected, but GEMINI_API_KEY is empty.",
            )
        try:
            summaries = summarize_comments_with_gemini(comments, limit=limit)
            if summaries:
                return summaries, "gemini", ""
            return (
                summarize_comments_locally(comments, limit=limit),
                "local",
                "Gemini returned no usable summary text.",
            )
        except Exception as exc:
            error_text = _clean_text(str(exc))[:180]
            return (
                summarize_comments_locally(comments, limit=limit),
                "local",
                f"Gemini failed, so local fallback was used: {error_text}",
            )
    return summarize_comments_locally(comments, limit=limit), "local", ""
