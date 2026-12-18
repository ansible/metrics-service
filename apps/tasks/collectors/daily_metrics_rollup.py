"""
Create daily summary from hourly rollups

This task merges hourly rollup statistics into a daily summary,
collects daily data (unified_jobs, execution_environments, config),
and creates a comprehensive daily rollup record.
"""

import logging
from datetime import date, datetime, timedelta
from typing import Any

from django.conf import settings
from django.utils import timezone

from apps.dashboard_reports.models import DashboardTelemetry

from ..utils import (
    create_task_result,
    log_task_execution,
)

logger = logging.getLogger(__name__)

# Summary statuses that mean a Segment payload exists or has already gone out.
# A reroll must never walk these back — that is how a duplicate send would happen.
TERMINAL_STATUSES = ("anonymized", "sent")


def _parquet_rollups_enabled() -> bool:
    """Committed Parquet generations are the Controller-backed input in POC mode."""
    return bool(getattr(settings, "POC_PARQUET_ROLLUPS", False))


def _terminal_summary(summary_date):
    """Return the existing summary for summary_date iff it is in a terminal status."""
    from ..models import DailyMetricsSummary

    return DailyMetricsSummary.objects.filter(summary_date=summary_date, status__in=TERMINAL_STATUSES).first()


def _preserved_result(summary_date, summary, reason):
    log_task_execution("daily_metrics_rollup", "skipped", reason)
    return create_task_result(
        "success",
        {
            "task_type": "daily_metrics_rollup",
            "action": "preserved",
            "summary_id": summary.id,
            "summary_date": str(summary_date),
            "reason": reason,
        },
    )


def _merge_collects(collections: list, rollup_processor) -> dict:
    """
    Aggregate rollup statistics from hourly collections

    This function merges hourly rollup JSON using the rollup processor's
    merge logic to produce a daily rollup.

    Args:
        collections: List of HourlyMetricsCollection objects with rollup data (JSON)
        rollup_processor: Rollup processor instance

    Returns:
        dict: Daily rollup JSON with merged statistics
    """
    # Merge all hourly rollup JSON
    merged = None

    for collection in collections:
        rollup_json = collection.raw_data

        # Skip empty collections
        if not rollup_json:
            continue

        # Merge JSON directly - rollup.merge(json, json) -> json
        merged = rollup_processor.merge(merged, rollup_json)

    # postprocess and return
    return rollup_processor.base(merged).get("json", {})


def _collect_and_group_hourly_collections(
    summary_date: date, statuses: tuple[str, ...] = ("collected",)
) -> dict[str, list]:
    """
    Query and group hourly collections by collector type.

    Args:
        summary_date: Date to query collections for
        statuses: Collection statuses to include.

    Returns:
        dict: Collections grouped by collector type
    """
    from apps.tasks.models import HourlyMetricsCollection

    start_datetime = timezone.make_aware(datetime.combine(summary_date, datetime.min.time()))
    end_datetime = start_datetime + timedelta(days=1)

    hourly_collections = HourlyMetricsCollection.objects.filter(
        collection_timestamp__gte=start_datetime, collection_timestamp__lt=end_datetime, status__in=statuses
    ).order_by("collector_type", "collection_timestamp")

    # Group by collector type
    collections_by_type: dict[str, list] = {}
    for collection in hourly_collections:
        if collection.collector_type not in collections_by_type:
            collections_by_type[collection.collector_type] = []
        collections_by_type[collection.collector_type].append(collection)

    return collections_by_type


