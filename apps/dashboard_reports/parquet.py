"""Materialize dashboard reporting tables from committed Controller generations."""

import logging
import re
from datetime import datetime
from itertools import batched
from uuid import UUID

import duckdb
from django.conf import settings
from django.db import connection, transaction

from apps.analytics.parquet_generation import generation_path, load_manifest, open_dataset, store_root
from apps.dashboard_reports.job_definition import (
    DASHBOARD_COLUMNS,
    DASHBOARD_JOB_STATUSES,
    OPTIONAL_DASHBOARD_COLUMNS,
    serialize_dashboard_record,
)
from apps.dashboard_reports.models import JobData
from apps.dashboard_reports.tasks import _assemble_dashboard_job
from apps.tasks.task_groups import get_feature_enabled_from_db

logger = logging.getLogger(__name__)

_SAFE_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(, [A-Za-z_][A-Za-z0-9_]*)*")

JOBS = "controller.unified_jobs_dashboard"
HOSTS = "controller.job_host_summary_service"


def _jobs(path, manifest, since: datetime | None = None, until: datetime | None = None):
    # Fail before modifying the projection if either required artifact is missing or corrupt.
    required = {
        JOBS: set(DASHBOARD_COLUMNS) - set(OPTIONAL_DASHBOARD_COLUMNS) - {"launched_by_username"},
        HOSTS: {"id", "job_remote_id", "host_remote_id", "host_name"},
    }
    for dataset, columns in required.items():
        file = open_dataset(path, manifest, dataset)
        missing = columns.difference(file.schema_arrow.names)
        if missing or not manifest["datasets"][dataset]["windowed"]:
            raise ValueError(f"Invalid dashboard input {dataset}; missing columns: {sorted(missing)}")

    # Aggregate by job before passing summaries to the dashboard's replace-by-job helper.
    # A single job's hosts can span any number of source Parquet row groups.
    query = """
            SELECT j.*, h.summaries
              FROM read_parquet(?) j
              LEFT JOIN (
                  SELECT job_remote_id,
                         list(struct_pack(id := id, host_id := host_remote_id, host_name := host_name)) AS summaries
                    FROM read_parquet(?) GROUP BY job_remote_id
              ) h ON h.job_remote_id = j.id
             WHERE j.status IN (SELECT unnest(?))
            """
    params = [str(path / f"{JOBS}.parquet"), str(path / f"{HOSTS}.parquet"), list(DASHBOARD_JOB_STATUSES)]
    if since is not None:
        query += " AND j.finished >= ?"
        params.append(since)
    if until is not None:
        query += " AND j.finished < ?"
        params.append(until)
    query += " ORDER BY j.id"
    with duckdb.connect(":memory:") as db:
        db.execute("SET TimeZone='UTC'")
        cursor = db.execute(query, params)
        for batch in cursor.to_arrow_reader(256):
            for row in batch.to_pylist():
                serialize_dashboard_record(row)
                job = _assemble_dashboard_job(row)
                job["host_summaries"] = row["summaries"] or []
                if len(job["host_summaries"]) != job["num_hosts"]:
                    raise ValueError(f"Incomplete host summaries for job {job['id']}")
                yield job


def expected_source() -> UUID:
    """Return the bound Controller source, or raise when the POC is not configured."""
    expected = getattr(settings, "POC_ANALYTICS_SOURCE_UUID", None)
    if not expected:
        # JobData is keyed by Controller job ID, not (source, job ID); projecting a generation
        # from another Controller would silently overwrite rows.
        raise ValueError("Configure METRICS_SERVICE_POC_ANALYTICS_SOURCE_UUID for POC dashboard projections")
    return UUID(str(expected))


def uncovered_ranges(since: datetime, until: datetime, windows) -> list[tuple[datetime, datetime]]:
    """Return the ``[start, end)`` intervals of ``[since, until)`` not covered by ``windows``.

    ``windows`` are ``(start, end)`` intervals of committed generations, clipped to the requested
    range. Internal holes and partial bounds are both reported.
    """
    clipped = sorted(
        (max(start, since), min(end, until)) for start, end in windows if max(start, since) < min(end, until)
    )
    missing = []
    cursor = since
    for start, end in clipped:
        if start > cursor:
            missing.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < until:
        missing.append((cursor, until))
    return missing


