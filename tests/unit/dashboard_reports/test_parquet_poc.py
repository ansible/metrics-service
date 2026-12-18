# ruff: noqa: E402 -- skip the optional Parquet dependencies before importing the projector.
# Unit tests for the Parquet POC dashboard projection paths
#
# In POC mode (POC_PARQUET_DASHBOARD or POC_PARQUET_ROLLUPS) the dashboard task entrypoints project committed
# Parquet generations into service Postgres instead of reading Controller, with no
# fallback to Controller. These tests build synthetic generations on disk and run the
# real projector and task code against them.

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")
pytest.importorskip("duckdb")
pytest.importorskip("metrics_utility.library.collectors.row_batches")

from apps.analytics.source_settings import dashboard_from_parquet
from apps.dashboard_reports.models import DashboardTelemetry, JobData, JobHostSummary, TemplateMetadata
from apps.dashboard_reports.parquet import (
    HOSTS,
    JOBS,
    iter_committed_generations,
    project_dashboard,
    project_generations,
    uncovered_ranges,
)
from apps.dashboard_reports.tasks import (
    backfill_dashboard_job_types,
    backfill_dashboard_organization_names,
    cleanup_dashboard_reports_old_data,
    collect_dashboard_reports_data,
    collect_dashboard_reports_initial_data,
    get_retention_days,
    sync_dashboard_job_records,
    sync_dashboard_on_demand,
    update_dashboard_job_definition,
)

TASK_MODULE = "apps.dashboard_reports.tasks"

SOURCE = UUID("11111111-2222-3333-4444-555555555555")
OTHER_SOURCE = UUID("99999999-8888-7777-6666-555555555555")

TS = datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
SINCE = TS - timedelta(hours=2)
UNTIL = TS + timedelta(hours=2)

JOBS_SCHEMA = pa.schema(
    [
        ("id", pa.int64()),
        ("name", pa.string()),
        ("model", pa.string()),
        ("unified_job_template_id", pa.int64()),
        ("organization_id", pa.int64()),
        ("organization_name", pa.string()),
        ("organization_ansible_id", pa.string()),
        ("started", pa.timestamp("us", tz="UTC")),
        ("finished", pa.timestamp("us", tz="UTC")),
        ("status", pa.string()),
        ("launch_type", pa.string()),
        ("elapsed", pa.float64()),
        ("launched_by_id", pa.int64()),
        ("project_id", pa.int64()),
        ("project_name", pa.string()),
        ("created", pa.timestamp("us", tz="UTC")),
        ("modified", pa.timestamp("us", tz="UTC")),
        ("label_ids", pa.string()),
        ("num_hosts", pa.int64()),
    ]
)

HOSTS_SCHEMA = pa.schema(
    [
        ("id", pa.int64()),
        ("job_remote_id", pa.int64()),
        ("host_remote_id", pa.int64()),
        ("host_name", pa.string()),
    ]
)


def _job_row(
    job_id,
    *,
    modified,
    finished=TS,
    name="template",
    model="job",
    status="successful",
    launch_type="manual",
    launched_by_id=42,
    org_id=7,
    org_name="Org Seven",
    org_ansible_id="11111111-2222-3333-4444-555555555555",
    num_hosts=0,
    project_name=None,
    label_ids=None,
):
    return {
        "id": job_id,
        "name": name,
        "model": model,
        "unified_job_template_id": 9000 + job_id,
        "organization_id": org_id,
        "organization_name": org_name,
        "organization_ansible_id": org_ansible_id,
        "started": finished - timedelta(hours=1),
        "finished": finished,
        "status": status,
        "launch_type": launch_type,
        "elapsed": 12.5,
        "launched_by_id": launched_by_id,
        "project_id": 500 + job_id,
        "project_name": project_name if project_name is not None else f"project-{job_id}",
        "created": finished - timedelta(days=1),
        "modified": modified,
        "label_ids": label_ids,
        "num_hosts": num_hosts,
    }


def _host_row(host_id, job_id):
    return {"id": host_id, "job_remote_id": job_id, "host_remote_id": 10000 + host_id, "host_name": f"host-{host_id}"}


def _write_generation(store, generation, *, source, since, until, jobs, hosts, tamper=None):
    path = Path(store) / generation
    path.mkdir(parents=True, exist_ok=True)
    datasets = {}
    for name, rows, schema in ((JOBS, jobs, JOBS_SCHEMA), (HOSTS, hosts, HOSTS_SCHEMA)):
        table = pa.Table.from_pylist(rows, schema=schema)
        file = path / f"{name}.parquet"
        pq.write_table(table, file)
        datasets[name] = {
            "shape": "table",
            "rows": len(rows),
            "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
            "windowed": True,
        }
    if tamper:
        datasets[tamper]["sha256"] = "0" * 64
    manifest = {
        "generation": str(generation),
        "source": str(source),
        "since": since.isoformat(),
        "until": until.isoformat(),
        "observed_at": datetime.now(UTC).isoformat(),
        "datasets": datasets,
    }
    (path / "manifest.json").write_text(json.dumps(manifest))
    return str(generation)


