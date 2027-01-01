"""Integration test: daily_metrics_rollup replay behaviour against a fixed date.

Runs the real ``daily_metrics_rollup`` task twice unchanged with the same
``summary_date`` against a database fixture of exactly two collections:

- one ``config`` HourlyMetricsCollection (raw config dict, no rollup processor)
- one ``unified_jobs`` HourlyMetricsCollection whose ``raw_data`` is the output
  of the real ``JobsAnonymizedRollup.prepare()`` over a pandas DataFrame with
  two finished jobs (id/model/launch_type/failed/ansible_version/forks/
  organization_name/created/started/finished/template/inventory).

``prepare()`` consumes no controller-version column (``by_controller_version`` is
the all-jobs aggregate), so none is provided. No mocks are used anywhere; the
runner supplies the database (``django_db(transaction=True)``).
"""

from datetime import UTC, date, datetime

import pandas as pd
import pytest
from metrics_utility.anonymized_rollups import JobsAnonymizedRollup

from apps.tasks.collectors.daily_metrics_rollup import daily_metrics_rollup
from apps.tasks.models import AnonymizedMetricsPayload, DailyMetricsSummary, HourlyMetricsCollection

SUMMARY_DATE = date(2026, 12, 15)

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _jobs_dataframe() -> pd.DataFrame:
    """Two finished jobs on 2026-12-15 for JobsAnonymizedRollup.prepare()."""
    return pd.DataFrame(
        {
            "id": [101, 102],
            "model": ["job", "workflow_job"],
            "launch_type": ["manual", "scheduled"],
            "failed": [False, True],
            "ansible_version": ["2.16.3", ""],  # empty string normalizes to NA
            "forks": [25, 100],
            "organization_name": ["Default", "Engineering"],
            "created": [
                pd.Timestamp("2026-12-15T07:30:00Z"),
                pd.Timestamp("2026-12-15T08:45:00Z"),
            ],
            "started": [
                pd.Timestamp("2026-12-15T08:00:00Z"),
                pd.Timestamp("2026-12-15T09:00:00Z"),
            ],
            "finished": [
                pd.Timestamp("2026-12-15T08:30:00Z"),
                pd.Timestamp("2026-12-15T09:30:00Z"),
            ],
            "unified_job_template_id": [7001, 7002],
            "inventory_id": [3001, 3002],
        }
    )


def _config_raw_data() -> dict:
    return {
        "controller_version": "4.6.6",
        "license_type": "enterprise",
        "subscription_name": "Automation Platform",
    }


def _create_collections() -> tuple[HourlyMetricsCollection, HourlyMetricsCollection]:
    rollup_data = JobsAnonymizedRollup().prepare(_jobs_dataframe())
    unified_jobs = HourlyMetricsCollection.objects.create(
        collector_type="unified_jobs",
        collection_timestamp=datetime(2026, 12, 15, 6, 0, tzinfo=UTC),
        raw_data=rollup_data,
        status="collected",
        collection_parameters={"since": "2026-12-15T00:00:00Z", "until": "2026-12-15T06:00:00Z"},
    )
    config = HourlyMetricsCollection.objects.create(
        collector_type="config",
        collection_timestamp=datetime(2026, 12, 15, 23, 0, tzinfo=UTC),
        raw_data=_config_raw_data(),
        status="collected",
        collection_parameters={},
    )
    return config, unified_jobs


