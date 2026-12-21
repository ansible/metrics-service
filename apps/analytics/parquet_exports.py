"""Build destination-specific artifacts from one committed generation, without Controller access."""

import csv
import errno
import io
import json
import shutil
import tarfile
from datetime import datetime
from pathlib import Path
from tempfile import mkdtemp
from uuid import UUID, uuid4

from metrics_utility.anonymized_rollups import anonymize_rollups

from apps.analytics.parquet_generation import load_manifest, open_dataset
from apps.analytics.parquet_pilot import _digest
from apps.analytics.registry import get_entry
from apps.core.json_utils import to_jsonable
from apps.tasks.collectors.collect_daily_metrics import _get_daily_collectors
from apps.tasks.collectors.collect_hourly_metrics import _get_hourly_collectors
from apps.tasks.collectors.collect_snapshot_metrics import _get_snapshot_collectors

# Versioned members registered by awx.main.analytics.collectors. No other raw data leaves for HCC.
JSON_MEMBERS = {
    "config": "1.6",
    "counts": "1.2",
    "org_counts": "1.0",
    "cred_type_counts": "1.0",
    "inventory_counts": "1.2",
    "projects_by_scm_type": "1.0",
    "instance_info": "1.3",
    "query_info": "1.0",
}
CSV_MEMBERS = {
    "controller.events_table": "1.5",
    "hcc.unified_jobs_table": "1.4",
    "controller.unified_job_template_table": "1.1",
    "hcc.workflow_job_node_table": "1.0",
    "controller.workflow_job_template_node_table": "1.0",
    "hcc.host_metric_table": "1.0",
    "controller.host_metric_summary_monthly_table": "1.0",
}
HCC_CONFIG_FIELDS = [
    "platform",
    "install_uuid",
    "instance_uuid",
    "tower_url_base",
    "tower_version",
    "license_type",
    "license_date",
    "subscription_name",
    "sku",
    "support_level",
    "usage",
    "product_name",
    "valid_key",
    "satellite",
    "pool_id",
    "subscription_id",
    "account_number",
    "current_instances",
    "automated_instances",
    "automated_since",
    "trial",
    "grace_period_remaining",
    "compliant",
    "date_warning",
    "date_expired",
    "subscription_usage_model",
    "free_instances",
    "total_licensed_instances",
    "license_expiry",
    "pendo_tracking",
    "authentication_backends",
    "logging_aggregators",
    "external_logger_enabled",
    "external_logger_type",
]
ROLLUPS = {
    "events_modules_rollup": "main_jobevent_service",
    "execution_environments_rollup": "execution_environments",
    "jobs_rollup": "unified_jobs_dashboard",
    "job_host_summary_rollup": "job_host_summary_service",
    "credentials_rollup": "credentials_service",
    "table_metadata_rollup": "table_metadata",
    "controller_version_rollup": "controller_version_service",
    "feature_flags_rollup": "feature_flags_service",
    "indirect_managed_nodes_rollup": "main_indirectmanagednodeaudit",
}


def anonymized(path, manifest):
    registry = {**_get_hourly_collectors(), **_get_snapshot_collectors(), **_get_daily_collectors()}
    rollups = {}
    for arg, dataset in ROLLUPS.items():
        name = f"controller.{dataset}"
        processor = registry[get_entry(name).collector_type]["rollup_processor"]()
        # These production processors aggregate/deduplicate across a frame. Keep the window small for this POC.
        frame = open_dataset(path, manifest, name).read().to_pandas()
        rollups[arg] = processor.base(processor.prepare(frame))["json"]
    return to_jsonable(anonymize_rollups(**rollups))


def _json_bytes(value):
    return json.dumps(value, allow_nan=False).encode()


def _archive(path, members):
    with tarfile.open(path, "w:gz") as tar:
        versions = {name: version for name, (version, _) in members.items()}
        for name, content in [(n, data) for n, (_, data) in members.items()] + [
            ("manifest.json", _json_bytes(versions))
        ]:
            info = tarfile.TarInfo("./" + name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))


def _cell(value):
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, list):
        # Controller workflow edge lists are PostgreSQL integer arrays.
        return "{" + ",".join(str(int(item)) for item in value) + "}"
    return value


def _parts(file, max_bytes=8 * 1024 * 1024):
    line = io.StringIO(newline="")
    writer = csv.writer(line, quoting=csv.QUOTE_NOTNULL, lineterminator="\n")

    def encode(values):
        line.seek(0)
        line.truncate()
        writer.writerow(values)
        return line.getvalue().encode()

    header = encode(file.schema_arrow.names)
    part = bytearray(header)
    for batch in file.iter_batches(batch_size=2048):
        for row in batch.to_pylist():
            record = encode([_cell(x) for x in row.values()])
            if len(header) + len(record) > max_bytes:
                raise ValueError("One HCC record exceeds the archive part limit")
            if len(part) + len(record) > max_bytes:
                yield bytes(part)
                part = bytearray(header)
            part.extend(record)
    if len(part) > len(header):
        yield bytes(part)


def _hcc_archives(path, manifest, stage):
    documents = {
        key: json.loads(open_dataset(path, manifest, f"controller.{key}").read()["document"][0].as_py())
        for key in JSON_MEMBERS
    }
    cfg = documents["config"]
    cfg["tower_url_base"] = cfg.pop("controller_url_base")
    cfg["tower_version"] = cfg.pop("controller_version")
    documents["config"] = {key: cfg[key] for key in HCC_CONFIG_FIELDS}
    if str(UUID(cfg["install_uuid"])) != manifest["source"]:
        raise ValueError("Stored config does not match generation identity")
    prefix = f"{UUID(cfg['instance_uuid'])}-{datetime.fromisoformat(manifest['until']):%Y-%m-%d-%H%M%S%z}"
    members = {f"{key}.json": (v, _json_bytes(documents[key])) for key, v in JSON_MEMBERS.items()}
    _archive(stage / f"{prefix}-0.tar.gz", members)
    ordinal = 0
    for name, version in CSV_MEMBERS.items():
        for content in _parts(open_dataset(path, manifest, name)):
            ordinal += 1
            _archive(
                stage / f"{prefix}-{ordinal}.tar.gz",
                {
                    name.split(".")[1] + ".csv": (version, content),
                    "config.json": members["config.json"],
                },
            )


def prepare(path, destination):
    manifest = load_manifest(path)
    root = path.parent / ".outbox" / path.name
    root.mkdir(exist_ok=True, parents=True, mode=0o700)
    output = root / destination
    if output.exists():
        return output
    stage = Path(mkdtemp(dir=root, prefix=".prepare-"))
    try:
        if destination == "hcc":
            _hcc_archives(path, manifest, stage)
        elif destination == "segment":
            (stage / "segment.json").write_bytes(_json_bytes(anonymized(path, manifest)))
        else:
            raise ValueError("Unknown destination")
        metadata = {
            "generation": path.name,
            "anonymous_id": str(uuid4()),
            "files": {file.name: _digest(file) for file in sorted(stage.iterdir())},
        }
        (stage / "index.json").write_text(json.dumps(metadata, indent=2))
        try:
            stage.rename(output)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
        return output
    finally:
        if stage.exists():
            shutil.rmtree(stage)
