import re
from datetime import datetime

from ..models import EvaluationPeriod


def semester_sort_value(semester_label):
    normalized = (semester_label or "").strip().lower()
    if normalized in {"1", "1st", "first", "first semester"}:
        return (0, 1, normalized)
    if normalized in {"2", "2nd", "second", "second semester"}:
        return (0, 2, normalized)
    if normalized == "summer":
        return (0, 3, normalized)
    if not normalized:
        return (2, 999, "")
    return (1, 999, normalized)


def academic_year_sort_value(year_label):
    normalized = (year_label or "").strip()
    year_numbers = [int(value) for value in re.findall(r"\d{4}", normalized)]
    if year_numbers:
        start_year = year_numbers[0]
        end_year = year_numbers[1] if len(year_numbers) > 1 else start_year
        return (1, start_year, end_year, normalized.lower())
    return (0, 0, 0, normalized.lower())


def semester_filter_sort_value(semester_label):
    normalized = (semester_label or "").strip().lower()
    if normalized in {"2", "2nd", "second", "second semester"}:
        return (0, 0, normalized)
    if normalized in {"1", "1st", "first", "first semester"}:
        return (0, 1, normalized)
    if normalized in {"summer"}:
        return (0, 2, normalized)
    if not normalized:
        return (2, 0, "")
    return (1, 0, normalized)


def period_semester_rank(semester_label):
    normalized = (semester_label or "").strip().lower()
    if normalized in {"2", "2nd", "second", "second semester"}:
        return 3
    if normalized in {"1", "1st", "first", "first semester"}:
        return 2
    if normalized in {"summer"}:
        return 1
    return 0


def period_sort_value(period):
    return (
        academic_year_sort_value(getattr(period, "academic_year", "")),
        period_semester_rank(getattr(period, "semester", "")),
        getattr(period, "start_date", None) or datetime.min.date(),
        getattr(period, "id", 0) or 0,
    )


def sort_periods(periods):
    return sorted(list(periods), key=period_sort_value, reverse=True)


def selected_period_from_request(request):
    periods = sort_periods(EvaluationPeriod.objects.all())
    selected_period, _, _ = select_period_from_list(periods, request)
    return selected_period


def period_filter_options(periods):
    year_options = []
    semester_values = []
    for period in periods:
        academic_year = (period.academic_year or "").strip()
        if academic_year and academic_year not in year_options:
            year_options.append(academic_year)

        semester = (period.semester or "").strip()
        if semester and semester not in semester_values:
            semester_values.append(semester)

    year_options = sorted(year_options, key=academic_year_sort_value, reverse=True)
    semester_values = sorted(semester_values, key=semester_filter_sort_value)
    semester_labels = dict(EvaluationPeriod.SEMESTER_CHOICES)
    semester_options = [(value, semester_labels.get(value, value)) for value in semester_values]
    return year_options, semester_options


def select_period_from_list(periods, request):
    selected_period = None

    period_id = (request.GET.get("period") or "").strip()
    selected_year = (request.GET.get("academic_year") or "").strip()
    selected_semester = (request.GET.get("semester") or "").strip()
    has_explicit_filters = bool(period_id or selected_year or selected_semester)

    open_period = None
    for period in periods:
        if getattr(period, "is_open", False):
            open_period = period
            break

    if period_id.isdigit():
        target_id = int(period_id)
        for period in periods:
            if period.id == target_id:
                selected_period = period
                break

    if not selected_period:
        filtered = list(periods)
        if selected_year:
            filtered = [period for period in filtered if (period.academic_year or "").strip() == selected_year]
        if selected_semester:
            filtered = [period for period in filtered if (period.semester or "").strip() == selected_semester]
        if filtered:
            if not has_explicit_filters and open_period:
                selected_period = next((period for period in filtered if period.id == open_period.id), None)
            if not selected_period:
                selected_period = filtered[0]

    if not selected_period and periods:
        if not has_explicit_filters and open_period:
            selected_period = open_period
        if not selected_period:
            selected_period = periods[0]

    if selected_period:
        selected_year = selected_year or (selected_period.academic_year or "").strip()
        selected_semester = selected_semester or (selected_period.semester or "").strip()

    return selected_period, selected_year, selected_semester


def period_label(period):
    if not period:
        return "N/A"
    return period.display_label or period.name
