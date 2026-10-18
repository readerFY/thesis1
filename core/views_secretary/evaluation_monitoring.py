from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from ..comment_summary_tasks import queue_comment_summary_refresh, refresh_comment_summaries
from ..models import EvaluationPeriod, Feedback, StudentEnrollment
from ..sentiment import configured_sentiment_backend_name, predict_sentiment, sentiment_backend_name
from ..view_helpers.pagination import (
    paginate as _paginate,
    prefixed_pagination_context as _prefixed_pagination_context,
)
from ..view_helpers.periods import (
    period_filter_options as _period_filter_options,
    select_period_from_list as _select_period_from_list,
    sort_periods as _sort_periods,
)
from ..view_helpers.roles import is_secretary_role as _is_secretary_role


@login_required
def admin_evaluation_progress(request):
    from ..views import (
        _admin_actor_college,
        _admin_template_for_request,
        _build_student_completion_chart_data,
        _build_subject_progress_rows,
        _faculty_report_offerings_qs,
        _filter_offerings_to_period_curriculum,
        _person_display_name,
        _sentiment_analysis_counts,
        _year_level_sort_value,
    )

    if not _is_secretary_role(request.user):
        return redirect("home")

    period_options = _sort_periods(EvaluationPeriod.objects.all())
    period, selected_year, selected_semester = _select_period_from_list(period_options, request)
    year_options, semester_options = _period_filter_options(period_options)
    actor_college = _admin_actor_college(request.user)
    q = (request.GET.get("q") or "").strip()
    teacher_filter = (request.GET.get("teacher") or "").strip()
    course_filter = (request.GET.get("course") or "").strip()
    evaluation_type_filter = (request.GET.get("evaluation_type") or "all").strip()
    year_level_filter = (request.GET.get("year_level") or "").strip()
    section_filter = (request.GET.get("section") or "").strip()
    status_filter = (request.GET.get("status") or "all").strip()

    completion_data = _build_student_completion_chart_data(period, actor_college=actor_college)

    analysis_counts = _sentiment_analysis_counts(period=period, actor_college=actor_college)
    completion_ready_for_analysis = bool(
        period
        and completion_data["overall_total"] > 0
        and completion_data["overall_pending"] == 0
    )
    subject_rows = _build_subject_progress_rows(
        period,
        actor_college=actor_college,
        q=q,
        teacher_id=teacher_filter,
        year_level=year_level_filter,
        section=section_filter,
        status=status_filter,
        course_id=course_filter,
        evaluation_type=evaluation_type_filter,
    )
    can_run_sentiment_analysis = any(
        row["can_analyze"]
        and (
            row.get("analysis_target") == "sef"
            or not row.get("requires_incomplete_confirmation")
        )
        for row in subject_rows
    )
    subject_pagination = _paginate(request, subject_rows, page_param="subject_page")

    offering_options = list(
        _filter_offerings_to_period_curriculum(
            _faculty_report_offerings_qs(period=period, actor_college=actor_college),
            period,
            actor_college=actor_college,
        )
        .select_related("teacher", "course", "course__department", "course__department__college")
        .order_by("teacher__last_name", "teacher__first_name", "teacher__username", "year_level", "section")
    ) if period else []
    teacher_options_by_id = {}
    course_options_by_id = {}
    year_level_options = set()
    section_options = set()
    for offering in offering_options:
        teacher_options_by_id[offering.teacher_id] = offering.teacher
        if offering.course_id:
            course_options_by_id[offering.course_id] = offering.course
        if (offering.year_level or "").strip():
            year_level_options.add((offering.year_level or "").strip())
        if (offering.section or "").strip():
            section_options.add((offering.section or "").strip())

    query_items = []
    if period:
        query_items.append(("period", str(period.id)))
    if selected_year:
        query_items.append(("academic_year", selected_year))
    if selected_semester:
        query_items.append(("semester", selected_semester))
    if q:
        query_items.append(("q", q))
    if teacher_filter:
        query_items.append(("teacher", teacher_filter))
    if course_filter:
        query_items.append(("course", course_filter))
    if evaluation_type_filter and evaluation_type_filter != "all":
        query_items.append(("evaluation_type", evaluation_type_filter))
    if year_level_filter:
        query_items.append(("year_level", year_level_filter))
    if section_filter:
        query_items.append(("section", section_filter))
    if status_filter and status_filter != "all":
        query_items.append(("status", status_filter))

    return render(
        request,
        _admin_template_for_request(request, "evaluation_progress.html"),
        {
            "active": "progress",
            "period": period,
            "period_options": period_options,
            "selected_period_id": str(period.id) if period else "",
            "selected_academic_year": selected_year,
            "selected_semester": selected_semester,
            "period_year_options": year_options,
            "period_semester_options": semester_options,
            "period_query": urlencode(query_items),
            "subject_rows": subject_pagination["rows"],
            **_prefixed_pagination_context(subject_pagination, "subject"),
            "q": q,
            "teacher_filter": teacher_filter,
            "course_filter": course_filter,
            "evaluation_type_filter": evaluation_type_filter,
            "year_level_filter": year_level_filter,
            "section_filter": section_filter,
            "status_filter": status_filter,
            "teacher_options": [
                {"id": teacher.id, "name": _person_display_name(teacher)}
                for teacher in sorted(
                    teacher_options_by_id.values(),
                    key=lambda teacher: (
                        (teacher.last_name or "").strip().lower(),
                        (teacher.first_name or "").strip().lower(),
                        (teacher.username or "").strip().lower(),
                    ),
                )
            ],
            "course_options": [
                {"id": course.id, "name": str(course)}
                for course in sorted(
                    course_options_by_id.values(),
                    key=lambda course: (
                        getattr(getattr(getattr(course, "department", None), "college", None), "name", "").lower(),
                        getattr(getattr(course, "department", None), "name", "").lower(),
                        course.name.lower(),
                    ),
                )
            ],
            "year_level_options": sorted(year_level_options, key=_year_level_sort_value),
            "section_options": sorted(section_options),
            "overall_total": completion_data["overall_total"],
            "overall_unique_students": completion_data["overall_unique_students"],
            "overall_submitted": completion_data["overall_submitted"],
            "overall_pending": completion_data["overall_pending"],
            "overall_percentage": completion_data["overall_percentage"],
            "analysis_total": analysis_counts["total"],
            "analysis_pending": analysis_counts["pending"],
            "analysis_analyzed": analysis_counts["analyzed"],
            "analysis_is_complete": analysis_counts["is_complete"],
            "completion_ready_for_analysis": completion_ready_for_analysis,
            "can_run_sentiment_analysis": can_run_sentiment_analysis,
            "sentiment_backend_name": configured_sentiment_backend_name(),
        },
    )