def iter_committed_generations(since: datetime | None, until: datetime | None):
    """Yield ``(generation, manifest)`` for committed generations overlapping ``[since, until)``.

    Only generations whose manifest ``source`` matches ``POC_ANALYTICS_SOURCE_UUID`` are yielded;
    callers projecting different sources would corrupt shared job-id keys. ``None`` bounds are
    unbounded. Generations are yielded oldest first so a later projection of the same job wins.
    In-progress staging directories and non-generation entries are ignored.
    """
    source = expected_source()
    root = store_root()
    if not root.is_dir():
        return
    candidates = []
    for item in root.iterdir():
        if not item.is_dir() or item.name.startswith("."):
            continue
        try:
            generation = UUID(item.name)
        except ValueError:
            continue
        manifest = load_manifest(item)
        if UUID(str(manifest.get("source"))) != source:
            continue
        gen_since = datetime.fromisoformat(manifest["since"])
        gen_until = datetime.fromisoformat(manifest["until"])
        if since is not None and gen_until <= since:
            continue
        if until is not None and gen_since >= until:
            continue
        candidates.append((gen_since, gen_until, generation, manifest))
    candidates.sort(key=lambda row: (row[1], row[0], str(row[2])))
    for _, _, generation, manifest in candidates:
        yield generation, manifest


def project_generations(since: datetime, until: datetime) -> dict:
    """Project the committed generations covering ``[since, until)``, oldest first.

    The requested window must be fully covered by committed generation windows (an internal
    hole, a partial leading bound or a partial trailing bound all fail the call before any
    write). Jobs outside ``[since, until)`` are never written. Each generation is written in
    its own transaction; on the first failure the remaining generations are not attempted and
    earlier projections stay committed. The returned dict reports what was projected and
    carries ``error``/``uncovered``/``failed_generation`` on failure.
    """
    totals = {
        "generations_projected": 0,
        "jobs_projected": 0,
        "jobs_with_host_summaries": 0,
        "host_summaries": 0,
        "newer_jobs_skipped": 0,
        "jobs_added": 0,
        "jobs_updated": 0,
        "jobs_refreshed": 0,
        "generations": [],
        "failed_generation": None,
        "error": None,
        "uncovered": [],
        "synced_until": None,
    }
    generations = list(iter_committed_generations(since, until))
    missing = uncovered_ranges(
        since,
        until,
        [
            (datetime.fromisoformat(manifest["since"]), datetime.fromisoformat(manifest["until"]))
            for _, manifest in generations
        ],
    )
    if missing:
        totals["uncovered"] = [{"since": start.isoformat(), "until": end.isoformat()} for start, end in missing]
        totals["error"] = (
            "Committed generations do not cover the requested window; "
            f"uncovered: {', '.join(f'[{start.isoformat()}, {end.isoformat()})' for start, end in missing)}. "
            "Collect the missing Controller windows and re-run; nothing was written."
        )
        return totals
    for generation, manifest in generations:
        try:
            result = project_dashboard(generation, since=since, until=until)
        except Exception as exc:
            logger.exception("POC dashboard projection failed for generation %s", generation)
            totals["failed_generation"] = str(generation)
            totals["error"] = f"Projection of generation {generation} failed: {exc}"
            return totals
        totals["generations_projected"] += 1
        totals["jobs_projected"] += result["jobs_projected"]
        totals["jobs_with_host_summaries"] += result["jobs_with_host_summaries"]
        totals["host_summaries"] += result["host_summaries"]
        totals["newer_jobs_skipped"] += result["newer_jobs_skipped"]
        totals["jobs_added"] += result["jobs_added"]
        totals["jobs_updated"] += result["jobs_updated"]
        totals["jobs_refreshed"] += result["jobs_refreshed"]
        totals["generations"].append(str(generation))
        totals["synced_until"] = datetime.fromisoformat(manifest["until"]).isoformat()
    return totals


