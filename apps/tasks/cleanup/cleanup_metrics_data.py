"""
Clean up old metrics data based on retention policies.

Retention policies:
- Hourly collections: 7 days
- Daily summaries: 30 days
- Anonymized payloads: 30 days (or 7 days after sent)
- Analytics payloads: Controller cleanup_jobs retention, falling back to 90 days
- API usage counters: same analytics retention, keyed on usage_date
"""

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, overload

from django.db.models import QuerySet
from django.utils import timezone

from ..retention import get_controller_retention_days
from ..utils import create_task_result, ignore_database_override, log_task_execution

logger = logging.getLogger(__name__)


class _RetentionInputError(ValueError):
    """A retention kwarg is malformed or its cutoff date cannot be computed."""


_INTEGER_STRING = re.compile(r"[+-]?\d+")


def _validate_retention_days(name: str, value: Any) -> int:
    """Coerce a retention kwarg to a positive number of days, or raise ``_RetentionInputError``.

    Accepts ints, integral floats, and integer strings (e.g. ``"7"``). Booleans and
    non-integer floats are rejected outright — never silently truncated.
    """
    if isinstance(value, bool):
        raise _RetentionInputError(f"{name} must be a positive integer, got {value!r}")
    if isinstance(value, int):
        days = value
    elif isinstance(value, float):
        if not value.is_integer():  # also rejects nan and inf
            raise _RetentionInputError(f"{name} must be a whole number of days, got {value!r}")
        days = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if _INTEGER_STRING.fullmatch(text) is None:
            raise _RetentionInputError(f"Invalid {name} value: {value!r}")
        try:
            days = int(text)
        except ValueError:
            # int() rejects digit strings beyond sys.get_int_max_str_digits();
            # don't echo the (potentially enormous) input back.
            raise _RetentionInputError(f"{name} value is too large to parse") from None
    else:
        raise _RetentionInputError(f"Invalid {name} value: {value!r}")
    if days < 1:
        raise _RetentionInputError(f"{name} must be > 0, got {value!r}")
    return days


@overload
def _days_cutoff(name: str, days: int, base: datetime) -> datetime: ...
@overload
def _days_cutoff(name: str, days: int, base: date) -> date: ...
def _days_cutoff(name: str, days: int, base: date | datetime) -> date | datetime:
    """Subtract ``days`` from ``base`` (datetime or date), raising on overflow."""
    try:
        return base - timedelta(days=days)
    except OverflowError:
        # Don't interpolate days: it may be an arbitrarily large integer.
        raise _RetentionInputError(f"{name} value is too large to compute a cutoff date") from None


def _delete_old_rows(queryset: QuerySet, dry_run: bool, label: str | None = None) -> dict[str, int]:
    """
    Count rows in a cleanup queryset and delete them unless dry_run.

    Returns a ``{"found", "deleted"}`` stats dict. When ``label`` names a model
    (``app_label.ModelName``), ``deleted`` counts only that model's rows from
    Django's deletion info, excluding rows removed by cascade.
    """
    found = queryset.count()
    if dry_run or found == 0:
        return {"found": found, "deleted": 0}
    deleted_total, deletion_info = queryset.delete()
    deleted = deletion_info.get(label, 0) if label else deleted_total
    return {"found": found, "deleted": deleted}


