"""Background comment summary generation for local development."""

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from django.db import close_old_connections

from .comment_summary import summarize_evaluator_comments_with_status
from .models import CommentSummary, EvaluationPeriod, Feedback
from .view_helpers.comments import collect_all_anonymous_comments_with_sentiment


logger = logging.getLogger(__name__)
_SUMMARY_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="comment-summary")
_QUEUE_LOCK = Lock()
_QUEUED_PERIOD_TEACHERS = set()
_RERUN_PERIOD_TEACHERS = set()


def _store_summary_status(period_id, teacher_id, status, source="", note=""):
    summary, _created = CommentSummary.objects.get_or_create(
        period_id=period_id,
        teacher_id=teacher_id,
        defaults={"summaries": {}},
    )
    if isinstance(summary.summaries, dict):
        payload = dict(summary.summaries)
    elif isinstance(summary.summaries, list):
        payload = {"overall": list(summary.summaries)}
    else:
        payload = {}
    payload["_status"] = status
    if source:
        payload["_source"] = source
    if note:
        payload["_note"] = note
    else:
        payload.pop("_note", None)
    summary.summaries = payload
    summary.save(update_fields=["summaries"])


def refresh_comment_summaries(period_id, teacher_ids):
    """Build and save summaries; intended to run outside the request thread."""
    close_old_connections()
    try:
        period = EvaluationPeriod.objects.filter(pk=period_id).first()
        if not period:
            return {"summaries_updated": 0, "source_counts": {}, "fallback_notes": []}

        summaries_updated = 0
        source_counts = {"gemini": 0, "local": 0}
        fallback_notes = []
        for teacher_id in sorted(set(teacher_ids)):
            try:
                feedback_qs = Feedback.objects.filter(teacher_id=teacher_id, period=period)
                comment_sets = {
                    "overall": collect_all_anonymous_comments_with_sentiment(feedback_qs),
                    "student": collect_all_anonymous_comments_with_sentiment(
                        feedback_qs.filter(evaluator_role="student")
                    ),
                    "supervisor": collect_all_anonymous_comments_with_sentiment(
                        feedback_qs.filter(evaluator_role="supervisor")
                    ),
                }
                if not comment_sets["overall"]:
                    _store_summary_status(period_id, teacher_id, "ready", source="local")
                    continue

                payload = {key: [] for key in comment_sets}
                sources = {}
                teacher_fallback_notes = []
                for key, comments in comment_sets.items():
                    if not comments:
                        continue
                    summaries, source, note = summarize_evaluator_comments_with_status(comments)
                    payload[key] = summaries
                    sources[key] = source
                    source_counts[source] = source_counts.get(source, 0) + 1
                    if note and note not in teacher_fallback_notes:
                        teacher_fallback_notes.append(note)
                    if note and note not in fallback_notes:
                        fallback_notes.append(note)

                used_sources = set(sources.values())
                summary_source = (
                    next(iter(used_sources)) if len(used_sources) == 1 else "mixed"
                )
                payload["_status"] = "ready"
                payload["_source"] = summary_source
                if teacher_fallback_notes:
                    payload["_note"] = " ".join(teacher_fallback_notes)[:500]
                CommentSummary.objects.update_or_create(
                    teacher_id=teacher_id,
                    period=period,
                    defaults={"summaries": payload},
                )
                summaries_updated += 1
            except Exception:
                logger.exception(
                    "Failed to refresh comment summaries for teacher_id=%s period_id=%s",
                    teacher_id,
                    period_id,
                )
                try:
                    _store_summary_status(period_id, teacher_id, "failed", note="Summary refresh failed.")
                except Exception:
                    logger.exception("Could not save comment summary failure status.")

        return {
            "summaries_updated": summaries_updated,
            "source_counts": source_counts,
            "fallback_notes": fallback_notes,
        }
    finally:
        close_old_connections()


def queue_comment_summary_refresh(period_id, teacher_ids, source="gemini"):
    """Queue one summary job per teacher-period; duplicate requests are coalesced."""
    teacher_ids = sorted(set(teacher_ids or []))
    if not teacher_ids:
        return 0

    queued_ids = []
    with _QUEUE_LOCK:
        for teacher_id in teacher_ids:
            key = (int(period_id), int(teacher_id))
            if key in _QUEUED_PERIOD_TEACHERS:
                _RERUN_PERIOD_TEACHERS.add(key)
                continue
            _QUEUED_PERIOD_TEACHERS.add(key)
            queued_ids.append(int(teacher_id))

    if not queued_ids:
        return 0

    for teacher_id in queued_ids:
        try:
            _store_summary_status(period_id, teacher_id, "updating", source=source)
        except Exception:
            logger.exception(
                "Could not mark comment summaries as updating for teacher_id=%s period_id=%s",
                teacher_id,
                period_id,
            )

    def run_job():
        try:
            current_ids = queued_ids
            while current_ids:
                refresh_comment_summaries(period_id, current_ids)
                with _QUEUE_LOCK:
                    rerun_ids = []
                    for teacher_id in current_ids:
                        key = (int(period_id), int(teacher_id))
                        if key in _RERUN_PERIOD_TEACHERS:
                            _RERUN_PERIOD_TEACHERS.discard(key)
                            rerun_ids.append(teacher_id)
                        else:
                            _QUEUED_PERIOD_TEACHERS.discard(key)
                current_ids = rerun_ids
        finally:
            with _QUEUE_LOCK:
                for teacher_id in queued_ids:
                    _QUEUED_PERIOD_TEACHERS.discard((int(period_id), int(teacher_id)))
                    _RERUN_PERIOD_TEACHERS.discard((int(period_id), int(teacher_id)))

    def submit_after_commit():
        try:
            _SUMMARY_EXECUTOR.submit(run_job)
        except Exception:
            logger.exception("Could not queue comment summary job for period_id=%s", period_id)
            with _QUEUE_LOCK:
                for teacher_id in queued_ids:
                    _QUEUED_PERIOD_TEACHERS.discard((int(period_id), int(teacher_id)))
                    _RERUN_PERIOD_TEACHERS.discard((int(period_id), int(teacher_id)))
            for teacher_id in queued_ids:
                try:
                    _store_summary_status(period_id, teacher_id, "failed", note="Could not queue summary job.")
                except Exception:
                    logger.exception("Could not save comment summary queue failure status.")

    from django.db import transaction

    transaction.on_commit(submit_after_commit, robust=True)
    return len(queued_ids)