def _distinct_from_dashboard(path, manifest, columns: str, ids, where_column: str, chunk_size: int = 5000):
    """Return rows of ``columns`` from the dashboard jobs dataset filtered to ``ids``."""
    # Identifiers are internal constants (never user input); validate to keep the SQL static.
    if not _SAFE_IDENTIFIER.fullmatch(columns) or not _SAFE_IDENTIFIER.fullmatch(where_column):
        raise ValueError("Unsafe SQL identifier in _distinct_from_dashboard")
    open_dataset(path, manifest, JOBS)  # raises on missing or corrupt files
    rows = []
    ids_list = list(ids)
    file = str(path / f"{JOBS}.parquet")
    with duckdb.connect(":memory:") as db:
        for start in range(0, len(ids_list), chunk_size):
            chunk = ids_list[start : start + chunk_size]
            if not chunk:
                continue
            rows.extend(
                db.execute(
                    f"SELECT DISTINCT {columns} FROM read_parquet(?) WHERE {where_column} IN (SELECT unnest(?))",  # noqa: S608 - identifiers validated against _SAFE_IDENTIFIER
                    [file, chunk],
                ).fetchall()
            )
    return rows


def organization_names_from_generations(org_ids) -> dict[int, str]:
    """Return ``{organization_id: organization_name}`` for ``org_ids`` from committed generations.

    Never reads Controller. The newest overlapping generation wins for a renamed organization.
    """
    wanted = set(org_ids)
    names: dict[int, str] = {}
    for generation, manifest in reversed(list(iter_committed_generations(None, None))):
        if wanted <= names.keys():
            break
        path = generation_path(generation)
        for org_id, name in _distinct_from_dashboard(
            path, manifest, "organization_id, organization_name", wanted, "organization_id"
        ):
            if org_id is not None and name:
                names.setdefault(org_id, name)
    return names


def job_types_from_generations(job_ids) -> dict[int, str]:
    """Return ``{job_id: model}`` for ``job_ids`` from committed generations. Never reads Controller."""
    wanted = {job_id for job_id in job_ids if isinstance(job_id, int) and not isinstance(job_id, bool)}
    models: dict[int, str] = {}
    if not wanted:
        return models
    for generation, manifest in reversed(list(iter_committed_generations(None, None))):
        if wanted <= models.keys():
            break
        path = generation_path(generation)
        for job_id, model in _distinct_from_dashboard(path, manifest, "id, model", wanted, "id"):
            if job_id is not None and isinstance(model, str) and model.strip():
                models.setdefault(job_id, model)
    return models


def project_dashboard(generation, since: datetime | None = None, until: datetime | None = None):
    if not get_feature_enabled_from_db("DASHBOARD_COLLECTION", raise_errors=True):
        raise ValueError("Dashboard collection is disabled")
    path = generation_path(generation)
    manifest = load_manifest(path)
    expected = expected_source()
    # JobData is keyed by Controller job ID, not (source, job ID).
    if UUID(manifest["source"]) != expected:
        raise ValueError("Dashboard generation does not match POC_ANALYTICS_SOURCE_UUID")

    jobs = hosts = skipped = added = updated = refreshed = with_host_summaries = 0
    with transaction.atomic():
        with connection.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('parquet-dashboard-projection'))")
        for page in batched(_jobs(path, manifest, since, until), 256):
            prior = JobData.objects.in_bulk([job["id"] for job in page], field_name="job_id")
            for job in page:
                old = prior.get(job["id"])
                # Never overwrite a stored row with older or undated data: only a strictly newer
                # modified timestamp may replace it. A missing modified cannot prove the incoming
                # row is newer, so the stored row wins.
                if old and old.awx_modified and (job["modified"] is None or old.awx_modified > job["modified"]):
                    skipped += 1
                    continue
                # Public Parquet excludes usernames. Do not clear an existing attribution on replay,
                # or assume that a Controller user ID equals a local user PK. The username is kept
                # only when the launcher identity matches; a different or missing launcher writes
                # the incoming value so a stale name is never retained for the wrong user.
                if old and job["launched_by_id"] is not None and old.launched_by_id == job["launched_by_id"]:
                    job["launched_by_username"] = old.launched_by_username
                if old is not None:
                    refreshed += 1
                    if old.launch_type is None and job.get("launch_type") is not None:
                        updated += 1
                else:
                    added += 1
                JobData.create_or_update_from_awx(job)
                jobs += 1
                hosts += len(job["host_summaries"])
                if job["host_summaries"]:
                    with_host_summaries += 1
    return {
        "generation": str(generation),
        "jobs_projected": jobs,
        "host_summaries": hosts,
        "jobs_with_host_summaries": with_host_summaries,
        "newer_jobs_skipped": skipped,
        "jobs_added": added,
        "jobs_updated": updated,
        "jobs_refreshed": refreshed,
    }