def _gen(n=1):
    return f"00000000-0000-4000-8000-{n:012d}"


@pytest.fixture
def poc(tmp_path, settings):
    settings.FEATURE = {**settings.FEATURE, "DASHBOARD_COLLECTION": True}
    settings.POC_PARQUET_DASHBOARD = True
    settings.POC_ANALYTICS_STORE = str(tmp_path)
    settings.POC_ANALYTICS_SOURCE_UUID = str(SOURCE)
    return tmp_path


@pytest.fixture
def no_controller(monkeypatch):
    """Fail the test if any code path reaches Controller."""

    def _boom(*args, **kwargs):
        raise AssertionError("Controller must not be read in Parquet POC mode")

    monkeypatch.setattr(f"{TASK_MODULE}.get_db_connection", _boom)
    monkeypatch.setattr(f"{TASK_MODULE}.fetch_retention_settings", _boom)
    monkeypatch.setattr(f"{TASK_MODULE}.fetch_organizations", _boom)
    monkeypatch.setattr(f"{TASK_MODULE}.fetch_job_types_for_ids", _boom)


def _stored_job(job_id, *, awx_modified, username="alice", launched_by_id=42, status="successful", finished=TS):
    """Create a JobData row as the legacy path would have stored it."""
    JobData.create_or_update_from_awx(
        {
            "id": job_id,
            "name": "template",
            "unified_job_template_id": 9000 + job_id,
            "organization_id": 7,
            "organization_name": "Org Seven",
            "started": finished - timedelta(hours=1),
            "finished": finished,
            "status": status,
            "elapsed": 12.5,
            "launched_by_id": launched_by_id,
            "launched_by_username": username,
            "project_id": 500 + job_id,
            "project_name": f"project-{job_id}",
            "created": TS - timedelta(days=1),
            "modified": awx_modified,
            "labels": [],
            "host_summaries": [],
            "num_hosts": 0,
            "job_type": "job",
            "launch_type": "manual",
        }
    )
    return JobData.objects.get(job_id=job_id)


@pytest.mark.unit
class TestDashboardFromParquet:
    def test_disabled_by_default(self):
        assert dashboard_from_parquet() is False

    def test_enabled_with_dashboard_flag(self, settings):
        settings.POC_PARQUET_DASHBOARD = True
        assert dashboard_from_parquet() is True

    def test_enabled_with_rollups_flag(self, settings):
        settings.POC_PARQUET_ROLLUPS = True
        assert dashboard_from_parquet() is True

    def test_uncovered_ranges_detects_holes_and_partial_bounds(self):
        since, mid, until = TS - timedelta(hours=3), TS - timedelta(hours=1), TS + timedelta(hours=1)
        assert uncovered_ranges(since, until, []) == [(since, until)]
        assert uncovered_ranges(since, until, [(since, mid), (mid + timedelta(hours=1), until)]) == [
            (mid, mid + timedelta(hours=1))
        ]
        assert uncovered_ranges(since, until, [(since, until - timedelta(hours=1))]) == [
            (until - timedelta(hours=1), until)
        ]
        assert uncovered_ranges(since, until, [(since - timedelta(hours=1), until)]) == []