def _build_rollup_processors(*collector_registries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Build processors for collectors that persist rollup data."""
    processors = {}
    for registry in collector_registries:
        for collector_type, config in registry.items():
            if not config.get("persist_to_hourly", True):
                continue
            processor_class = config.get("rollup_processor")
            if processor_class:
                processors[collector_type] = processor_class()
    return processors


def _merge_hourly_rollups(collections_by_type: dict[str, list]) -> tuple[dict, list]:
    """
    Merge hourly and daily rollups using rollup processors

    Handles both:
    - Hourly collectors: Merge 24 hourly collections into daily rollup, check for missing hours
    - Daily snapshots: Process single daily collection, no hourly checks

    Args:
        collections_by_type: Dict mapping collector type to list of HourlyMetricsCollection objects

    Returns:
        tuple: (daily_rollup dict, missing_hours list)
    """
    from .collect_daily_metrics import _get_daily_collectors
    from .collect_hourly_metrics import _get_hourly_collectors
    from .collect_snapshot_metrics import _get_snapshot_collectors

    # Rollup processors for each collector type
    # Hourly collectors expect 24 collections (one per hour)
    hourly_rollup_processors = _build_rollup_processors(_get_hourly_collectors())

    # Daily collectors expect 1 collection per day.
    # Includes both snapshot collectors and daily time-range collectors.
    daily_rollup_processors = _build_rollup_processors(_get_snapshot_collectors(), _get_daily_collectors())

    # Merge hourly rollups into daily rollups
    daily_rollup = {}
    missing_hours = []

    # Process hourly collectors (expect 24 collections)
    for collector_type, processor in hourly_rollup_processors.items():
        collections = collections_by_type.get(collector_type, [])

        # Check for missing hours (should have 24 collections for hourly collectors)
        if len(collections) < 24:
            collected_hours = {c.collection_timestamp.hour for c in collections}
            missing_hours.extend([f"{collector_type}:{hour}" for hour in range(24) if hour not in collected_hours])

        # Merge hourly rollups using rollup processor
        daily_rollup[collector_type] = _merge_collects(collections, processor)

    # Process daily snapshot collectors (expect 1 collection)
    for collector_type, processor in daily_rollup_processors.items():
        collections = collections_by_type.get(collector_type, [])

        # For daily snapshots, we just need the rollup data (no merging across hours)
        if collections:
            daily_rollup[collector_type] = _merge_collects(collections, processor)
        else:
            logger.warning(f"No {collector_type} collection found for summary date")
            missing_hours.append(f"{collector_type}:daily")
            daily_rollup[collector_type] = _merge_collects([], processor)

    return daily_rollup, missing_hours


def _save_daily_summary(
    summary_date: date,
    daily_rollup: dict,
    collections_by_type: dict[str, list],
    config_data: dict,
    missing_hours: list,
    execution_id: str | None,
) -> tuple:
    """
    Create or update DailyMetricsSummary record.

    Args:
        summary_date: Date being summarized
        daily_rollup: Aggregated daily rollup data
        collections_by_type: Collections grouped by type
        config_data: Config data
        missing_hours: List of missing hourly collections
        execution_id: Task execution ID

    Returns:
        tuple: (daily_summary object, created boolean, hourly_collections_count)
    """
    from apps.tasks.models import DailyMetricsSummary, HourlyMetricsCollection

    # Keep raw analytics collections out of the daily summary. They may share the collection
    # table, but only collector types present in the anonymized rollup belong in this summary.
    hourly_collection_ids = {
        collector_type: [c.id for c in collections]
        for collector_type, collections in collections_by_type.items()
        if collector_type in daily_rollup
    }

    # Mark every collected record as processed, including raw analytics records that were not
    # included in the summary, so they are not reconsidered by a later rollup.
    all_processed_ids = []
    for ids_list in hourly_collection_ids.values():
        all_processed_ids.extend(ids_list)
    raw_only_ids = [
        c.id
        for collector_type, collections in collections_by_type.items()
        if collector_type not in daily_rollup
        for c in collections
    ]
    all_processed_ids.extend(raw_only_ids)
    hourly_collections_count = sum(len(ids_list) for ids_list in hourly_collection_ids.values())

    # Create or update DailyMetricsSummary
    daily_summary, created = DailyMetricsSummary.objects.update_or_create(
        summary_date=summary_date,
        defaults={
            "aggregated_metrics": daily_rollup,
            "hourly_collection_ids": hourly_collection_ids,
            "config_data": config_data,
            "status": "aggregated",
            "hourly_collections_count": hourly_collections_count,
            "missing_hours": missing_hours,
            "aggregation_completed_at": timezone.now(),
            "rollup_task_execution_id": execution_id,
            "error_message": "",  # Clear any previous error
        },
    )

    # Mark only the hourly collections we actually processed as "processed"
    HourlyMetricsCollection.objects.filter(id__in=all_processed_ids).update(status="processed")

    return daily_summary, created, hourly_collections_count


def _aggregate_dashboard_telemetry(summary_date: date) -> list[dict]:
    """
    Query DashboardTelemetry rows for summary_date and return
    an anonymized, aggregate-only list (no org/user/job details).
    """
    try:
        rows = DashboardTelemetry.objects.filter(collection_run_date=summary_date)
        return [
            {
                "task_name": row.task_name,
                "success": row.success,
                "collection_duration_ms": float(row.collection_duration_ms),
                "number_of_records_processed": row.number_of_records_processed,
                "database_query_time_ms": float(row.database_query_time_ms)
                if row.database_query_time_ms is not None
                else None,
                "cache_hit_rate": float(row.cache_hit_rate) if row.cache_hit_rate is not None else None,
            }
            for row in rows
        ]
    except Exception:
        logger.exception("Failed to aggregate dashboard telemetry for rollup - skipping")
        return []


def _rollup_body(summary_date, execution_id, statuses=("collected",)):
    """Legacy path: merge collections from the service database and persist."""
    # Query and group hourly collections by type
    collections_by_type = _collect_and_group_hourly_collections(summary_date, statuses)

    # Extract config snapshot from daily collections
    config_collections = collections_by_type.pop("config", [])
    config = config_collections[0].raw_data if config_collections else {}
    if not config:
        logger.warning("No config collection found for summary date")

    # Merge hourly rollups into daily rollups
    daily_rollup, missing_hours = _merge_hourly_rollups(collections_by_type)

    # Append dashboard telemetry
    daily_rollup["dashboard_telemetry"] = _aggregate_dashboard_telemetry(summary_date)

    # Save daily summary and update hourly collection status
    daily_summary, created, hourly_collections_count = _save_daily_summary(
        summary_date,
        daily_rollup,
        collections_by_type,
        config,
        missing_hours,
        execution_id,
    )

    action = "created" if created else "updated"
    log_task_execution(
        "daily_metrics_rollup",
        "completed",
        f"{action.capitalize()} daily rollup ID: {daily_summary.id} with {hourly_collections_count} hourly collections",
    )

    return create_task_result(
        "success",
        {
            "task_type": "daily_metrics_rollup",
            "summary_id": daily_summary.id,
            "summary_date": str(summary_date),
            "hourly_collections_count": hourly_collections_count,
            "missing_hours": missing_hours,
            "aggregated_collectors": list(daily_rollup.keys()),
            "created": created,  # True if new record, False if updated existing
            "action": action,
        },
    )


def _direct_rollup(summary_date, kwargs):
    """POC: compute the Controller-backed rollup from committed Parquet generations.

    The Controller-backed inputs are all-or-nothing: if any of the 24 hourly
    generations or the 23:00 snapshot datasets is missing or corrupt, the task
    fails retryable and nothing is written — no partial summary, no payload.
    Service-local ``task_executions_service`` rows and dashboard telemetry are read
    from the service database as before.
    """
    from django.db import transaction

    from ..models import DailyMetricsSummary, HourlyMetricsCollection
    from . import parquet_daily_rollup

    try:
        built = parquet_daily_rollup.build_controller_rollup(summary_date)
    except parquet_daily_rollup.ParquetGenerationError as exc:
        msg = f"Cannot roll up {summary_date}: {exc}"
        log_task_execution("daily_metrics_rollup", "skipped", msg)
        return create_task_result("error", error=msg)

    start_dt = timezone.make_aware(datetime.combine(summary_date, datetime.min.time()))
    end_dt = start_dt + timedelta(days=1)
    tx_rows = list(
        HourlyMetricsCollection.objects.filter(
            collection_timestamp__gte=start_dt,
            collection_timestamp__lt=end_dt,
            status__in=("collected", "processed"),
            collector_type="task_executions_service",
        ).order_by("collection_timestamp")
    )

    try:
        with transaction.atomic():
            # Serialize the read-decide-write cycle on the summary row; the re-check
            # catches a terminal flip between the unlocked pre-check and here.
            existing, created = DailyMetricsSummary.objects.select_for_update().get_or_create(summary_date=summary_date)
            if existing.status in TERMINAL_STATUSES or existing.anonymized_payloads.exists():
                msg = (
                    f"Daily summary for {summary_date} flipped to {existing.status} during reroll; "
                    "preserving the existing payload and contributing collections"
                )
                return _preserved_result(summary_date, existing, msg)
            if existing.status == "aggregated" and not (existing.aggregated_metrics or {}).get("parquet_provenance"):
                # Legacy/intermediate summary: rows it referenced that are no longer
                # present (e.g. retention age-out) must not be silently dropped.
                stored_ids = {cid for ids in (existing.hourly_collection_ids or {}).values() for cid in ids}
                available = {row.id for row in tx_rows}
                missing_inputs = stored_ids - available
                if missing_inputs:
                    msg = (
                        f"Preserving existing aggregate for {summary_date}: "
                        f"{len(missing_inputs)} of {len(stored_ids)} contributing collections are no longer present"
                    )
                    mark_ids = [row.id for row in tx_rows]
                    HourlyMetricsCollection.objects.filter(id__in=mark_ids).update(status="processed")
                    return _preserved_result(summary_date, existing, msg)

            from .collect_daily_metrics import _get_daily_collectors

            tx_processor = _get_daily_collectors()["task_executions_service"]["rollup_processor"]()
            merged_tx = None
            for row in tx_rows:
                if row.raw_data:
                    merged_tx = tx_processor.merge(merged_tx, row.raw_data)

            daily_rollup = dict(built["rollup"])
            daily_rollup["task_executions_service"] = tx_processor.base(merged_tx).get("json", [])
            daily_rollup["dashboard_telemetry"] = _aggregate_dashboard_telemetry(summary_date)
            daily_rollup["parquet_provenance"] = built["provenance"]

            missing_hours = list(built["missing_hours"])
            if not tx_rows:
                missing_hours.append("task_executions_service:daily")

            daily_summary, _, local_count = _save_daily_summary(
                summary_date,
                daily_rollup,
                {"task_executions_service": tx_rows} if tx_rows else {},
                built["config"],
                missing_hours,
                kwargs.get("execution_id"),
            )

            action = "created" if created else "updated"
            log_task_execution(
                "daily_metrics_rollup",
                "completed",
                f"{action.capitalize()} daily rollup ID: {daily_summary.id} "
                f"(Parquet direct, {len(built['provenance']['hours'])} hourly generations)",
            )
            return create_task_result(
                "success",
                {
                    "task_type": "daily_metrics_rollup",
                    "summary_id": daily_summary.id,
                    "summary_date": str(summary_date),
                    "hourly_collections_count": local_count,
                    "missing_hours": missing_hours,
                    "aggregated_collectors": list(daily_rollup.keys()),
                    "created": created,
                    "action": action,
                    "parquet_provenance": built["provenance"],
                },
            )
    except Exception as e:
        logger.exception(f"Error in daily_metrics_rollup: {str(e)}")
        return create_task_result("error", error=f"Rollup failed: {str(e)}")


def daily_metrics_rollup(**kwargs) -> dict[str, Any]:
    """
    Create daily summary from hourly rollups

    Legacy mode: merges the hourly/daily/snapshot collections from the service
    database for the target date and saves to DailyMetricsSummary.

    POC mode (POC_PARQUET_ROLLUPS=true): the Controller-backed portion of the
    rollup is computed directly from the 24 committed hourly Parquet generations
    plus the five 23:00 snapshot/config datasets (real production rollup processors,
    all-or-nothing, no partial summary). Service-local task_executions_service
    collections and dashboard telemetry are read from the service database as before.
    A summary whose payload already exists (or was sent) is preserved; see
    parquet_daily_rollup for the input contract.

    Args:
        **kwargs: Task data containing:
            - summary_date (str): Date to summarize (YYYY-MM-DD, defaults to yesterday)
            - database (str): Database name (default: 'awx')
            - execution_id

    Returns:
        dict: Task result with summary ID and statistics
    """
    # Determine summary date (default to yesterday)
    summary_date_str = kwargs.get("summary_date")
    if summary_date_str:
        summary_date = date.fromisoformat(summary_date_str)
    else:
        summary_date = timezone.now().date() - timedelta(days=1)

    log_task_execution("daily_metrics_rollup", "processing", f"Creating daily rollup for: {summary_date}")

    poc = _parquet_rollups_enabled()

    # POC replay safeguard: a summary whose payload already exists (or was already sent)
    # is terminal. Returning success keeps retries idempotent and never recreates the
    # conditions for a duplicate Segment send.
    if poc:
        terminal = _terminal_summary(summary_date)
        if terminal:
            msg = (
                f"Daily summary for {summary_date} is already {terminal.status}; "
                "preserving the existing payload and contributing collections"
            )
            return _preserved_result(summary_date, terminal, msg)
        # Parquet generations are the upstream dependency; the service-local
        # task_executions_service path is unchanged. All-or-nothing: no partial summary.
        return _direct_rollup(summary_date, kwargs)

    # Check upstream dependency: at least some hourly collections must exist
    from ..models import HourlyMetricsCollection

    start_dt = timezone.make_aware(datetime.combine(summary_date, datetime.min.time()))
    end_dt = start_dt + timedelta(days=1)
    has_collections = HourlyMetricsCollection.objects.filter(
        collection_timestamp__gte=start_dt, collection_timestamp__lt=end_dt, status="collected"
    ).exists()

    if not has_collections:
        msg = f"No collected hourly metrics found for {summary_date} — upstream dependency not met"
        log_task_execution("daily_metrics_rollup", "skipped", msg)
        return create_task_result("error", error=msg)

    try:
        return _rollup_body(summary_date, kwargs.get("execution_id"))

    except Exception as e:
        logger.exception(f"Error in daily_metrics_rollup: {str(e)}")
        return create_task_result("error", error=f"Rollup failed: {str(e)}")
