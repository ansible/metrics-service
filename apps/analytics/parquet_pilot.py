"""Local-filesystem pilot for one approved Controller dataset; no scheduled writes."""

import errno
import hashlib
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkdtemp
from uuid import UUID

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from django.db import transaction
from metrics_utility.library.collectors.controller.host_metric_summary_monthly_table import (
    host_metric_summary_monthly_table,
)
from metrics_utility.library.collectors.row_batches import RowBatchOutput

from apps.analytics.persist import _get_cluster_id
from apps.analytics.registry import get_entry

DATASET = "controller.host_metric_summary_monthly_table"
SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64(), nullable=False),
        pa.field("date", pa.date32(), nullable=False),
        pa.field("license_capacity", pa.int64(), nullable=False),
        pa.field("license_consumed", pa.int64(), nullable=False),
        pa.field("hosts_added", pa.int32(), nullable=False),
        pa.field("hosts_deleted", pa.int32(), nullable=False),
        pa.field("indirectly_managed_hosts", pa.int32(), nullable=False),
    ]
)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_file(path, manifest):
    if manifest["dataset"] != DATASET or manifest["schema_version"] != 1 or manifest["file"] != "data.parquet":
        raise ValueError("Unknown dataset, schema version or artifact")
    artifact = path / "data.parquet"
    if _digest(artifact) != manifest["sha256"] or pq.read_schema(artifact) != SCHEMA:
        raise ValueError("Parquet checksum or schema mismatch")
    with duckdb.connect(":memory:") as db:
        count = db.execute("SELECT count(*) FROM read_parquet(?)", [str(artifact)]).fetchone()[0]
    if count != manifest["rows"]:
        raise ValueError("Manifest row count mismatch")


def verify_snapshot(path):
    manifest = json.loads((path / "manifest.json").read_text())
    if (manifest["source_uuid"], manifest["slot"], manifest["dataset"]) != (
        path.parent.name,
        path.name,
        path.parent.parent.name,
    ):
        raise ValueError("Manifest does not belong to this dataset, source and snapshot slot")
    _check_file(path, manifest)
    return manifest


def _write_snapshot(connection, stage, batch_size):
    collector = host_metric_summary_monthly_table(db=connection, output=RowBatchOutput(batch_size))
    rows = 0
    with collector.gather() as (columns, batches), pq.ParquetWriter(stage / "data.parquet", SCHEMA) as writer:
        if tuple(SCHEMA.names) != columns:
            raise ValueError(f"Unexpected collector projection: {columns}")
        for batch in batches:
            arrays = [
                pa.array(values, type=field.type)
                for field, values in zip(SCHEMA, zip(*batch, strict=True), strict=True)
            ]
            if any(array.null_count for array in arrays):
                raise ValueError("Unexpected null in monthly summary")
            writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=SCHEMA))
            rows += len(batch)
    return rows


def collect_snapshot(connection, root: Path, expected_source: UUID, batch_size=2048):
    """First successful observation wins each UTC day. Retries verify and return it."""
    entry = get_entry(DATASET)
    if not entry or not entry.enabled or set(entry.exclude_columns).intersection(SCHEMA.names):
        raise ValueError("Pilot projection no longer matches the enabled analytics registry")
    observed = datetime.now(UTC)
    slot = observed.date().isoformat()
    path = root / DATASET / str(expected_source) / slot
    stage = None
    try:
        with transaction.atomic(using=connection.alias):
            actual = _get_cluster_id(connection)
            if not actual or UUID(actual) != expected_source:
                raise ValueError("Controller INSTALL_UUID is missing or does not match --expected-source")
            if path.exists():
                return path, verify_snapshot(path), "existing"
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            stage = Path(mkdtemp(prefix=".stage-", dir=path.parent))
            rows = _write_snapshot(connection, stage, batch_size)
        manifest = {
            "dataset": DATASET,
            "schema_version": 1,
            "source_uuid": str(expected_source),
            "slot": slot,
            "observed_at": observed.isoformat(),
            "rows": rows,
            "file": "data.parquet",
            "sha256": _digest(stage / "data.parquet"),
        }
        _check_file(stage, manifest)
        (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        try:
            stage.rename(path)  # Same filesystem; a non-empty committed directory cannot be replaced.
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            return path, verify_snapshot(path), "existing"
        return path, manifest, "published"
    finally:
        if stage is not None and stage.exists():
            shutil.rmtree(stage)