@pytest.mark.django_db
@pytest.mark.unit
class TestProjectDashboard:
    def test_projects_terminal_jobs_and_host_summaries(self, poc):
        jobs = [
            _job_row(1, modified=TS, status="successful", num_hosts=2),
            _job_row(2, modified=TS, status="failed", num_hosts=0, launch_type="scheduled", launched_by_id=None),
            _job_row(3, modified=TS, status="running", num_hosts=0),  # excluded: not terminal
        ]
        hosts = [_host_row(101, 1), _host_row(102, 1)]
        gen = _write_generation(poc, _gen(1), source=SOURCE, since=SINCE, until=UNTIL, jobs=jobs, hosts=hosts)

        result = project_dashboard(UUID(gen))

        assert result["jobs_projected"] == 2
        assert result["jobs_added"] == 2
        assert result["jobs_updated"] == 0
        assert result["jobs_with_host_summaries"] == 1
        assert result["host_summaries"] == 2
        stored = JobData.objects.get(job_id=1)
        assert stored.status == "successful"
        assert stored.launched_by_username is None  # public Parquet carries no username
        assert stored.job_type == "job"
        assert stored.organization_name == "Org Seven"
        assert str(stored.organization_ansible_id) == "11111111-2222-3333-4444-555555555555"
        assert JobHostSummary.objects.filter(job_data=stored).count() == 2
        # The running job was skipped by the dashboard definition.
        assert not JobData.objects.filter(job_id=3).exists()
        # Unknown launcher: non-manual job gets no launcher identity at all.
        assert JobData.objects.get(job_id=2).launched_by_id is None

    def test_preserves_username_for_same_launcher_identity(self, poc):
        old = _stored_job(10, awx_modified=TS - timedelta(hours=3), username="alice", launched_by_id=42)
        jobs = [_job_row(10, modified=TS, launched_by_id=42)]
        gen = _write_generation(poc, _gen(2), source=SOURCE, since=SINCE, until=UNTIL, jobs=jobs, hosts=[])

        result = project_dashboard(UUID(gen))

        assert result["jobs_projected"] == 1
        assert JobData.objects.get(job_id=10).launched_by_username == "alice"

    def test_does_not_retain_username_when_launcher_identity_differs(self, poc):
        _stored_job(11, awx_modified=TS - timedelta(hours=3), username="alice", launched_by_id=42)
        jobs = [_job_row(11, modified=TS, launched_by_id=43)]  # different launcher
        gen = _write_generation(poc, _gen(3), source=SOURCE, since=SINCE, until=UNTIL, jobs=jobs, hosts=[])

        project_dashboard(UUID(gen))

        stored = JobData.objects.get(job_id=11)
        assert stored.launched_by_id == 43
        assert stored.launched_by_username is None  # never retained for the wrong identity

    def test_skips_incoming_row_older_than_stored_row(self, poc):
        _stored_job(12, awx_modified=TS, username="alice")
        jobs = [_job_row(12, modified=TS - timedelta(hours=1), status="failed")]
        gen = _write_generation(poc, _gen(4), source=SOURCE, since=SINCE, until=UNTIL, jobs=jobs, hosts=[])

        result = project_dashboard(UUID(gen))

        assert result["newer_jobs_skipped"] == 1
        assert result["jobs_projected"] == 0
        stored = JobData.objects.get(job_id=12)
        assert stored.status == "successful"  # untouched
        assert stored.launched_by_username == "alice"

    def test_missing_modified_incoming_never_overwrites_dated_stored_row(self, poc):
        _stored_job(13, awx_modified=TS)
        jobs = [_job_row(13, modified=None, status="failed")]
        gen = _write_generation(poc, _gen(5), source=SOURCE, since=SINCE, until=UNTIL, jobs=jobs, hosts=[])

        result = project_dashboard(UUID(gen))

        assert result["newer_jobs_skipped"] == 1
        assert JobData.objects.get(job_id=13).status == "successful"

    def test_equal_modified_is_reprojected(self, poc):
        _stored_job(14, awx_modified=TS, username="alice")
        jobs = [_job_row(14, modified=TS, launched_by_id=42)]
        gen = _write_generation(poc, _gen(6), source=SOURCE, since=SINCE, until=UNTIL, jobs=jobs, hosts=[])

        result = project_dashboard(UUID(gen))

        assert result["jobs_projected"] == 1
        assert result["jobs_refreshed"] == 1

    def test_source_mismatch_rejected_before_writing(self, poc):
        gen = _write_generation(
            poc, _gen(7), source=OTHER_SOURCE, since=SINCE, until=UNTIL, jobs=[_job_row(20, modified=TS)], hosts=[]
        )

        with pytest.raises(ValueError, match="POC_ANALYTICS_SOURCE_UUID"):
            project_dashboard(UUID(gen))

        assert not JobData.objects.filter(job_id=20).exists()

    def test_corrupt_generation_rejected_before_writing(self, poc):
        gen = _write_generation(
            poc,
            _gen(8),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(21, modified=TS)],
            hosts=[],
            tamper=JOBS,
        )

        with pytest.raises(ValueError, match="Checksum"):
            project_dashboard(UUID(gen))

        assert not JobData.objects.filter(job_id=21).exists()