def _print_state(label: str) -> None:
    """Print a fresh-from-DB snapshot of summary, collections and payloads."""
    print(f"[replay] --- {label} ---")  # noqa: T201
    summary = DailyMetricsSummary.objects.filter(summary_date=SUMMARY_DATE).first()
    if summary is None:
        print("[replay] DailyMetricsSummary: <none>")  # noqa: T201
    else:
        unified = summary.aggregated_metrics.get("unified_jobs") or {}
        print(  # noqa: T201
            f"[replay] DailyMetricsSummary id={summary.id} status={summary.status} "
            f"jobs_total={unified.get('jobs_total')} hourly_collections_count={summary.hourly_collections_count} "
            f"hourly_collection_ids={summary.hourly_collection_ids} config_data={summary.config_data} "
            f"missing_hours_len={len(summary.missing_hours or [])}"
        )
    for coll in HourlyMetricsCollection.objects.filter(
        collection_timestamp__gte=datetime(2026, 12, 15, tzinfo=UTC),
        collection_timestamp__lt=datetime(2026, 12, 16, tzinfo=UTC),
    ).order_by("collector_type", "collection_timestamp"):
        print(f"[replay] HourlyMetricsCollection id={coll.id} type={coll.collector_type} status={coll.status}")  # noqa: T201
    payloads = list(AnonymizedMetricsPayload.objects.filter(summary_date=SUMMARY_DATE).values_list("id", "status"))
    print(f"[replay] AnonymizedMetricsPayload (id, status) for {SUMMARY_DATE}: {payloads}")  # noqa: T201


def test_daily_metrics_rollup_twice_is_non_destructive() -> None:
    config, unified_jobs = _create_collections()
    _print_state("before first run")

    # --- First run ---------------------------------------------------------
    result1 = daily_metrics_rollup(summary_date=SUMMARY_DATE.isoformat())
    print(f"[replay] first result: {result1}")  # noqa: T201
    _print_state("after first run")

    assert result1["status"] == "success"

    # Fresh query — do not reuse any cached instance.
    summary = DailyMetricsSummary.objects.get(summary_date=SUMMARY_DATE)
    assert summary.status == "aggregated"
    # Nonzero, exactly 2 — the two finished jobs in the fixture.
    jobs_total = summary.aggregated_metrics["unified_jobs"]["jobs_total"]
    assert jobs_total is not None
    assert jobs_total == 2
    # Only unified_jobs contributes IDs: the config collection is popped before
    # counting, so it is neither in hourly_collection_ids nor in the count.
    assert summary.hourly_collection_ids == {"unified_jobs": [unified_jobs.id]}
    assert summary.hourly_collections_count == 1
    assert summary.config_data == _config_raw_data()

    unified_jobs.refresh_from_db()
    config.refresh_from_db()
    print(  # noqa: T201
        f"[replay] after first run: unified_jobs id={unified_jobs.id} status={unified_jobs.status}; "
        f"config id={config.id} status={config.status}"
    )
    assert unified_jobs.status == "processed"
    assert summary.hourly_collection_ids["unified_jobs"] == [unified_jobs.id]

    payloads_before = list(
        AnonymizedMetricsPayload.objects.filter(summary_date=SUMMARY_DATE).values_list("id", "status")
    )
    print(f"[replay] AnonymizedMetricsPayload statuses after first run: {payloads_before}")  # noqa: T201
    assert payloads_before == []

    summary_id = summary.id
    config_data_after_first = dict(summary.config_data)

    # --- Replay: same call, unchanged arguments ----------------------------
    result2 = daily_metrics_rollup(summary_date=SUMMARY_DATE.isoformat())
    print(f"[replay] second result: {result2}")  # noqa: T201
    _print_state("after second run (replay)")

    # Non-destructive replay: the summary survives in place — same row, same
    # config, same aggregated unified_jobs metrics and contributing IDs.
    summary2 = DailyMetricsSummary.objects.get(summary_date=SUMMARY_DATE)
    assert summary2.pk == summary_id
    assert summary2.status == "aggregated"
    assert summary2.config_data == config_data_after_first
    assert summary2.aggregated_metrics["unified_jobs"]["jobs_total"] == 2
    assert summary2.hourly_collection_ids == {"unified_jobs": [unified_jobs.id]}
    assert summary2.hourly_collections_count == 1

    payloads_after = list(
        AnonymizedMetricsPayload.objects.filter(summary_date=SUMMARY_DATE).values_list("id", "status")
    )
    print(f"[replay] AnonymizedMetricsPayload statuses after replay: {payloads_after}")  # noqa: T201
    assert payloads_after == []
