"""Live SQL Server smoke test, run explicitly by the pytest-mssql workflow."""

from datetime import UTC, datetime, timedelta

import pytest
from django.db import DatabaseError, connections

from apps.analytics.models import AnalyticsPayload
from apps.dashboard_reports.models import JobData
from apps.dashboard_reports.tasks import sync_dashboard_job_records
from apps.tasks.collectors.collect_hourly_metrics import collect_hourly_metrics
from apps.tasks.models import Task
from apps.tasks.utils import awx_db_ready

HOUR = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def provisioned_databases(django_db_blocker):
    # The workflow creates these databases and runs the real migrations before pytest.
    # Do not let pytest-django replace them with its own test databases.
    assert connections["default"].vendor == connections["awx"].vendor == "microsoft"
    assert connections["default"].settings_dict["NAME"] == "metrics_service_ci"
    assert connections["awx"].settings_dict["NAME"] == "metrics_controller_ci"
    with django_db_blocker.unblock():
        yield


def test_service_broker_is_provisioned_for_metrics_login():
    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT IS_ROLEMEMBER('dispatcherd_runtime')")
        assert cursor.fetchone()[0] == 1
        cursor.execute(
            "SELECT name FROM sys.service_queues "
            "WHERE schema_id = SCHEMA_ID('dbo') AND is_receive_enabled = 1 AND is_enqueue_enabled = 1 "
            "AND name IN ('DispatcherdInbox', 'DispatcherdOutbox')"
        )
        assert {row[0] for row in cursor.fetchall()} == {"DispatcherdInbox", "DispatcherdOutbox"}


def test_controller_alias_is_read_only():
    assert awx_db_ready()
    with connections["awx"].cursor() as cursor:
        cursor.execute("SELECT ORIGINAL_LOGIN(), name FROM main_unifiedjob WHERE id = %s", [41])
        assert tuple(cursor.fetchone()) == ("metrics_ci_reader", "Smoke test job")

        with pytest.raises(DatabaseError, match=r"\(229\)"):
            cursor.execute("UPDATE main_unifiedjob SET name = name WHERE id = %s", [41])


def test_hourly_collection_persists_analytics_and_dashboard_data():
    collected = collect_hourly_metrics(collector_type="unified_jobs", hour_timestamp=HOUR.isoformat())
    assert collected["status"] == "success", collected

    payload = AnalyticsPayload.objects.get(collector="controller.unified_jobs_dashboard", since=HOUR)
    assert payload.until == HOUR + timedelta(hours=1)
    assert [(row["id"], row["status"]) for row in payload.payload] == [(41, "successful")]

    sync_task = Task.objects.get(function_name="sync_dashboard_job_records", is_system_task=False)
    synced = sync_dashboard_job_records(**sync_task.task_data)
    assert synced["status"] == "success", synced
    dashboard_jobs = JobData.objects.values_list(
        "job_id", "template_id", "template_name", "job_type", "status", "num_hosts"
    )
    assert list(dashboard_jobs) == [(41, 13, "Smoke test job", "job", "successful", 2)]