@pytest.mark.django_db
@pytest.mark.unit
class TestProjectGenerations:
    def test_projects_oldest_first_so_newer_generation_wins(self, poc):
        jobs_v1 = [_job_row(30, modified=TS, project_name="old-name")]
        jobs_v2 = [_job_row(30, modified=TS + timedelta(hours=1), project_name="new-name")]
        _write_generation(poc, _gen(11), source=SOURCE, since=SINCE, until=TS, jobs=jobs_v1, hosts=[])
        _write_generation(poc, _gen(12), source=SOURCE, since=TS, until=UNTIL, jobs=jobs_v2, hosts=[])

        outcome = project_generations(SINCE, UNTIL)

        assert outcome["error"] is None
        assert outcome["generations_projected"] == 2
        assert outcome["jobs_projected"] == 2
        assert JobData.objects.get(job_id=30).project_name == "new-name"

    def test_internal_hole_fails_without_writing(self, poc):
        hole_start = TS
        _write_generation(
            poc, _gen(110), source=SOURCE, since=SINCE, until=hole_start, jobs=[_job_row(31, modified=SINCE)], hosts=[]
        )
        _write_generation(
            poc,
            _gen(111),
            source=SOURCE,
            since=hole_start + timedelta(hours=1),
            until=UNTIL,
            jobs=[_job_row(32, modified=hole_start + timedelta(hours=1))],
            hosts=[],
        )

        outcome = project_generations(SINCE, UNTIL)

        assert outcome["error"] is not None
        assert outcome["uncovered"] == [
            {"since": hole_start.isoformat(), "until": (hole_start + timedelta(hours=1)).isoformat()}
        ]
        assert outcome["generations_projected"] == 0
        assert not JobData.objects.exists()

    def test_partial_trailing_bound_fails_without_writing(self, poc):
        _write_generation(
            poc, _gen(112), source=SOURCE, since=SINCE, until=TS, jobs=[_job_row(33, modified=SINCE)], hosts=[]
        )

        outcome = project_generations(SINCE, UNTIL)

        assert outcome["error"] is not None
        assert outcome["uncovered"] == [{"since": TS.isoformat(), "until": UNTIL.isoformat()}]
        assert not JobData.objects.exists()

    def test_partial_leading_bound_fails_without_writing(self, poc):
        _write_generation(
            poc, _gen(113), source=SOURCE, since=TS, until=UNTIL, jobs=[_job_row(34, modified=TS)], hosts=[]
        )

        outcome = project_generations(SINCE, UNTIL)

        assert outcome["error"] is not None
        assert outcome["uncovered"] == [{"since": SINCE.isoformat(), "until": TS.isoformat()}]
        assert not JobData.objects.exists()

    def test_projection_never_writes_outside_the_requested_range(self, poc):
        since = TS - timedelta(minutes=30)
        before = _job_row(35, modified=TS, finished=TS - timedelta(hours=2), project_name="before-window")
        inside = _job_row(36, modified=TS, finished=TS, project_name="inside-window")
        _write_generation(poc, _gen(114), source=SOURCE, since=SINCE, until=UNTIL, jobs=[before, inside], hosts=[])

        outcome = project_generations(since, UNTIL)

        assert outcome["error"] is None
        assert outcome["jobs_projected"] == 1
        assert not JobData.objects.filter(job_id=35).exists()
        assert JobData.objects.filter(job_id=36).exists()

    def test_foreign_and_out_of_window_generations_are_ignored(self, poc):
        foreign = [_job_row(40, modified=TS, project_name="foreign")]
        in_window = [_job_row(41, modified=TS, project_name="in-window")]
        outside = [_job_row(42, modified=TS, project_name="outside")]
        _write_generation(poc, _gen(13), source=OTHER_SOURCE, since=SINCE, until=UNTIL, jobs=foreign, hosts=[])
        _write_generation(poc, _gen(14), source=SOURCE, since=SINCE, until=UNTIL, jobs=in_window, hosts=[])
        _write_generation(
            poc,
            _gen(15),
            source=SOURCE,
            since=UNTIL + timedelta(hours=1),
            until=UNTIL + timedelta(hours=2),
            jobs=outside,
            hosts=[],
        )

        outcome = project_generations(SINCE, UNTIL)

        assert outcome["generations_projected"] == 1
        assert JobData.objects.filter(job_id__in=[40, 42]).count() == 0
        assert JobData.objects.get(job_id=41).project_name == "in-window"

    def test_corrupt_generation_stops_projection_and_reports_partial_progress(self, poc):
        gen_ok = _write_generation(
            poc, _gen(16), source=SOURCE, since=SINCE, until=TS, jobs=[_job_row(50, modified=TS)], hosts=[]
        )
        gen_bad = _write_generation(
            poc, _gen(17), source=SOURCE, since=TS, until=UNTIL, jobs=[_job_row(51, modified=TS)], hosts=[], tamper=JOBS
        )

        outcome = project_generations(SINCE, UNTIL)

        assert outcome["failed_generation"] == gen_bad
        assert outcome["error"] is not None
        assert outcome["generations_projected"] == 1
        assert JobData.objects.filter(job_id=50).exists()
        assert not JobData.objects.filter(job_id=51).exists()
        assert outcome["synced_until"] == TS.isoformat()

    def test_iter_skips_staging_directories_and_non_generations(self, poc, tmp_path):
        (tmp_path / ".stage-123").mkdir()
        (tmp_path / "not-a-uuid").mkdir()
        _write_generation(
            poc, _gen(18), source=SOURCE, since=SINCE, until=UNTIL, jobs=[_job_row(60, modified=TS)], hosts=[]
        )

        generations = list(iter_committed_generations(SINCE, UNTIL))

        assert len(generations) == 1


