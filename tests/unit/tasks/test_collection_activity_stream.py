"""Collection re-linking retains activity history for execution provenance."""

import pytest
from django.utils import timezone

from apps.tasks.models import HourlyMetricsCollection, Task
from apps.tasks.tasks_system import _claim_task
from apps.tasks.utils import _persist_collection, generic_collect_metrics

pytestmark = [pytest.mark.unit, pytest.mark.django_db(transaction=True)]


def _claimed_execution() -> tuple[Task, int]:
    task = Task.objects.create(name="Collection audit", function_name="hello_world")
    task, execution = _claim_task(task.pk)
    return task, execution.pk


@pytest.mark.parametrize("deleted", [False, True])
def test_successful_recollection_records_execution_link_change(deleted: bool) -> None:
    """Identical recollection data must still audit a changed execution FK."""
    _first_task, first_execution_id = _claimed_execution()
    second_task, second_execution_id = _claimed_execution()
    timestamp = timezone.now()
    collection = HourlyMetricsCollection.objects.create(
        collector_type="test_collector",
        collection_timestamp=timestamp,
        raw_data={"same": True},
        status="collected",
        task_execution_id=first_execution_id,
    )
    if deleted:
        Task.objects.filter(pk=second_task.pk).delete()

    result = _persist_collection(
        HourlyMetricsCollection, "test_collector", "hourly", timestamp, {"same": True}, {}, second_execution_id
    )

    assert result["status"] == "success"
    collection.refresh_from_db()
    expected = None if deleted else second_execution_id
    assert collection.task_execution_id == expected
    entry = collection.activity_stream_entries.get(operation="update")
    assert entry.changes["changed_fields"]["task_execution"] == [
        str(first_execution_id),
        str(expected) if expected is not None else None,
    ]


def test_failed_recollection_records_execution_link_change() -> None:
    """Updating an existing failed bucket must audit its new execution link."""
    _first_task, first_execution_id = _claimed_execution()
    _second_task, second_execution_id = _claimed_execution()
    timestamp = timezone.now()
    collection = HourlyMetricsCollection.objects.create(
        collector_type="test_collector",
        collection_timestamp=timestamp,
        raw_data={},
        status="failed",
        error_message="same failure",
        task_execution_id=first_execution_id,
    )

    class Collector:
        def __init__(self, db: object):
            pass

        def gather(self) -> None:
            raise RuntimeError("same failure")

    result = generic_collect_metrics(
        "test_collector",
        {"test_collector": {"collector_func": Collector, "rollup_processor": None}},
        "hourly",
        timestamp,
        None,
        task_execution_id=second_execution_id,
    )

    assert result["status"] == "error"
    collection.refresh_from_db()
    assert collection.task_execution_id == second_execution_id
    entry = collection.activity_stream_entries.get(operation="update")
    assert entry.changes["changed_fields"]["task_execution"] == [str(first_execution_id), str(second_execution_id)]
