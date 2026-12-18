"""Choose the input for consumers that share the hourly Controller collection."""

from django.conf import settings


def dashboard_from_parquet() -> bool:
    """Use the projector when dashboard jobs or their upstream rollups have switched."""
    return bool(getattr(settings, "POC_PARQUET_DASHBOARD", False) or getattr(settings, "POC_PARQUET_ROLLUPS", False))


def replaced_by_daily_parquet(function: str, arguments: dict) -> bool:
    """Identify system collectors whose input is now consumed by the daily Parquet rollup."""
    if not getattr(settings, "POC_PARQUET_ROLLUPS", False):
        return False
    return function in {"collect_hourly_metrics", "collect_snapshot_metrics"} or (
        function == "collect_daily_metrics" and arguments.get("collector_type") == "indirect_managed_nodes"
    )