@pytest.mark.django_db
@pytest.mark.unit
class TestPocProjectionRetryReuse:
    """The direct post-publication projector (parquet_collection_result) is idempotent and
    reuses committed generation files when the producer retries after a projector failure."""

    def test_failed_publication_projection_recovers_on_producer_retry(self, poc, monkeypatch):
        import apps.dashboard_reports.parquet as projector
        from apps.analytics.parquet_generation import load_manifest
        from apps.analytics.tasks import parquet_collection_result

        monkeypatch.setattr("apps.tasks.task_groups.get_feature_enabled_from_db", lambda *a, **k: True)
        generation = _write_generation(
            poc,
            _gen(31),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(160, modified=TS, num_hosts=2)],
            hosts=[_host_row(1601, 160), _host_row(1602, 160)],
        )
        manifest = load_manifest(poc / generation)

        real_project = projector.project_dashboard
        attempts = []

        def flaky(gen):
            attempts.append(gen)
            if len(attempts) == 1:
                raise RuntimeError("projection crashed after the generation committed")
            return real_project(gen)

        monkeypatch.setattr(projector, "project_dashboard", flaky)

        with pytest.raises(RuntimeError):
            parquet_collection_result(manifest)
        assert not JobData.objects.exists()

        result = parquet_collection_result(manifest)  # producer retry reuses the committed files
        assert result["dashboard"]["jobs_projected"] == 1
        assert JobData.objects.filter(job_id=160).exists()
        assert JobHostSummary.objects.filter(job_data__job_id=160).count() == 2

        # A third run reuses the same files idempotently — no duplicates.
        result = parquet_collection_result(manifest)
        assert result["dashboard"]["jobs_projected"] == 1
        assert JobData.objects.count() == 1
        assert JobHostSummary.objects.filter(job_data__job_id=160).count() == 2
        attempts = DashboardTelemetry.objects.filter(task_name="project_dashboard").order_by("id")
        assert list(attempts.values_list("success", "number_of_records_processed")) == [
            (False, 0),
            (True, 1),
            (True, 1),
        ]

    def test_replayed_generation_replaces_host_summaries_without_duplicates(self, poc, monkeypatch):
        from apps.analytics.parquet_generation import load_manifest
        from apps.analytics.tasks import parquet_collection_result

        monkeypatch.setattr("apps.tasks.task_groups.get_feature_enabled_from_db", lambda *a, **k: True)
        generation = _write_generation(
            poc,
            _gen(32),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(161, modified=TS, num_hosts=2)],
            hosts=[_host_row(1701, 161), _host_row(1702, 161)],
        )
        manifest = load_manifest(poc / generation)
        parquet_collection_result(manifest)
        assert set(JobHostSummary.objects.values_list("host_summary_id", flat=True)) == {1701, 1702}

        # The producer rewrites the same generation files (host 1701 replaced by 1703).
        _write_generation(
            poc,
            generation,
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(161, modified=TS, num_hosts=2)],
            hosts=[_host_row(1702, 161), _host_row(1703, 161)],
        )

        parquet_collection_result(load_manifest(poc / generation))
        assert set(JobHostSummary.objects.values_list("host_summary_id", flat=True)) == {1702, 1703}
        assert JobData.objects.filter(job_id=161).count() == 1


@pytest.mark.django_db
@pytest.mark.unit
class TestPocCollectEntrypoints:
    def test_initial_data_projects_committed_generations_without_controller(self, poc, no_controller):
        _write_generation(
            poc,
            _gen(21),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(70, modified=TS, num_hosts=2)],
            hosts=[_host_row(701, 70), _host_row(702, 70)],
        )

        result = collect_dashboard_reports_initial_data(since=SINCE.isoformat(), until=UNTIL.isoformat())

        assert result["status"] == "success"
        assert result["job_count"] == 1
        assert result["host_summary_job_count"] == 1
        assert result["generations_projected"] == 1
        assert JobData.objects.filter(job_id=70).exists()
        telemetry = DashboardTelemetry.objects.get(task_name="collect_dashboard_reports_initial_data")
        assert telemetry.success is True
        assert telemetry.number_of_records_processed == 1

    def test_initial_data_empty_store_does_not_report_success(self, poc, no_controller):
        result = collect_dashboard_reports_initial_data(since=SINCE.isoformat(), until=UNTIL.isoformat())

        assert result["status"] == "error"
        assert "uncovered" in result["error"]
        assert not JobData.objects.exists()
        telemetry = DashboardTelemetry.objects.get(task_name="collect_dashboard_reports_initial_data")
        assert telemetry.success is False

    def test_rollups_flag_alone_routes_to_parquet(self, tmp_path, settings, no_controller):
        settings.FEATURE = {**settings.FEATURE, "DASHBOARD_COLLECTION": True}
        settings.POC_PARQUET_DASHBOARD = False
        settings.POC_PARQUET_ROLLUPS = True
        settings.POC_ANALYTICS_STORE = str(tmp_path)
        settings.POC_ANALYTICS_SOURCE_UUID = str(SOURCE)
        _write_generation(
            tmp_path, _gen(29), source=SOURCE, since=SINCE, until=UNTIL, jobs=[_job_row(85, modified=TS)], hosts=[]
        )

        result = collect_dashboard_reports_initial_data(since=SINCE.isoformat(), until=UNTIL.isoformat())

        assert result["status"] == "success"
        assert result["generations_projected"] == 1
        assert JobData.objects.filter(job_id=85).exists()

    def test_initial_data_surfaces_projection_failure(self, poc, no_controller):
        _write_generation(
            poc,
            _gen(22),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(71, modified=TS)],
            hosts=[],
            tamper=JOBS,
        )

        result = collect_dashboard_reports_initial_data(since=SINCE.isoformat(), until=UNTIL.isoformat())

        assert result["status"] == "error"
        assert _gen(22) in result["error"]
        telemetry = DashboardTelemetry.objects.get(task_name="collect_dashboard_reports_initial_data")
        assert telemetry.success is False

    def test_initial_data_default_window_reports_uncovered_inputs(self, poc, no_controller):
        result = collect_dashboard_reports_initial_data()

        assert result["status"] == "error"  # no committed generations: the default window is uncovered
        assert "uncovered" in result["error"]

    def test_default_window_ends_at_latest_completed_utc_hour(self):
        from apps.dashboard_reports import tasks as dash_tasks

        since, until = dash_tasks._resolve_poc_window("test", {}, use_watermark=False)
        assert until == until.replace(minute=0, second=0, microsecond=0)
        assert datetime.now(UTC) - until < timedelta(hours=1)

    def test_default_window_ends_at_latest_completed_utc_hour_on_demand(self):
        from apps.dashboard_reports import tasks as dash_tasks

        _, until = dash_tasks._resolve_poc_window("test", {}, use_watermark=True)
        assert until == until.replace(minute=0, second=0, microsecond=0)

    def test_incremental_collect_uses_watermark(self, poc, no_controller):
        _stored_job(80, awx_modified=TS - timedelta(hours=5), finished=SINCE)
        watermark = SINCE
        _write_generation(
            poc, _gen(23), source=SOURCE, since=SINCE, until=UNTIL, jobs=[_job_row(81, modified=TS)], hosts=[]
        )

        result = collect_dashboard_reports_data(until=UNTIL.isoformat())

        assert result["status"] == "success"
        assert result["date_range"]["start"] == watermark.isoformat()
        assert result["job_count"] == 1


