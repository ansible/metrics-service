"""POC-mode tests for daily_metrics_rollup reading committed Parquet generations.

The Controller-backed portion of the summary is computed directly from the 24
committed hourly generations (four producers + indirect node slices) and the five
23:00 snapshot/config datasets. Missing or corrupt input must fail retryable with
no partial summary ever persisted; a terminal (anonymized/sent) summary is never
re-opened.
"""

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

try:
    from apps.analytics.parquet_generation import window_generation_id
    from apps.tasks.collectors.daily_anonymize_and_prepare import daily_anonymize_and_prepare
    from apps.tasks.collectors.daily_metrics_rollup import daily_metrics_rollup
    from apps.tasks.models import AnonymizedMetricsPayload, DailyMetricsSummary, HourlyMetricsCollection
except ImportError as exc:  # pragma: no cover - CI may run without the parquet-poc extra
    pytest.skip(f"POC Parquet dependencies unavailable: {exc}", allow_module_level=True)

DATE = date(2024, 3, 16)
DAY_START = datetime(2024, 3, 16, tzinfo=UTC)
HOUR = timedelta(hours=1)
SOURCE = UUID("12345678-1234-5678-1234-567812345678")


def _empty(name_types):
    return pa.table({name: pa.array([], type_) for name, type_ in name_types})


def _indirect_table(rows):
    hosts = [r[0] for r in rows]
    orgs = [r[1] for r in rows]
    events = [json.dumps(r[2]) for r in rows]
    return pa.table(
        {
            "host_name": pa.array(hosts, pa.string()),
            "organization_name": pa.array(orgs, pa.string()),
            "events": pa.array(events, pa.string()),
        }
    )


def _credentials_table(rows):
    return pa.table(
        {
            "credential_type": pa.array([r[0] for r in rows], pa.string()),
            "job_id": pa.array([r[1] for r in rows], pa.int64()),
            "model": pa.array(["job"] * len(rows), pa.string()),
        }
    )


def _base_tables():
    return {
        "controller.unified_jobs_dashboard": (
            "table",
            _empty(
                [
                    ("id", pa.int64()),
                    ("finished", pa.string()),
                    ("status", pa.string()),
                    ("job_type", pa.string()),
                    ("launch_type", pa.string()),
                    ("ansible_version", pa.string()),
                ]
            ),
        ),
        "controller.job_host_summary_service": (
            "table",
            _empty([("host_remote_id", pa.int64()), ("job_remote_id", pa.int64())]),
        ),
        "controller.credentials_service": ("table", _credentials_table([])),
        "controller.main_jobevent_service": ("table", _empty([("event", pa.string())])),
        "controller.main_indirectmanagednodeaudit": ("table", _indirect_table([])),
        "controller.execution_environments": (
            "table",
            _empty([("id", pa.int64()), ("image", pa.string())]),
        ),
        "controller.table_metadata": ("table", _empty([("table_name", pa.string()), ("row_count", pa.int64())])),
        "controller.controller_version_service": ("table", _empty([("controller_version", pa.string())])),
        "controller.feature_flags_service": ("table", _empty([("name", pa.string())])),
        "controller.config": ("document", {"INSTALL_UUID": str(SOURCE), "tower_version": "4.6.0"}),
    }


def _write_generation(store, source, since, until, datasets):
    key = window_generation_id(source, since, until)
    path = Path(store) / str(key)
    path.mkdir(parents=True)
    entries = {}
    for name, (shape, value) in datasets.items():
        file = path / f"{name}.parquet"
        if shape == "table":
            pq.write_table(value, file)
            rows = value.num_rows
        else:
            pq.write_table(pa.table({"document": [json.dumps(value)]}), file)
            rows = 1
        entries[name] = {
            "shape": shape,
            "rows": rows,
            "sha256": hashlib.sha256(file.read_bytes()).hexdigest(),
            "windowed": True,
        }
    manifest = {
        "generation": str(key),
        "source": str(source),
        "since": since.isoformat(),
        "until": until.isoformat(),
        "observed_at": until.isoformat(),
        "datasets": entries,
    }
    (path / "manifest.json").write_text(json.dumps(manifest))
    return key


