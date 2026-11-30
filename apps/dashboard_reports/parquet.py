"""Materialize dashboard reporting tables from one committed Controller generation."""

from itertools import batched
from uuid import UUID

import duckdb
from django.conf import settings
from django.db import connection, transaction

from apps.analytics.parquet_generation import generation_path, load_manifest, open_dataset
from apps.dashboard_reports.job_definition import DASHBOARD_COLUMNS, DASHBOARD_JOB_STATUSES, serialize_dashboard_record
from apps.dashboard_reports.models import JobData
from apps.dashboard_reports.tasks import _assemble_dashboard_job
from apps.tasks.task_groups import get_feature_enabled_from_db

JOBS = "controller.unified_jobs_dashboard"
HOSTS = "controller.job_host_summary_service"


def _jobs(path, manifest):
    # Fail before modifying the projection if either required artifact is missing or corrupt.
    required = {
        JOBS: set(DASHBOARD_COLUMNS) - {"launched_by_username"},
        HOSTS: {"id", "job_remote_id", "host_remote_id", "host_name"},
    }
    for dataset, columns in required.items():
        file = open_dataset(path, manifest, dataset)
        missing = columns.difference(file.schema_arrow.names)
        if missing or not manifest["datasets"][dataset]["windowed"]:
            raise ValueError(f"Invalid dashboard input {dataset}; missing columns: {sorted(missing)}")

    # Aggregate by job before passing summaries to the dashboard's replace-by-job helper.
    # A single job's hosts can span any number of source Parquet row groups.
    with duckdb.connect(":memory:") as db:
        db.execute("SET TimeZone='UTC'")
        cursor = db.execute(
            """
            SELECT j.*, h.summaries
              FROM read_parquet(?) j
              LEFT JOIN (
                  SELECT job_remote_id,
                         list(struct_pack(id := id, host_id := host_remote_id, host_name := host_name)) AS summaries
                    FROM read_parquet(?) GROUP BY job_remote_id
              ) h ON h.job_remote_id = j.id
             WHERE j.status IN (SELECT unnest(?))
             ORDER BY j.id
            """,
            [str(path / f"{JOBS}.parquet"), str(path / f"{HOSTS}.parquet"), list(DASHBOARD_JOB_STATUSES)],
        )
        for batch in cursor.to_arrow_reader(256):
            for row in batch.to_pylist():
                serialize_dashboard_record(row)
                job = _assemble_dashboard_job(row)
                job["host_summaries"] = row["summaries"] or []
                if len(job["host_summaries"]) != job["num_hosts"]:
                    raise ValueError(f"Incomplete host summaries for job {job['id']}")
                yield job


def project_dashboard(generation):
    if not get_feature_enabled_from_db("DASHBOARD_COLLECTION", raise_errors=True):
        raise ValueError("Dashboard collection is disabled")
    path = generation_path(generation)
    manifest = load_manifest(path)
    expected = getattr(settings, "POC_ANALYTICS_SOURCE_UUID", None)
    # JobData is keyed by Controller job ID, not (source, job ID).
    if not expected or UUID(manifest["source"]) != UUID(str(expected)):
        raise ValueError("Dashboard generation does not match POC_ANALYTICS_SOURCE_UUID")

    jobs = hosts = skipped = 0
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('parquet-dashboard-projection'))")
        for page in batched(_jobs(path, manifest), 256):
            prior = JobData.objects.in_bulk([job["id"] for job in page], field_name="job_id")
            for job in page:
                old = prior.get(job["id"])
                if old and old.awx_modified and job["modified"] and old.awx_modified > job["modified"]:
                    skipped += 1
                    continue
                # Public Parquet excludes usernames. Do not clear an existing attribution on replay,
                # or assume that a Controller user ID equals a local user PK.
                if old and job["launched_by_id"] is not None and old.launched_by_id == job["launched_by_id"]:
                    job["launched_by_username"] = old.launched_by_username
                JobData.create_or_update_from_awx(job)
                jobs += 1
                hosts += len(job["host_summaries"])
    return {
        "generation": str(generation),
        "jobs_projected": jobs,
        "host_summaries": hosts,
        "newer_jobs_skipped": skipped,
    }
