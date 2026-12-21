"""Collect the Controller registry into one immutable local Parquet generation."""

import errno
import json
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import mkdtemp
from uuid import NAMESPACE_URL, UUID, uuid5

import pyarrow as pa
import pyarrow.parquet as pq
from django.conf import settings
from django.db import transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from metrics_utility.library.collectors.controller import workflow_job_node_table
from metrics_utility.library.collectors.controller.hcc_tables import host_metric_table, unified_jobs_table
from metrics_utility.library.collectors.row_batches import RowBatchOutput

from apps.analytics.exclusions import apply_exclusions
from apps.analytics.parquet_pilot import _digest
from apps.analytics.persist import _get_cluster_id
from apps.analytics.registry import enabled_collectors
from apps.analytics.tasks import _collector_func
from apps.core.json_utils import to_jsonable

PG_TYPES = {
    16: pa.bool_(),
    20: pa.int64(),
    21: pa.int16(),
    23: pa.int32(),
    26: pa.uint32(),
    700: pa.float32(),
    701: pa.float64(),
    1082: pa.date32(),
    1114: pa.timestamp("us"),
    1184: pa.timestamp("us", tz="UTC"),
    1007: pa.list_(pa.int32()),
    1016: pa.list_(pa.int64()),
    1009: pa.list_(pa.string()),
    1015: pa.list_(pa.string()),
}
JSON_OIDS = {114, 3802}


def store_root():
    root = getattr(settings, "POC_ANALYTICS_STORE", "")
    if not root or not Path(root).is_absolute():
        raise ValueError("Configure METRICS_SERVICE_POC_ANALYTICS_STORE as an absolute directory")
    return Path(root)


def generation_path(generation):
    return store_root() / str(UUID(str(generation)))


def window_generation_id(source: UUID, since: datetime, until: datetime) -> UUID:
    """Return the stable generation key used by producers and offline consumers."""
    if since.utcoffset() is None or until.utcoffset() is None:
        raise ValueError("Window timestamps require explicit timezone offsets")
    return uuid5(
        NAMESPACE_URL, f"controller:v1:{source}:{since.astimezone(UTC).isoformat()}:{until.astimezone(UTC).isoformat()}"
    )


def load_manifest(path):
    data = json.loads((path / "manifest.json").read_text())
    if data["generation"] != path.name:
        raise ValueError("Manifest identity mismatch")
    return data


def open_dataset(path, manifest, name):
    entry = manifest["datasets"][name]
    file = path / f"{name}.parquet"
    if _digest(file) != entry["sha256"]:
        raise ValueError(f"Checksum mismatch for {name}")
    return pq.ParquetFile(file)


def verify_generation(generation: UUID) -> dict:
    """Verify a complete local generation without connecting to Controller."""
    path = generation_path(generation)
    manifest = load_manifest(path)
    datasets = manifest["datasets"]
    expected_files = {f"{name}.parquet" for name in datasets}
    actual_files = {file.name for file in path.glob("*.parquet")}
    if not datasets or actual_files != expected_files:
        raise ValueError("Parquet files do not match the manifest inventory")
    for name, entry in datasets.items():
        with open_dataset(path, manifest, name) as parquet:
            if parquet.metadata.num_rows != entry["rows"]:
                raise ValueError(f"Row count mismatch for {name}")
    return {"generation": str(generation), "verified_datasets": len(datasets)}


class DatasetWriter(RowBatchOutput):
    def __init__(self, path, excluded, key_field):
        # Transfer batch only: drain the cursor to EOF regardless of this setting.
        super().__init__(batch_size=int(getattr(settings, "POC_ANALYTICS_FETCH_ROWS", 2048)))
        self.path = path
        self.excluded = excluded
        self.key_field = key_field

    def sql(self, db, query, params=None):
        with super().sql(db, query, params) as (names, batches):
            fields = [(i, n, self.description[i].type_code) for i, n in enumerate(names) if n not in self.excluded]
            schema = pa.schema([(n, PG_TYPES.get(oid, pa.string())) for _, n, oid in fields])
            with pq.ParquetWriter(self.path, schema) as writer:
                for batch in batches:
                    arrays = []
                    for i, _, oid in fields:
                        values = (row[i] for row in batch)
                        if oid not in PG_TYPES:
                            values = (_as_text(v, oid) for v in values)
                        arrays.append(pa.array(values, type=PG_TYPES.get(oid, pa.string())))
                    writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=schema))
        return "table"

    def dict(self, obj):
        if not isinstance(obj, dict):
            raise ValueError("Expected a snapshot object, not missing data")
        value = apply_exclusions(obj, self.excluded, self.key_field)
        pq.write_table(pa.table({"document": [json.dumps(to_jsonable(value), allow_nan=False)]}), self.path)
        return "document"