def cleanup_metrics_data(**kwargs) -> dict[str, Any]:
    """
    Clean up old metrics data based on retention policies.

    Retention policies:
    - Hourly collections: 7 days
    - Daily summaries: 30 days
    - Anonymized payloads: 30 days (or 7 days after sent)
    - Analytics payloads: Controller cleanup_jobs retention, falling back to 90 days
    - API usage counters: same analytics retention, keyed on usage_date

    Args:
        **kwargs: Task data containing:
            - hourly_retention_days (int): Days to keep hourly data (default: 7)
            - daily_retention_days (int): Days to keep daily summaries (default: 30)
            - payload_retention_days (int): Days to keep sent payloads (default: 7)
            - analytics_retention_days (int): Explicit analytics retention override for manual runs.
              When omitted, use the Controller cleanup_jobs schedule or 90 days if unavailable.
              Applies to analytics payloads and API usage counters.
            - dry_run (bool): If true, only count without deleting (default: False)

        Retention values accept ints, integral floats, and positive integer strings
        (e.g. "30"). Booleans and non-integer floats are rejected, never truncated.
        analytics_retention_days=None (or omitted) is the documented override that
        defers to the Controller cleanup_jobs schedule.

    Returns:
        dict: Task result with cleanup statistics
    """
    from apps.analytics.models import AnalyticsPayload, APIUsageCounter
    from apps.tasks.models import AnonymizedMetricsPayload, DailyMetricsSummary, HourlyMetricsCollection

    task_name = "cleanup_metrics_data"
    ignore_database_override(task_name, kwargs)
    dry_run = kwargs.get("dry_run", False)

    # Validate every retention setting and compute every cutoff before touching the database,
    # so a bad value can never leave earlier tables deleted.
    try:
        hourly_retention_days = _validate_retention_days(
            "hourly_retention_days", kwargs.get("hourly_retention_days", 7)
        )
        daily_retention_days = _validate_retention_days("daily_retention_days", kwargs.get("daily_retention_days", 30))
        payload_retention_days = _validate_retention_days(
            "payload_retention_days", kwargs.get("payload_retention_days", 7)
        )
        analytics_override = kwargs.get("analytics_retention_days")
        if analytics_override is None:
            # Documented override: omitted (or explicit null) means "use the Controller schedule".
            analytics_retention_days = _validate_retention_days(
                "analytics_retention_days", get_controller_retention_days()
            )
        else:
            analytics_retention_days = _validate_retention_days("analytics_retention_days", analytics_override)

        now = timezone.now()
        hourly_cutoff = _days_cutoff("hourly_retention_days", hourly_retention_days, now)
        daily_cutoff_date = _days_cutoff("daily_retention_days", daily_retention_days, now.date())
        sent_payload_cutoff = _days_cutoff("payload_retention_days", payload_retention_days, now)
        unsent_payload_cutoff = now - timedelta(days=30)
        analytics_cutoff = _days_cutoff("analytics_retention_days", analytics_retention_days, now)
        api_usage_cutoff_date = _days_cutoff("analytics_retention_days", analytics_retention_days, now.date())
    except _RetentionInputError as e:
        return create_task_result("error", error=str(e))

    log_task_execution(task_name, "processing", f"Cleaning up metrics data (dry_run={dry_run})")

    results = {
        "hourly_collections": {"found": 0, "deleted": 0},
        "daily_summaries": {"found": 0, "deleted": 0},
        "anonymized_payloads": {"found": 0, "deleted": 0},
        "analytics_payloads": {"found": 0, "deleted": 0},
        "api_usage_counters": {"found": 0, "deleted": 0},
    }

    try:
        # Cleanup hourly collections older than retention period
        results["hourly_collections"] = _delete_old_rows(
            HourlyMetricsCollection.objects.filter(collection_timestamp__lt=hourly_cutoff), dry_run
        )

        # Cleanup daily summaries older than retention period
        results["daily_summaries"] = _delete_old_rows(
            DailyMetricsSummary.objects.filter(summary_date__lt=daily_cutoff_date),
            dry_run,
            label="tasks.DailyMetricsSummary",
        )

        # Cleanup sent payloads older than retention period
        # Keep unsent/failed/pending payloads longer (30 days) for retry/debugging
        sent_stats = _delete_old_rows(
            AnonymizedMetricsPayload.objects.filter(status="sent", sent_at__lt=sent_payload_cutoff), dry_run
        )
        unsent_stats = _delete_old_rows(
            AnonymizedMetricsPayload.objects.filter(
                status__in=["failed", "pending", "sending", "retry", "unavailable"], created__lt=unsent_payload_cutoff
            ),
            dry_run,
        )
        results["anonymized_payloads"] = {
            "found": sent_stats["found"] + unsent_stats["found"],
            "deleted": sent_stats["deleted"] + unsent_stats["deleted"],
        }

        # Cleanup analytics payloads (BYO-BI raw collector output) older than retention period.
        # Keyed on `created` (row age), not `finished_at` (collection completion time).
        results["analytics_payloads"] = _delete_old_rows(
            AnalyticsPayload.objects.filter(created__lt=analytics_cutoff), dry_run
        )

        # Cleanup API usage counters (daily endpoint aggregates) under the same analytics
        # retention. Keyed on `usage_date`; the daily rollup reads only yesterday's counters,
        # which survive even the shortest valid retention because the cutoff is exclusive.
        results["api_usage_counters"] = _delete_old_rows(
            APIUsageCounter.objects.filter(usage_date__lt=api_usage_cutoff_date), dry_run
        )

        log_task_execution("cleanup_metrics_data", "completed", f"Cleanup complete: {results}")

        return create_task_result(
            "success",
            {
                "task_type": "cleanup_metrics_data",
                "dry_run": dry_run,
                "retention_policies": {
                    "hourly_days": hourly_retention_days,
                    "daily_days": daily_retention_days,
                    "payload_days": payload_retention_days,
                    "analytics_days": analytics_retention_days,
                },
                "results": results,
            },
        )

    except Exception as e:
        logger.exception(f"Error in cleanup_metrics_data: {str(e)}")
        return create_task_result("error", error=f"Cleanup failed: {str(e)}")