@pytest.mark.django_db
@pytest.mark.unit
class TestPocOnDemandAndUpdate:
    def test_on_demand_projects_window_without_controller(self, poc, no_controller, monkeypatch):
        monkeypatch.setattr("apps.tasks.task_groups.get_feature_enabled_from_db", lambda *a, **k: True)
        _write_generation(
            poc,
            _gen(24),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(90, modified=TS, num_hosts=2)],
            hosts=[_host_row(901, 90), _host_row(902, 90)],
        )

        result = sync_dashboard_on_demand(since=SINCE.isoformat(), until=UNTIL.isoformat())

        assert result["status"] == "success"
        assert result["job_count"] == 1
        assert result["host_summary_job_count"] == 1
        assert result["synced_until"] == UNTIL.isoformat()
        assert JobData.objects.filter(job_id=90).exists()

    def test_on_demand_rejects_ranges_over_seven_days(self, poc, no_controller, monkeypatch):
        monkeypatch.setattr("apps.tasks.task_groups.get_feature_enabled_from_db", lambda *a, **k: True)

        result = sync_dashboard_on_demand(since=SINCE.isoformat(), until=(SINCE + timedelta(days=8)).isoformat())

        assert result["status"] == "error"
        assert "exceeds" in result["error"]
        assert not JobData.objects.exists()

    def test_update_job_definition_reprojects_window_without_controller(self, poc, no_controller):
        _write_generation(
            poc, _gen(25), source=SOURCE, since=SINCE, until=UNTIL, jobs=[_job_row(100, modified=TS)], hosts=[]
        )

        result = update_dashboard_job_definition(since=SINCE.isoformat(), until=UNTIL.isoformat())

        assert result["status"] == "success"
        assert result["processed"] == 1
        assert result["added"] == 1
        assert result["failed"] == 0

    def test_update_job_definition_counts_launch_type_repairs_as_updated(self, poc, no_controller):
        JobData.create_or_update_from_awx(
            {
                "id": 101,
                "name": "template",
                "unified_job_template_id": 9101,
                "organization_id": 7,
                "organization_name": "Org Seven",
                "started": TS - timedelta(hours=1),
                "finished": TS,
                "status": "successful",
                "elapsed": 12.5,
                "launched_by_id": 42,
                "launched_by_username": "alice",
                "project_id": 601,
                "project_name": "project-101",
                "created": TS - timedelta(days=1),
                "modified": TS - timedelta(hours=1),
                # launch_type deliberately omitted: NULL in the stored row.
                "labels": [],
                "host_summaries": [],
                "num_hosts": 0,
                "job_type": "job",
            }
        )
        _write_generation(
            poc,
            _gen(26),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(101, modified=TS, launch_type="schedule")],
            hosts=[],
        )

        result = update_dashboard_job_definition(since=SINCE.isoformat(), until=UNTIL.isoformat())

        assert result["status"] == "success"
        assert result["added"] == 0
        assert result["updated"] == 1
        assert JobData.objects.get(job_id=101).launch_type == "schedule"


