"""Analytics background tasks.

``collect_analytics_on_demand`` runs a single enabled collector for an arbitrary window and
writes the result to :class:`~apps.analytics.models.AnalyticsPayload` only — it does NOT touch
the rollup pipeline (``HourlyMetricsCollection``). It is picked up by the scheduler like other
database tasks.
"""

from __future__ import annotations

import logging
from time import monotonic
from typing import Any

from django.conf import settings

from apps.analytics.persist import persist_analytics_payload
from apps.analytics.registry import get_entry
from apps.analytics.source_settings import dashboard_from_parquet
from apps.tasks.utils import create_task_result, get_db_connection, parse_datetime_string

logger = logging.getLogger(__name__)


def collect_parquet_window(hour_timestamp, **kwargs):
    """Opt-in scheduler entry; dispatch pins the previous hour for retry stability."""
    from datetime import datetime, timedelta
    from uuid import UUID

    from django.db import connections

    from apps.analytics.parquet_generation import collect_hours

    source = UUID(str(settings.POC_ANALYTICS_SOURCE_UUID))
    since = datetime.fromisoformat(hour_timestamp)
    (manifest,) = collect_hours(connections["awx"], source, since, since + timedelta(hours=1))
    return create_task_result("success", parquet_collection_result(manifest))


def parquet_collection_result(manifest):
    """Optionally feed the Dashboard only after collection has committed."""
    result = {"generation": manifest["generation"], "datasets": len(manifest["datasets"])}
    if dashboard_from_parquet():
        from apps.dashboard_reports.parquet import project_dashboard
        from apps.dashboard_reports.tasks import _save_telemetry_details
        from apps.tasks.task_groups import get_feature_enabled_from_db

        if get_feature_enabled_from_db("DASHBOARD_COLLECTION", raise_errors=True):
            started = monotonic()
            try:
                result["dashboard"] = project_dashboard(manifest["generation"])
            finally:
                projection = result.get("dashboard")
                _save_telemetry_details(
                    task_name="project_dashboard",
                    success=projection is not None,
                    collection_duration_ms=(monotonic() - started) * 1000,
                    number_of_records_processed=projection["jobs_projected"] if projection else 0,
                    database_query_time_ms=None,
                    cache_hit_rate=None,
                )
    return result


def _collector_func(collector_type: str, mode: str):
    """Return the metrics-utility collector callable for a collector_type, by mode.

    Reuses the metrics-service scheduling registries so there's a single source of truth for the
    collector_type -> collector_func mapping. Lazy imports keep metrics_utility out of module load.
    """
    from apps.tasks.collectors.collect_daily_metrics import _get_daily_collectors
    from apps.tasks.collectors.collect_hourly_metrics import _get_hourly_collectors
    from apps.tasks.collectors.collect_snapshot_metrics import _get_snapshot_collectors

    registries = {
        "hourly": _get_hourly_collectors,
        "snapshot": _get_snapshot_collectors,
        "daily": _get_daily_collectors,
    }
    registry_fn = registries.get(mode)
    if registry_fn is None:
        return None
    return registry_fn().get(collector_type, {}).get("collector_func")


def collect_analytics_on_demand(**kwargs) -> dict[str, Any]:
    """Run one enabled collector for a given window and store its raw payload.

    Args:
        **kwargs: task_data containing:
            - collector (str): public collector name (``group.function``), required
            - since (str|None): ISO start of window (windowed collectors only)
            - until (str|None): ISO end of window (windowed collectors only)

    Returns:
        dict: standard task result.
    """
    collector = kwargs.get("collector")
    entry = get_entry(collector) if collector else None
    if entry is None or not entry.enabled:
        error = "collector parameter is required" if not collector else f"Unknown or disabled collector: {collector}"
        return create_task_result("error", error=error)

    raw_since = kwargs.get("since")
    raw_until = kwargs.get("until")
    since = parse_datetime_string(raw_since) if raw_since else None
    until = parse_datetime_string(raw_until) if raw_until else None
    window_error = next(
        (
            f"Invalid {name}: {raw}"
            for name, raw, parsed in (("since", raw_since, since), ("until", raw_until, until))
            if raw and parsed is None
        ),
        None,
    )
    if window_error is None and since and until and until <= since:
        window_error = "until must be after since"
    if window_error:
        return create_task_result("error", error=window_error)

    collector_func = _collector_func(entry.collector_type, entry.mode)
    if collector_func is None:
        return create_task_result("error", error=f"No collector function for {collector}")

    # Windowed collectors take since/until; snapshots take neither.
    collector_kwargs: dict[str, Any] = {}
    collector_kwargs.update(({}, {"since": since, "until": until})[bool(entry.accepts_since_until)])
    collector_kwargs.update(
        (
            {},
            {
                "row_limit": None,
                "job_limit": None,
            },
        )[entry.collector_type == "main_jobevent_service"]
    )

    from django.utils import timezone

    db_connection = get_db_connection(entry.database)
    try:
        started = timezone.now()
        raw_data = collector_func(db=db_connection, **collector_kwargs).gather()
        finished = timezone.now()
    except Exception as e:
        logger.exception("On-demand analytics collection failed for %s", collector)
        return create_task_result("error", {"collector": collector}, error=f"Collection failed: {e}")

    # An on-demand task is only successful if its payload is stored.
    try:
        collection = persist_analytics_payload(
            entry.collector_type,
            raw_data,
            since=since,
            until=until,
            started_at=started,
            finished_at=finished,
            raise_on_error=True,
            db_connection=db_connection,
        )
    except Exception as e:
        logger.exception("On-demand analytics persistence failed for %s", collector)
        return create_task_result("error", {"collector": collector}, error=f"Persistence failed: {e}")
    return create_task_result(
        "success",
        {
            "collector": collector,
            "collection_id": collection.pk if collection else None,
            "message": f"Collected {collector}",
        },
    )