@login_required
def admin_run_sentiment_analysis(request):
    from ..views import (
        _admin_actor_college,
        _build_subject_progress_rows,
        _filter_offerings_to_period_curriculum,
        _faculty_report_offerings_qs,
        _faculty_report_teachers_qs,
        _pending_sentiment_filter,
        _person_display_name,
        _sentiment_feedback_qs,
    )

    if not _is_secretary_role(request.user):
        return redirect("home")
    if request.method != "POST":
        return redirect("admin_evaluation_progress")

    period_id = (request.POST.get("period_id") or "").strip()
    period = EvaluationPeriod.objects.filter(id=int(period_id)).first() if period_id.isdigit() else None
    if not period:
        messages.error(request, "Please select a valid evaluation period before running sentiment analysis.")
        return redirect("admin_evaluation_progress")

    actor_college = _admin_actor_college(request.user)
    offering_id = (request.POST.get("offering_id") or "").strip()
    analysis_teacher_id = (request.POST.get("analysis_teacher_id") or "").strip()
    analysis_course_id = (request.POST.get("analysis_course_id") or "").strip()
    refresh_summaries_only = (request.POST.get("refresh_summaries") or "").strip() == "1"
    redirect_items = [("period", str(period.id))]
    for key in ("q", "teacher", "course", "evaluation_type", "year_level", "section", "status"):
        value = (request.POST.get(key) or "").strip()
        if value and not (key in {"status", "evaluation_type"} and value == "all"):
            redirect_items.append((key, value))
    redirect_url = f"{reverse('admin_evaluation_progress')}?{urlencode(redirect_items)}"

    target_offering = None
    target_teacher = None
    if offering_id:
        if not offering_id.isdigit():
            messages.error(request, "Please select a valid subject before running sentiment analysis.")
            return redirect(redirect_url)
        target_offering = get_object_or_404(
            _filter_offerings_to_period_curriculum(
                _faculty_report_offerings_qs(period=period, actor_college=actor_college),
                period,
                actor_college=actor_college,
            ),
            id=int(offering_id),
        )
    elif analysis_teacher_id:
        if not analysis_teacher_id.isdigit():
            messages.error(request, "Please select a valid faculty member before running sentiment analysis.")
            return redirect(redirect_url)
        valid_teacher_ids = _filter_offerings_to_period_curriculum(
            _faculty_report_offerings_qs(period=period, actor_college=actor_college),
            period,
            actor_college=actor_college,
        ).values_list("teacher_id", flat=True).distinct()
        target_teacher = _faculty_report_teachers_qs(period=period, actor_college=actor_college).filter(
            id=int(analysis_teacher_id),
            id__in=valid_teacher_ids,
        ).first()
        if not target_teacher:
            messages.error(request, "This faculty member is outside your report scope.")
            return redirect(redirect_url)

    def _summary_teacher_ids():
        if target_offering:
            return [target_offering.teacher_id]
        if target_teacher:
            return [target_teacher.id]
        return list(
            _sentiment_feedback_qs(period=period, actor_college=actor_college)
            .values_list("teacher_id", flat=True)
            .distinct()
        )

    def _run_or_queue_comment_summaries(teacher_ids, empty_message):
        if getattr(settings, "COMMENT_SUMMARIES_ASYNC", False):
            if not teacher_ids:
                messages.info(request, empty_message)
                return
            queued = queue_comment_summary_refresh(
                period.id,
                teacher_ids,
                source=getattr(settings, "COMMENT_SUMMARY_BACKEND", "local"),
            )
            if queued:
                messages.info(
                    request,
                    f"Comment summaries are generating in the background for {queued} faculty member(s).",
                )
            else:
                messages.info(request, "Comment summaries are already updating in the background.")
            return

        result = refresh_comment_summaries(period.id, teacher_ids)
        summaries_updated = result["summaries_updated"]
        source_counts = result["source_counts"]
        fallback_notes = result["fallback_notes"]
        if summaries_updated:
            gemini_count = int(source_counts.get("gemini") or 0)
            local_count = int(source_counts.get("local") or 0)
            if gemini_count and local_count:
                messages.success(
                    request,
                    f"Comment summaries refreshed for {summaries_updated} faculty member(s): {gemini_count} Gemini, {local_count} local fallback.",
                )
            elif gemini_count:
                messages.success(
                    request,
                    f"Comment summaries refreshed for {summaries_updated} faculty member(s) using Gemini.",
                )
            else:
                messages.success(
                    request,
                    f"Comment summaries refreshed for {summaries_updated} faculty member(s) using the local fallback.",
                )
            for note in fallback_notes[:2]:
                messages.warning(request, note)
        else:
            messages.info(request, empty_message)

    if refresh_summaries_only:
        _run_or_queue_comment_summaries(
            _summary_teacher_ids(),
            f"No comments found for {period.display_label}.",
        )
        return redirect(redirect_url)

    if target_offering:
        allow_incomplete = (request.POST.get("confirm_incomplete") or "").strip() == "1"
        enrollment_stats = StudentEnrollment.objects.filter(
            period=period,
            offering=target_offering,
        ).aggregate(
            total=Count("id"),
            submitted=Count("id", filter=Q(is_submitted=True)),
        )
        total = int(enrollment_stats.get("total") or 0)
        submitted = int(enrollment_stats.get("submitted") or 0)
        pending_students = max(total - submitted, 0)
        is_ready = bool(total and submitted >= total)
        if not submitted:
            messages.error(
                request,
                "This subject cannot be analyzed yet because no student evaluations have been submitted.",
            )
            return redirect(redirect_url)
        if period.is_open and not is_ready and not allow_incomplete:
            messages.error(
                request,
                (
                    "Evaluation submissions are still incomplete "
                    f"({submitted} of {total} submitted, {pending_students} pending). "
                    "Confirm the incomplete analysis before proceeding."
                ),
            )
            return redirect(redirect_url)
        pending_qs = Feedback.objects.filter(
            period=period,
            offering=target_offering,
            evaluator_role="student",
        ).filter(_pending_sentiment_filter()).order_by("id")
    elif target_teacher:
        pending_qs = (
            _sentiment_feedback_qs(period=period, actor_college=actor_college, teacher=target_teacher)
            .filter(evaluator_role="supervisor")
            .filter(_pending_sentiment_filter())
            .order_by("id")
        )
        if analysis_course_id and analysis_course_id.isdigit():
            pending_qs = pending_qs.filter(evaluation_course_id=int(analysis_course_id))
    else:
        if period.is_open:
            ready_rows = _build_subject_progress_rows(
                period,
                actor_college=actor_college,
                q=(request.POST.get("q") or "").strip(),
                teacher_id=(request.POST.get("teacher") or "").strip(),
                course_id=(request.POST.get("course") or "").strip(),
                evaluation_type=(request.POST.get("evaluation_type") or "all").strip(),
                year_level=(request.POST.get("year_level") or "").strip(),
                section=(request.POST.get("section") or "").strip(),
                status="all",
            )
            ready_offering_ids = [
                row["offering"].id
                for row in ready_rows
                if (
                    row["can_analyze"]
                    and row.get("analysis_target") != "sef"
                    and not row.get("requires_incomplete_confirmation")
                )
            ]
            ready_sef_targets = [
                (row["teacher"].id, row.get("evaluation_course_id"))
                for row in ready_rows
                if row["can_analyze"] and row.get("analysis_target") == "sef"
            ]
            if not ready_offering_ids and not ready_sef_targets:
                messages.error(
                    request,
                    "No evaluation is ready for sentiment analysis yet.",
                )
                return redirect(redirect_url)
            pending_filter = Q()
            if ready_offering_ids:
                pending_filter |= Q(offering_id__in=ready_offering_ids, evaluator_role="student")
            for ready_teacher_id, ready_course_id in ready_sef_targets:
                ready_sef_filter = Q(teacher_id=ready_teacher_id, evaluator_role="supervisor")
                if ready_course_id:
                    ready_sef_filter &= Q(evaluation_course_id=ready_course_id)
                pending_filter |= ready_sef_filter
            pending_qs = Feedback.objects.filter(
                period=period,
            ).filter(pending_filter).filter(_pending_sentiment_filter()).order_by("id")
        else:
            pending_qs = (
                _sentiment_feedback_qs(period=period, actor_college=actor_college)
                .filter(_pending_sentiment_filter())
                .order_by("id")
            )

    pending_count = pending_qs.count()
    if not pending_count:
        _run_or_queue_comment_summaries(
            _summary_teacher_ids(),
            f"No pending feedback or comments found for {period.display_label}.",
        )
        return redirect(redirect_url)

    affected_teacher_ids = list(pending_qs.values_list("teacher_id", flat=True).distinct())
    updated = 0
    failed = 0
    for feedback in pending_qs.iterator(chunk_size=50):
        try:
            label, confidence = predict_sentiment(feedback.text)
        except Exception:
            failed += 1
            continue
        feedback.predicted_label = label
        feedback.confidence = confidence
        feedback.save(update_fields=["predicted_label", "confidence"])
        updated += 1

    if updated:
        if target_offering:
            target_label = f" for {target_offering.course_code} {target_offering.section}".strip()
        elif target_teacher:
            target_label = f" for {_person_display_name(target_teacher)} SEF"
        else:
            target_label = ""
        messages.success(
            request,
            f"Sentiment analysis completed{target_label} for {updated} feedback item(s) using {sentiment_backend_name()}.",
        )
        _run_or_queue_comment_summaries(
            affected_teacher_ids,
            f"No comments found for {period.display_label}.",
        )
    if failed:
        messages.error(request, f"{failed} feedback item(s) could not be analyzed. Please try again.")
    return redirect(redirect_url)