def _seed_day(tmp_path, credentials_by_hour=None, indirect_by_hour=None):
    credentials_by_hour = credentials_by_hour or {}
    indirect_by_hour = indirect_by_hour or {}
    for i in range(24):
        ts = DAY_START + i * HOUR
        tables = _base_tables()
        if i in credentials_by_hour:
            tables["controller.credentials_service"] = ("table", _credentials_table(credentials_by_hour[i]))
        if i in indirect_by_hour:
            tables["controller.main_indirectmanagednodeaudit"] = ("table", _indirect_table(indirect_by_hour[i]))
        _write_generation(tmp_path, SOURCE, ts, ts + HOUR, tables)


def _settings(monkeypatch, tmp_path, enabled=True):
    monkeypatch.setattr(
        "apps.tasks.collectors.parquet_daily_rollup.settings.POC_ANALYTICS_STORE", str(tmp_path), raising=False
    )
    monkeypatch.setattr(
        "apps.tasks.collectors.parquet_daily_rollup.settings.POC_ANALYTICS_SOURCE_UUID", str(SOURCE), raising=False
    )
    monkeypatch.setattr("django.conf.settings.POC_PARQUET_ROLLUPS", enabled, raising=False)


def _mk_tx_row(payload, status="collected", hour=3):
    return HourlyMetricsCollection.objects.create(
        collector_type="task_executions_service",
        collection_timestamp=DAY_START + timedelta(hours=hour),
        raw_data=payload,
        status=status,
        collection_parameters={},
    )


