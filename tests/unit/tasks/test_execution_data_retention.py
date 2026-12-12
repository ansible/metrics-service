"""Data persistence survives task-history deletion during a worker run."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.reverse import reverse
from rest_framework.test import APIClient

from apps.tasks.cleanup.cleanup_old_tasks import cleanup_old_tasks
from apps.tasks.collectors.daily_anonymize_and_prepare import daily_anonymize_and_prepare
from apps.tasks.collectors.daily_metrics_rollup import _save_daily_summary
from apps.tasks.models import (
    AnonymizedMetricsPayload,
    DailyMetricsSummary,
    HourlyMetricsCollection,
    Task,
    TaskExecution,
)
from apps.tasks.tasks_system import _claim_task
from apps.tasks.utils import generic_collect_metrics

pytestmark = [pytest.mark.unit, pytest.mark.django_db(transaction=True)]


def _claimed_task() -> tuple[Task, int]:
    task = Task.objects.create(name="Deletion during collection", function_name="hello_world")
    task, execution = _claim_task(task.pk)
    return task, execution.pk


@pytest.mark.parametrize("execution_status", ["pending", "running", "completed", "failed", "cancelled"])
def test_execution_api_rejects_deletion_for_every_status(
    execution_status: str, authenticated_client: APIClient
) -> None:
    """No execution API delete can discard a live claim or execution history."""
    _task, execution_id = _claimed_task()
    TaskExecution.objects.filter(pk=execution_id).update(status=execution_status)

    url = reverse("tasks:v1:taskexecution-detail", args=[execution_id])
    response = authenticated_client.delete(url)

    assert response.status_code == 400
    assert TaskExecution.objects.get(pk=execution_id).status == execution_status


@pytest.mark.parametrize("deleted", [False, True])
def test_hourly_collection_survives_task_deleted_during_gather(deleted: bool, authenticated_client: APIClient) -> None:
    """Preserve data even when the execution disappears after the worker starts."""
    task, execution_id = _claimed_task()

    class Collector:
        def __init__(self, db: object):
            pass

        def gather(self) -> dict[str, int]:
            if deleted:
                url = reverse("tasks:v1:task-detail", args=[task.pk])
                assert authenticated_client.delete(url).status_code == 204
            return {"collected": 1}

    result = generic_collect_metrics(
        "test_collector",
        {"test_collector": {"collector_func": Collector, "rollup_processor": None}},
        "hourly",
        timezone.now(),
        None,
        task_execution_id=execution_id,
    )

    assert result["status"] == "success"
    assert "duplicate" not in result["message"].lower()
    collection = HourlyMetricsCollection.objects.get(pk=result["collection_id"])
    assert collection.raw_data == {"collected": 1}
    assert collection.task_execution_id == (None if deleted else execution_id)


def test_failed_collection_is_recorded_after_task_deletion(authenticated_client: APIClient) -> None:
    """A failed collector keeps its audit row even if its execution was deleted."""
    task, execution_id = _claimed_task()

    class Collector:
        def __init__(self, db: object):
            pass

        def gather(self) -> None:
            url = reverse("tasks:v1:task-detail", args=[task.pk])
            assert authenticated_client.delete(url).status_code == 204
            raise RuntimeError("collector failed")

    result = generic_collect_metrics(
        "test_collector",
        {"test_collector": {"collector_func": Collector, "rollup_processor": None}},
        "hourly",
        timezone.now(),
        None,
        task_execution_id=execution_id,
    )

    assert result["status"] == "error"
    collection = HourlyMetricsCollection.objects.get(collector_type="test_collector")
    assert collection.status == "failed"
    assert collection.task_execution_id is None


def test_hourly_collection_survives_cancelled_task_retention() -> None:
    """Cleanup may remove an old cancelled Task while its collector is still alive."""
    task, execution_id = _claimed_task()

    class Collector:
        def __init__(self, db: object):
            pass

        def gather(self) -> dict[str, int]:
            assert task.cancel()
            Task.objects.filter(pk=task.pk).update(completed_at=timezone.now() - timedelta(days=2))
            assert cleanup_old_tasks(days_old=1)["tasks_deleted"] == 1
            return {"collected": 1}

    result = generic_collect_metrics(
        "test_collector",
        {"test_collector": {"collector_func": Collector, "rollup_processor": None}},
        "hourly",
        timezone.now(),
        None,
        task_execution_id=execution_id,
    )

    assert result["status"] == "success"
    collection = HourlyMetricsCollection.objects.get(pk=result["collection_id"])
    assert collection.raw_data == {"collected": 1}
    assert collection.task_execution_id is None


@pytest.mark.parametrize("deleted", [False, True])
def test_daily_summary_survives_deleted_execution(deleted: bool, authenticated_client: APIClient) -> None:
    """The daily rollup's optional execution reference cannot prevent persistence."""
    task, execution_id = _claimed_task()
    if deleted:
        assert authenticated_client.delete(reverse("tasks:v1:task-detail", args=[task.pk])).status_code == 204

    summary, _created, _count = _save_daily_summary(
        timezone.now().date() - timedelta(days=1), {"test": 1}, {}, {}, [], execution_id
    )

    assert summary.aggregated_metrics == {"test": 1}
    assert summary.rollup_task_execution_id == (None if deleted else execution_id)


@pytest.mark.parametrize("deleted", [False, True])
def test_anonymized_payload_survives_task_deleted_during_anonymization(
    deleted: bool, authenticated_client: APIClient
) -> None:
    """An admin deleting the task cannot invalidate the optional payload link."""
    task, execution_id = _claimed_task()
    summary_date = timezone.now().date() - timedelta(days=1)
    DailyMetricsSummary.objects.create(summary_date=summary_date, status="aggregated", aggregated_metrics={})

    def anonymize(**kwargs: object) -> dict:
        if deleted:
            assert authenticated_client.delete(reverse("tasks:v1:task-detail", args=[task.pk])).status_code == 204
        return {"statistics": {}}

    with patch("metrics_utility.anonymized_rollups.anonymize_rollups", side_effect=anonymize):
        result = daily_anonymize_and_prepare(summary_date=summary_date.isoformat(), execution_id=execution_id)

    assert result["status"] == "success"
    payload = AnonymizedMetricsPayload.objects.get(pk=result["payload_id"])
    assert payload.anonymization_task_execution_id == (None if deleted else execution_id)