@pytest.mark.django_db
@pytest.mark.unit
class TestPocCleanupAndBackfills:
    def test_cleanup_uses_default_retention_without_controller(self, poc, no_controller):
        now = datetime.now(UTC)
        old = JobData.objects.create(
            job_id=110,
            template_id=9110,
            template_name="template",
            status="successful",
            started=now - timedelta(days=200),
            finished=now - timedelta(days=200),
            elapsed=12.5,
        )
        recent = JobData.objects.create(
            job_id=111,
            template_id=9111,
            template_name="template",
            status="successful",
            started=now,
            finished=now,
            elapsed=12.5,
        )

        result = cleanup_dashboard_reports_old_data()

        assert result["status"] == "success"
        assert result["retention_days"] == 90
        assert not JobData.objects.filter(job_id=old.job_id).exists()
        assert JobData.objects.filter(job_id=recent.job_id).exists()

    def test_cleanup_honours_explicit_retention_days(self, poc, no_controller):
        now = datetime.now(UTC)
        JobData.objects.create(
            job_id=112,
            template_id=9112,
            template_name="template",
            status="successful",
            started=now - timedelta(days=2),
            finished=now - timedelta(days=2),
            elapsed=12.5,
        )

        result = cleanup_dashboard_reports_old_data(retention_days=1)

        assert result["status"] == "success"
        assert not JobData.objects.exists()

    def test_get_retention_days_poc_never_queries_controller(self, poc, no_controller):
        assert get_retention_days() == 90

    def test_backfill_organization_names_from_generations(self, poc, no_controller):
        JobData.create_or_update_from_awx(
            {
                "id": 120,
                "name": "template",
                "unified_job_template_id": 9120,
                "organization_id": 7,
                "organization_name": None,  # missing; eligible for repair
                "started": TS - timedelta(hours=1),
                "finished": TS,
                "status": "successful",
                "elapsed": 12.5,
                "launched_by_id": 42,
                "launched_by_username": "alice",
                "project_id": 620,
                "project_name": "project-120",
                "created": TS - timedelta(days=1),
                "modified": TS,
                "labels": [],
                "host_summaries": [],
                "num_hosts": 0,
                "job_type": "job",
                "launch_type": "manual",
            }
        )
        _write_generation(
            poc,
            _gen(27),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(121, modified=TS, org_id=7, org_name="Org Seven")],
            hosts=[],
        )

        result = backfill_dashboard_organization_names(batch_size=100)

        assert result["status"] == "success"
        assert result["updated_records"] == 1
        assert JobData.objects.get(job_id=120).organization_name == "Org Seven"

    def test_backfill_organization_names_reports_unresolvable_ids(self, poc, no_controller):
        JobData.create_or_update_from_awx(
            {
                "id": 122,
                "name": "template",
                "unified_job_template_id": 9122,
                "organization_id": 999,  # present in no committed generation
                "organization_name": None,
                "started": TS - timedelta(hours=1),
                "finished": TS,
                "status": "successful",
                "elapsed": 12.5,
                "launched_by_id": 42,
                "launched_by_username": "alice",
                "project_id": 622,
                "project_name": "project-122",
                "created": TS - timedelta(days=1),
                "modified": TS,
                "labels": [],
                "host_summaries": [],
                "num_hosts": 0,
                "job_type": "job",
                "launch_type": "manual",
            }
        )

        result = backfill_dashboard_organization_names(batch_size=100)

        assert result["status"] == "success"
        assert result["updated_records"] == 0
        assert result["unresolved_records"] == 1
        assert JobData.objects.get(job_id=122).organization_name is None

    def test_backfill_job_types_from_generations(self, poc, no_controller):
        JobData.create_or_update_from_awx(
            {
                "id": 130,
                "name": "template",
                "unified_job_template_id": 9130,
                "organization_id": 7,
                "organization_name": "Org Seven",
                "started": TS - timedelta(hours=1),
                "finished": TS,
                "status": "successful",
                "elapsed": 12.5,
                "launched_by_id": 42,
                "launched_by_username": "alice",
                "project_id": 630,
                "project_name": "project-130",
                "created": TS - timedelta(days=1),
                "modified": TS,
                "labels": [],
                "host_summaries": [],
                "num_hosts": 0,
                # job_type deliberately omitted: NULL in the stored row.
                "launch_type": "manual",
            }
        )
        _write_generation(
            poc,
            _gen(28),
            source=SOURCE,
            since=SINCE,
            until=UNTIL,
            jobs=[_job_row(130, modified=TS, model="workflowjob")],
            hosts=[],
        )

        result = backfill_dashboard_job_types(batch_size=100)

        assert result["status"] == "success"
        assert result["updated_records"] == 1
        assert JobData.objects.get(job_id=130).job_type == "workflowjob"

    def test_backfill_job_types_reports_ids_absent_from_generations(self, poc, no_controller):
        JobData.create_or_update_from_awx(
            {
                "id": 131,
                "name": "template",
                "unified_job_template_id": 9131,
                "organization_id": 7,
                "organization_name": "Org Seven",
                "started": TS - timedelta(hours=1),
                "finished": TS,
                "status": "successful",
                "elapsed": 12.5,
                "launched_by_id": 42,
                "launched_by_username": "alice",
                "project_id": 631,
                "project_name": "project-131",
                "created": TS - timedelta(days=1),
                "modified": TS,
                "labels": [],
                "host_summaries": [],
                "num_hosts": 0,
                "launch_type": "manual",
            }
        )

        result = backfill_dashboard_job_types(batch_size=100)

        assert result["status"] == "success"
        assert result["updated_records"] == 0
        assert result["unresolved_records"] == 1
        assert JobData.objects.get(job_id=131).job_type is None