def _as_text(value, oid):
    if value is None or isinstance(value, str):
        return value
    if oid in JSON_OIDS:
        return json.dumps(value, allow_nan=False)
    return str(value)


def inventory():
    for name, entry in enabled_collectors().items():
        if entry.group == "controller" and entry.database == "awx":
            yield name, _collector_func(entry.collector_type, entry.mode), entry.accepts_since_until, entry
    # HCC needs native wire projections; these are deliberately not public BI datasets.
    yield "hcc.unified_jobs_table", unified_jobs_table, True, None
    yield "hcc.host_metric_table", host_metric_table, True, None
    yield "hcc.workflow_job_node_table", workflow_job_node_table, True, None


def _gather(connection, stage, since, until):
    datasets = {}
    for name, collector, windowed, entry in inventory():
        file = stage / f"{name}.parquet"
        writer = DatasetWriter(file, entry.exclude_columns if entry else (), entry.key_field if entry else None)
        kwargs = {"since": since, "until": until} if windowed else {}
        if name == "controller.main_jobevent_service":
            kwargs.update(row_limit=None, job_limit=None)
        if name == "controller.events_table":
            kwargs["ordered"] = False
        if name == "hcc.workflow_job_node_table":
            kwargs["controller_export"] = True
        try:
            shape = collector(db=connection, output=writer, **kwargs).gather()
            rows = pq.read_metadata(file).num_rows
        except Exception as exc:
            raise ValueError(f"{name}: collection failed: {exc}") from exc
        datasets[name] = {"shape": shape, "rows": rows, "sha256": _digest(file), "windowed": windowed}
    return datasets


def collect(connection, source, since, until):
    if since.tzinfo is None or until.tzinfo is None or since >= until or until > datetime.now(UTC):
        raise ValueError("Supply a closed past window with explicit timezone offsets")
    since, until = since.astimezone(UTC), until.astimezone(UTC)
    root = store_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    generation = str(window_generation_id(source, since, until))
    path = root / generation
    stage = Path(mkdtemp(dir=root, prefix=".stage-"))
    try:
        with transaction.atomic(using=connection.alias):
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            actual = _get_cluster_id(connection)
            if not actual or UUID(actual) != source:
                raise ValueError("Controller identity mismatch")
            if path.exists():
                return load_manifest(path)
            observed = datetime.now(UTC)
            datasets = _gather(connection, stage, since, until)
        manifest = {
            "generation": generation,
            "source": str(source),
            "since": since.isoformat(),
            "until": until.isoformat(),
            "observed_at": observed.isoformat(),
            "datasets": datasets,
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        try:
            stage.rename(path)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
        return load_manifest(path)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def collect_hours(connection: BaseDatabaseWrapper, source: UUID, since: datetime, until: datetime) -> Iterator[dict]:
    """Recover a range as individual scheduled generations, reusing verified hours."""
    if since.utcoffset() is None or until.utcoffset() is None:
        raise ValueError("Window timestamps require explicit timezone offsets")
    since, until = since.astimezone(UTC), until.astimezone(UTC)
    if (
        since >= until
        or until > datetime.now(UTC)
        or any(t.minute or t.second or t.microsecond for t in (since, until))
    ):
        raise ValueError("Supply a completed range aligned to whole UTC hours")
    while since < until:
        end = since + timedelta(hours=1)
        generation = window_generation_id(source, since, end)
        path = generation_path(generation)
        if path.exists():
            verify_generation(generation)
            manifest = load_manifest(path)
            if (manifest["source"], manifest["since"], manifest["until"]) != (
                str(source),
                since.isoformat(),
                end.isoformat(),
            ):
                raise ValueError(f"Manifest source or window mismatch for {generation}")
            yield manifest
        else:
            yield collect(connection, source, since, end)
        since = end
