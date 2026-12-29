"""Build the Controller-backed daily rollup directly from committed Parquet generations.

POC (``POC_PARQUET_ROLLUPS=true``): the daily rollup no longer depends on the
24x hourly collector tasks or on ``HourlyMetricsCollection`` rows for
Controller-backed data. Instead, for the reporting day it reads:

- exactly the 24 hourly committed generations for the four hourly producers
  (``unified_jobs``, ``job_host_summary_service``, ``credentials_service``,
  ``main_jobevent_service``), applying the real production rollup processors
  per hour and releasing the raw frame before the next hour;
- the same five snapshot/config datasets from the final (23:00–24:00) generation
  (``execution_environments``, ``table_metadata``, ``controller_version_service``,
  ``feature_flags_service``, ``config``);
- the per-hour slices of ``indirect_managed_nodes`` when the INDIRECT_NODE_COLLECTION
  feature flag is enabled (deduplicated by host per org/collection, matching the
  production prepare/merge semantics).

Service-local ``task_executions_service`` rows and DashboardTelemetry are read from
the service database exactly as before. Provenance is recorded honestly in
``aggregated_metrics["parquet_provenance"]`` (source UUID + the 24 hour generation
IDs). No partial summary is ever produced: any missing or corrupt input raises
:class:`ParquetGenerationError` and the task fails retryable before writing anything.
"""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from django.conf import settings

from apps.analytics.parquet_generation import generation_path, load_manifest, open_dataset, window_generation_id
from apps.analytics.registry import get_entry_by_type

_WHOLE_HOUR = timedelta(hours=1)

# The four hourly producers whose Controller data feeds the anonymized rollup.
HOUR_PRODUCERS = (
    "unified_jobs",
    "job_host_summary_service",
    "credentials_service",
    "main_jobevent_service",
)

# Rollup-processed snapshot datasets (processor from the snapshot registry).
SNAPSHOT_ROLLUPS = (
    "execution_environments",
    "table_metadata",
    "controller_version_service",
    "feature_flags_service",
)


class ParquetGenerationError(Exception):
    """Base for committed-generation resolution failures (retryable upstream)."""


class ParquetGenerationMissingError(ParquetGenerationError):
    """No committed generation exists for the requested window."""


class ParquetGenerationUnreadyError(ParquetGenerationError):
    """A generation exists but failed identity, window, checksum or row-count checks."""


def rollups_enabled() -> bool:
    """Return True when POC_PARQUET_ROLLUPS is enabled (default False)."""
    return bool(getattr(settings, "POC_PARQUET_ROLLUPS", False))


def _source() -> UUID:
    raw = getattr(settings, "POC_ANALYTICS_SOURCE_UUID", None)
    if not raw:
        raise ParquetGenerationUnreadyError("METRICS_SERVICE_POC_ANALYTICS_SOURCE_UUID is not configured")
    try:
        return UUID(str(raw))
    except ValueError as exc:
        raise ParquetGenerationUnreadyError(
            f"METRICS_SERVICE_POC_ANALYTICS_SOURCE_UUID is not a UUID: {raw!r}"
        ) from exc


def _public_name(collector_type: str) -> str:
    entry = get_entry_by_type(collector_type)
    if entry is None:
        raise ParquetGenerationUnreadyError(f"No analytics registry entry for {collector_type!r}")
    return entry.name


def generation_for_window(since: datetime, until: datetime):
    """Return (path, manifest) for the committed generation exactly covering [since, until)."""
    source = _source()
    for value in (since, until):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ParquetGenerationUnreadyError("Window timestamps require explicit timezone offsets")
    since, until = since.astimezone(UTC), until.astimezone(UTC)
    for value in (since, until):
        if value.minute or value.second or value.microsecond:
            raise ParquetGenerationUnreadyError(f"Window must align to whole UTC hours, got {value.isoformat()}")
    if until <= since:
        raise ParquetGenerationUnreadyError(f"until must be after since, got {since.isoformat()}..{until.isoformat()}")
    path, manifest, _ = _load_generation(source, since, until)
    return path, manifest


def read_dataset(path, manifest, name: str):
    """Read one dataset from a verified generation (dict for documents, frame otherwise)."""
    entry = manifest.get("datasets", {}).get(name)
    if entry is None:
        raise ParquetGenerationUnreadyError(f"Generation {manifest.get('generation')} has no dataset {name!r}")
    shape = entry.get("shape")
    try:
        with open_dataset(path, manifest, name) as parquet:
            if parquet.metadata.num_rows != entry["rows"]:
                raise ValueError(f"row count mismatch: {parquet.metadata.num_rows} != {entry['rows']}")
            if shape == "table":
                return parquet.read().to_pandas()
            if shape != "document":
                raise ValueError(f"unknown shape {shape!r}")
            rows = parquet.read(columns=["document"])["document"].to_pylist()
            if len(rows) != 1:
                raise ValueError("document shape must have exactly one row")
            document = json.loads(rows[0])
            if not isinstance(document, dict):
                raise ValueError("expected a JSON object")
            return document
    except Exception as exc:
        raise ParquetGenerationUnreadyError(f"Dataset {name!r} failed verification: {exc}") from exc


def _read_table(path, manifest, collector_type: str):
    entry = manifest.get("datasets", {}).get(_public_name(collector_type))
    if entry is None or entry.get("shape", "table") != "table":
        raise ParquetGenerationUnreadyError(f"Dataset {_public_name(collector_type)!r} is missing or not a table")
    return read_dataset(path, manifest, _public_name(collector_type))