@pytest.mark.django_db
@pytest.mark.unit
class TestPocSyncDashboardJobRecords:
    def _raw(self, job_id, *, modified, username=None, launched_by_id=42, model=None, status="successful"):
        row = {
            "id": job_id,
            "name": "template",
            "unified_job_template_id": 9000 + job_id,
            "organization_id": 7,
            "organization_name": "Org Seven",
            "started": (TS - timedelta(hours=1)).isoformat(),
            "finished": TS.isoformat(),
            "status": status,
            "launch_type": "manual",
            "elapsed": 12.5,
            "launched_by_id": launched_by_id,
            "launched_by_username": username,
            "project_id": 500 + job_id,
            "project_name": f"project-{job_id}",
            "created": (TS - timedelta(days=1)).isoformat(),
            "modified": modified.isoformat() if modified else None,
            "label_ids": None,
            "num_hosts": 0,
        }
        if model is not None:
            row["model"] = model
        return row

    def test_missing_model_never_reads_controller(self, poc, no_controller):
        result = sync_dashboard_job_records(raw_jobs=[self._raw(140, modified=TS)], hour_timestamp=TS.isoformat())

        assert result["status"] == "success"
        stored = JobData.objects.get(job_id=140)
        assert stored.job_type is None  # unclassified, kept for the default filter

    def test_stale_incoming_row_does_not_overwrite_stored(self, poc, no_controller):
        _stored_job(141, awx_modified=TS, username="alice", status="successful")

        result = sync_dashboard_job_records(
            raw_jobs=[self._raw(141, modified=TS - timedelta(hours=1), status="failed")],
            hour_timestamp=TS.isoformat(),
        )

        assert result["status"] == "success"
        assert result["job_count"] == 0
        assert JobData.objects.get(job_id=141).status == "successful"

    def test_incoming_without_modified_does_not_overwrite_dated_stored_row(self, poc, no_controller):
        _stored_job(142, awx_modified=TS, status="successful")

        result = sync_dashboard_job_records(
            raw_jobs=[self._raw(142, modified=None, status="failed")],
            hour_timestamp=TS.isoformat(),
        )

        assert result["status"] == "success"
        assert JobData.objects.get(job_id=142).status == "successful"

    def test_username_preserved_only_for_same_launcher_identity(self, poc, no_controller):
        _stored_job(143, awx_modified=TS - timedelta(hours=1), username="alice", launched_by_id=42)

        same = self._raw(143, modified=TS, launched_by_id=42, username=None)
        result = sync_dashboard_job_records(raw_jobs=[same], hour_timestamp=TS.isoformat())

        assert result["status"] == "success"
        assert JobData.objects.get(job_id=143).launched_by_username == "alice"

    def test_username_not_retained_when_launcher_identity_differs(self, poc, no_controller):
        _stored_job(144, awx_modified=TS - timedelta(hours=1), username="alice", launched_by_id=42)

        different = self._raw(144, modified=TS, launched_by_id=43, username=None)
        result = sync_dashboard_job_records(raw_jobs=[different], hour_timestamp=TS.isoformat())

        assert result["status"] == "success"
        stored = JobData.objects.get(job_id=144)
        assert stored.launched_by_id == 43
        assert stored.launched_by_username is None

    def test_legacy_path_unchanged_when_poc_disabled(self, settings):
        settings.POC_PARQUET_DASHBOARD = False
        settings.POC_PARQUET_ROLLUPS = False
        from unittest.mock import MagicMock, patch

        with (
            patch(f"{TASK_MODULE}.get_db_connection", return_value=MagicMock()),
            patch(f"{TASK_MODULE}.fetch_job_types_for_ids", return_value={150: "workflowjob"}) as fetch,
        ):
            result = sync_dashboard_job_records(raw_jobs=[self._raw(150, modified=TS)], hour_timestamp=TS.isoformat())

        assert result["status"] == "success"
        fetch.assert_called_once()
        assert JobData.objects.get(job_id=150).job_type == "workflowjob"
