import random

from ..models import Feedback


SENTIMENT_MIXED_CONFIDENCE_THRESHOLD = 0.65
PLACEHOLDER_COMMENT_TEXTS = {"no additional comments.", "none", "n/a", "na"}


def normalize_comment_text(value):
    return " ".join((value or "").split())


def is_placeholder_comment(value):
    return normalize_comment_text(value).lower() in PLACEHOLDER_COMMENT_TEXTS


def collect_report_comments(teacher, period, evaluator_role, limit=5):
    feedback_qs = Feedback.objects.filter(
        teacher=teacher,
        evaluator_role=evaluator_role,
    ).order_by("-created_at", "-id")
    if period:
        feedback_qs = feedback_qs.filter(period=period)

    comments = []
    seen = set()
    for raw_text in feedback_qs.values_list("text", flat=True):
        clean_text = normalize_comment_text(raw_text)
        if not clean_text:
            continue
        if is_placeholder_comment(clean_text):
            continue
        dedupe_key = clean_text.lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        comments.append(clean_text)
        if len(comments) >= limit:
            break

    if not comments:
        comments.append("No comments submitted.")
    return comments


def collect_random_anonymous_comments(teacher, period, limit=5, feedback_qs=None):
    if feedback_qs is None:
        feedback_qs = Feedback.objects.filter(teacher=teacher)
        if period:
            feedback_qs = feedback_qs.filter(period=period)

    comments = []
    seen = set()
    for raw_text in feedback_qs.values_list("text", flat=True):
        clean_text = normalize_comment_text(raw_text)
        if not clean_text:
            continue
        if is_placeholder_comment(clean_text):
            continue
        dedupe_key = clean_text.lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        comments.append(clean_text)

    if not comments:
        return []

    if limit is None:
        return comments

    random.shuffle(comments)
    return comments[: max(1, int(limit or 5))]


def collect_all_anonymous_comments(feedback_qs):
    comments = []
    for raw_text in feedback_qs.order_by("created_at", "id").values_list("text", flat=True):
        clean_text = normalize_comment_text(raw_text)
        if not clean_text:
            continue
        if is_placeholder_comment(clean_text):
            continue
        comments.append(clean_text)
    return comments


def collect_all_anonymous_comments_with_sentiment(feedback_qs):
    comments = []
    for raw_text, predicted_label in feedback_qs.order_by("created_at", "id").values_list("text", "predicted_label"):
        clean_text = normalize_comment_text(raw_text)
        if not clean_text:
            continue
        if is_placeholder_comment(clean_text):
            continue
        label = (predicted_label or "").strip().lower()
        if label not in {"positive", "negative"}:
            label = "other"
        comments.append({"text": clean_text, "sentiment": label})
    return comments


def collect_anonymous_comments_by_sentiment(
    teacher,
    period,
    feedback_qs=None,
    limit_per_bucket=3,
    mixed_confidence_threshold=SENTIMENT_MIXED_CONFIDENCE_THRESHOLD,
):
    """
    Split anonymous comments by predicted sentiment using existing label/confidence.
    The active sentiment model is binary, so analyzed comments remain under their
    predicted positive/negative label. The other bucket is kept only as a fallback
    for unlabeled or pending legacy rows.
    """
    if feedback_qs is None:
        feedback_qs = Feedback.objects.filter(teacher=teacher)
        if period:
            feedback_qs = feedback_qs.filter(period=period)

    bucket_all = {"positive": [], "negative": [], "other": []}
    seen = set()
    for raw_text, predicted_label, confidence in feedback_qs.values_list("text", "predicted_label", "confidence"):
        clean_text = normalize_comment_text(raw_text)
        if not clean_text:
            continue
        if is_placeholder_comment(clean_text):
            continue

        dedupe_key = clean_text.lower()
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)

        label = (predicted_label or "").strip().lower()
        if label in {"positive", "negative"}:
            bucket = label
        else:
            bucket = "other"
        bucket_all[bucket].append(clean_text)

    bucket_counts = {key: len(value) for key, value in bucket_all.items()}
    bucket_sample = {}
    max_take = None if limit_per_bucket is None else max(1, int(limit_per_bucket or 3))
    for key, comments in bucket_all.items():
        sampled = list(comments)
        if max_take is not None:
            random.shuffle(sampled)
            sampled = sampled[:max_take]
        bucket_sample[key] = sampled

    return {
        "positive_comments": bucket_sample["positive"],
        "negative_comments": bucket_sample["negative"],
        "other_comments": bucket_sample["other"],
        "positive_count": bucket_counts["positive"],
        "negative_count": bucket_counts["negative"],
        "other_count": bucket_counts["other"],
        "mixed_confidence_threshold": float(mixed_confidence_threshold or 0.0),
    }


def collect_comments_by_subject(feedback_qs):
    groups = {}
    ordered_keys = []

    feedback_qs = feedback_qs.select_related("offering", "offering__subject").order_by(
        "offering__subject__subject_code",
        "offering__year_level",
        "offering__section",
        "evaluator_role",
        "created_at",
        "id",
    )

    for feedback in feedback_qs:
        clean_text = normalize_comment_text(feedback.text)
        if not clean_text:
            continue
        if is_placeholder_comment(clean_text):
            continue

        offering = feedback.offering
        if offering:
            subject_code = offering.course_code or "-"
            subject_name = offering.course_name or "Subject"
            section_parts = [
                (offering.year_level or "").strip(),
                (offering.section or "").strip(),
            ]
            section_label = "".join(part for part in section_parts if part) or "-"
            key = f"offering-{offering.id}"
            title = f"{subject_code} - {subject_name}"
            subtitle = f"Section: {section_label}"
        else:
            key = "supervisor"
            title = "Supervisor Evaluation"
            subtitle = "SEF comments and suggestions"

        if key not in groups:
            groups[key] = {
                "title": title,
                "subtitle": subtitle,
                "comments": [],
                "_seen": set(),
            }
            ordered_keys.append(key)

        dedupe_key = clean_text.lower()
        if dedupe_key in groups[key]["_seen"]:
            continue
        groups[key]["_seen"].add(dedupe_key)
        groups[key]["comments"].append(clean_text)

    result = []
    display_keys = [key for key in ordered_keys if key != "supervisor"]
    if "supervisor" in groups:
        display_keys.append("supervisor")

    for key in display_keys:
        group = groups[key]
        if group["comments"]:
            result.append(
                {
                    "title": group["title"],
                    "subtitle": group["subtitle"],
                    "comments": group["comments"],
                }
            )
    return result


def flatten_comment_groups(comment_groups):
    comments = []
    seen = set()
    for group in comment_groups or []:
        for comment in group.get("comments") or []:
            clean_text = " ".join(str(comment or "").split())
            if not clean_text:
                continue
            dedupe_key = clean_text.lower()
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            comments.append(clean_text)
    return comments