def _hourly_processors():
    from apps.tasks.collectors.collect_hourly_metrics import _get_hourly_collectors

    return _get_hourly_collectors()


def _snapshot_processors():
    from apps.tasks.collectors.collect_snapshot_metrics import _get_snapshot_collectors

    return _get_snapshot_collectors()


def _indirect_nodes_enabled() -> bool:
    from apps.tasks.task_groups import get_feature_enabled_from_db

    try:
        return get_feature_enabled_from_db("INDIRECT_NODE_COLLECTION", default=True, raise_errors=True)
    except Exception as exc:
        raise ParquetGenerationUnreadyError("Cannot determine whether indirect node collection is enabled") from exc


def _load_generation(source, hour, hour_end):
    """Return (path, manifest, generation_id) for the committed hour generation."""
    generation = window_generation_id(source, hour, hour_end)
    path = generation_path(generation)
    try:
        manifest = load_manifest(path)
    except FileNotFoundError as exc:
        raise ParquetGenerationMissingError(
            f"No committed generation for {hour.isoformat()}..{hour_end.isoformat()}"
        ) from exc
    except Exception as exc:
        raise ParquetGenerationUnreadyError(f"Generation {generation} manifest is unreadable: {exc}") from exc
    if manifest.get("source") != str(source):
        raise ParquetGenerationUnreadyError(f"Generation {generation} source mismatch: {manifest.get('source')!r}")
    if (manifest.get("since"), manifest.get("until")) != (hour.isoformat(), hour_end.isoformat()):
        raise ParquetGenerationUnreadyError(
            f"Generation {generation} window mismatch: {manifest.get('since')!r}..{manifest.get('until')!r}"
        )
    return path, manifest, str(generation)


def _accumulate(processor, merged, frame):
    """Apply prepare/merge for one hourly batch, releasing the raw frame."""
    try:
        prepared = processor.prepare(frame)
    finally:
        del frame
    return processor.merge(merged, prepared)


def build_controller_rollup(summary_date) -> dict:
    """Compute the Controller-backed rollup fragments from committed generations.

    Args:
        summary_date: the reporting day (``datetime.date``).

    Returns:
        dict with keys ``rollup`` (aggregated_metrics fragments keyed by collector
        type), ``config`` (config snapshot document), ``missing_hours`` and
        ``provenance`` (source + the 24 hour generation IDs, in order).

    Raises:
        ParquetGenerationError: any missing/corrupt input; nothing is persisted.
    """
    source = _source()
    day_start = datetime(summary_date.year, summary_date.month, summary_date.day, tzinfo=UTC)
    hours = [(day_start + i * _WHOLE_HOUR, day_start + (i + 1) * _WHOLE_HOUR) for i in range(24)]

    hourly = _hourly_processors()
    processors = {key: hourly[key]["rollup_processor"]() for key in HOUR_PRODUCERS}
    merged: dict = dict.fromkeys(HOUR_PRODUCERS)

    indirect_processor = None
    indirect_merged = None
    indirect_enabled = _indirect_nodes_enabled()
    if indirect_enabled:
        from metrics_utility.anonymized_rollups import IndirectManagedNodesAnonymizedRollup

        indirect_processor = IndirectManagedNodesAnonymizedRollup()

    provenance_hours: list[str] = []
    snapshot_path = snapshot_manifest = None
    for hour, hour_end in hours:
        path, manifest, generation = _load_generation(source, hour, hour_end)
        for key in HOUR_PRODUCERS:
            merged[key] = _accumulate(processors[key], merged[key], _read_table(path, manifest, key))
        if indirect_processor is not None:
            indirect_merged = _accumulate(
                indirect_processor, indirect_merged, _read_table(path, manifest, "indirect_managed_nodes")
            )
        provenance_hours.append(generation)
        snapshot_path, snapshot_manifest = path, manifest  # final (23:00) generation

    rollup = {key: processors[key].base(merged[key]).get("json", {}) for key in HOUR_PRODUCERS}
    if indirect_processor is not None:
        rollup["indirect_managed_nodes"] = indirect_processor.base(indirect_merged).get("json", {})
    else:
        # Mirror production with the collection group disabled: zeroed payload, missing entry.
        from metrics_utility.anonymized_rollups import IndirectManagedNodesAnonymizedRollup

        rollup["indirect_managed_nodes"] = IndirectManagedNodesAnonymizedRollup().base(None).get("json", {})

    snapshot_registry = _snapshot_processors()
    for key in SNAPSHOT_ROLLUPS:
        processor = snapshot_registry[key]["rollup_processor"]()
        frame = _read_table(snapshot_path, snapshot_manifest, key)
        try:
            rollup[key] = processor.base(processor.prepare(frame)).get("json", {})
        finally:
            del frame

    config = read_dataset(snapshot_path, snapshot_manifest, _public_name("config"))
    if not isinstance(config, dict):
        raise ParquetGenerationUnreadyError("Dataset 'controller.config' is not a document")

    missing_hours = [] if indirect_enabled else ["indirect_managed_nodes:daily"]

    return {
        "rollup": rollup,
        "config": config,
        "missing_hours": missing_hours,
        "provenance": {
            "source": str(source),
            "hours": provenance_hours,
            "snapshot_generation": provenance_hours[-1],
        },
    }