@pytest.mark.unit
@pytest.mark.django_db
class TestDirectRollup:
    def test_summary_built_from_committed_generations(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(
            tmp_path,
            credentials_by_hour={5: [("git", 100), ("scm", 101)], 6: [("vault", 102)]},
            indirect_by_hour={
                5: [("host-a", "OrgA", ["cisco.ios.ios_command"])],
                6: [("host-a", "OrgA", ["cisco.ios.ios_command"]), ("host-b", "OrgA", ["cisco.ios.ios_config"])],
            },
        )

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["status"] == "success"
        assert result["action"] == "created"
        assert result["hourly_collections_count"] == 0
        assert HourlyMetricsCollection.objects.count() == 0

        summary = DailyMetricsSummary.objects.get(summary_date=DATE)
        metrics = summary.aggregated_metrics
        assert metrics["credentials_service"] == ["git", "scm", "vault"]
        assert metrics["indirect_managed_nodes"]["indirect_nodes_total"] == 2
        assert metrics["task_executions_service"] == []
        provenance = metrics["parquet_provenance"]
        assert provenance["source"] == str(SOURCE)
        assert len(provenance["hours"]) == 24
        assert summary.hourly_collection_ids == {}
        assert summary.config_data["INSTALL_UUID"] == str(SOURCE)
        assert summary.missing_hours == ["task_executions_service:daily"]

    def test_missing_generation_fails_with_no_summary(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path)
        # Delete the 08:00 generation entirely.
        victim = next(
            p
            for p in tmp_path.iterdir()
            if json.loads((p / "manifest.json").read_text())["since"].startswith(f"{DATE.isoformat()}T08:")
        )
        import shutil

        shutil.rmtree(victim)

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["status"] == "error"
        assert "No committed generation" in result["error"]
        assert DailyMetricsSummary.objects.filter(summary_date=DATE).count() == 0
        assert AnonymizedMetricsPayload.objects.count() == 0

    def test_corrupt_dataset_fails_with_no_summary(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path, credentials_by_hour={5: [("git", 100)]})
        victim = next(
            p
            for p in tmp_path.iterdir()
            if json.loads((p / "manifest.json").read_text())["since"].startswith(f"{DATE.isoformat()}T05:")
        )
        with (victim / "controller.credentials_service.parquet").open("ab") as stream:
            stream.write(b"tampered")

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["status"] == "error"
        assert DailyMetricsSummary.objects.filter(summary_date=DATE).count() == 0

    def test_indirect_nodes_deduplicated_across_hours(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(
            tmp_path,
            indirect_by_hour={
                1: [("host-a", "OrgA", ["cisco.ios.ios_command"])],
                2: [("host-a", "OrgA", ["cisco.ios.ios_command"]), ("host-c", "OrgB", ["azure.azcollection.azure_vm"])],
                3: [("host-c", "OrgB", ["azure.azcollection.azure_vm"])],
            },
        )

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["status"] == "success"
        summary = DailyMetricsSummary.objects.get(summary_date=DATE)
        nodes = summary.aggregated_metrics["indirect_managed_nodes"]
        assert nodes["indirect_nodes_total"] == 2
        by_collection = {entry["collection"]: entry["host_count"] for entry in nodes["by_collection"]}
        assert by_collection == {"azure.azcollection": 1, "cisco.ios": 1}

    def test_indirect_nodes_flag_disabled_zeroes_payload(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path, indirect_by_hour={5: [("host-a", "OrgA", ["cisco.ios.ios_command"])]})
        monkeypatch.setattr("apps.tasks.task_groups.get_feature_enabled_from_db", lambda *a, **k: False)

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["status"] == "success"
        summary = DailyMetricsSummary.objects.get(summary_date=DATE)
        nodes = summary.aggregated_metrics["indirect_managed_nodes"]
        assert nodes == {"indirect_nodes_total": 0, "by_collection": [], "by_module": []}
        assert "indirect_managed_nodes:daily" in summary.missing_hours

    def test_task_executions_service_rows_are_merged(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path)
        _mk_tx_row([{"collector_type": "collect_hourly_metrics", "executions_total": 24}])

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["status"] == "success"
        assert result["hourly_collections_count"] == 1
        summary = DailyMetricsSummary.objects.get(summary_date=DATE)
        assert summary.aggregated_metrics["task_executions_service"] == [
            {"collector_type": "collect_hourly_metrics", "executions_total": 24}
        ]
        assert summary.hourly_collection_ids == {"task_executions_service": [HourlyMetricsCollection.objects.get().id]}
        assert HourlyMetricsCollection.objects.get().status == "processed"
        assert summary.missing_hours == []


@pytest.mark.unit
@pytest.mark.django_db
class TestTerminalPreservation:
    def test_sent_day_is_preserved_and_untouched(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path, credentials_by_hour={5: [("git", 100)]})
        DailyMetricsSummary.objects.create(
            summary_date=DATE,
            status="sent",
            aggregated_metrics={"sentinel": "keep"},
            hourly_collection_ids={"credentials_service": [1, 2]},
            hourly_collections_count=2,
        )

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["action"] == "preserved"
        summary = DailyMetricsSummary.objects.get(summary_date=DATE)
        assert summary.status == "sent"
        assert summary.aggregated_metrics == {"sentinel": "keep"}

    def test_anonymized_day_is_preserved_and_untouched(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path)
        DailyMetricsSummary.objects.create(
            summary_date=DATE,
            status="anonymized",
            aggregated_metrics={"sentinel": "keep"},
        )

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["action"] == "preserved"
        assert DailyMetricsSummary.objects.get(summary_date=DATE).status == "anonymized"

    def test_locked_recheck_preserves_flip_during_reroll(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path)
        DailyMetricsSummary.objects.create(summary_date=DATE, status="sent", aggregated_metrics={"sentinel": "keep"})

        # Stale unlocked pre-check; the in-transaction re-check must still preserve.
        import importlib

        module = importlib.import_module("apps.tasks.collectors.daily_metrics_rollup")

        monkeypatch.setattr(module, "_terminal_summary", lambda *a, **k: None)

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["action"] == "preserved"
        assert DailyMetricsSummary.objects.get(summary_date=DATE).status == "sent"

    def test_legacy_summary_with_missing_inputs_is_preserved(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path)
        # Legacy (intermediate-era) summary referencing a collection row that no longer exists.
        DailyMetricsSummary.objects.create(
            summary_date=DATE,
            status="aggregated",
            aggregated_metrics={"sentinel": "keep"},
            hourly_collection_ids={"credentials_service": [999999]},
        )

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["action"] == "preserved"
        assert DailyMetricsSummary.objects.get(summary_date=DATE).aggregated_metrics == {"sentinel": "keep"}

    def test_off_mode_keeps_legacy_overwrite(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path, enabled=False)
        DailyMetricsSummary.objects.create(summary_date=DATE, status="sent", aggregated_metrics={"sentinel": "keep"})
        _mk_tx_row([{"collector_type": "x"}], hour=4)

        result = daily_metrics_rollup(summary_date=DATE.isoformat())

        assert result["status"] == "success"
        assert DailyMetricsSummary.objects.get(summary_date=DATE).status == "aggregated"


@pytest.mark.unit
@pytest.mark.django_db
class TestDuplicateSendChain:
    def test_rollup_then_anonymize_reruns_never_duplicate_payload(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path, credentials_by_hour={5: [("git", 100)]})

        first = daily_metrics_rollup(summary_date=DATE.isoformat())
        assert first["action"] == "created"

        with (
            patch("metrics_utility.anonymized_rollups.anonymize_rollups", return_value={"ok": True}),
            patch("apps.tasks.collectors.daily_anonymize_and_prepare.generate_salt", return_value="salt"),
        ):
            assert daily_anonymize_and_prepare(summary_date=DATE.isoformat())["status"] == "success"
            assert AnonymizedMetricsPayload.objects.filter(summary_date=DATE).count() == 1

            second = daily_metrics_rollup(summary_date=DATE.isoformat())
            assert second["action"] == "preserved"

            third = daily_anonymize_and_prepare(summary_date=DATE.isoformat())
            assert third["status"] == "error"
            assert AnonymizedMetricsPayload.objects.filter(summary_date=DATE).count() == 1
            assert DailyMetricsSummary.objects.get(summary_date=DATE).status == "anonymized"

    def test_rerun_overwrites_aggregated_summary_deterministically(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path, credentials_by_hour={5: [("git", 100)]})

        assert daily_metrics_rollup(summary_date=DATE.isoformat())["action"] == "created"
        assert daily_metrics_rollup(summary_date=DATE.isoformat())["action"] == "updated"
        summary = DailyMetricsSummary.objects.get(summary_date=DATE)
        assert summary.aggregated_metrics["credentials_service"] == ["git"]
        assert DailyMetricsSummary.objects.filter(summary_date=DATE).count() == 1

    def test_repeated_anonymizes_create_a_single_payload(self, tmp_path, monkeypatch):
        _settings(monkeypatch, tmp_path)
        _seed_day(tmp_path, credentials_by_hour={5: [("git", 100)]})
        daily_metrics_rollup(summary_date=DATE.isoformat())

        with (
            patch("metrics_utility.anonymized_rollups.anonymize_rollups", return_value={"ok": True}),
            patch("apps.tasks.collectors.daily_anonymize_and_prepare.generate_salt", return_value="salt"),
        ):
            first = daily_anonymize_and_prepare(summary_date=DATE.isoformat())
            second = daily_anonymize_and_prepare(summary_date=DATE.isoformat())

        assert first["status"] == "success"
        assert second["status"] == "error"
        assert AnonymizedMetricsPayload.objects.filter(summary_date=DATE).count() == 1
