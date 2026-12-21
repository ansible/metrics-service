"""A worker's result only lands on the Task while the Task is still running that worker's claim."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue

import pytest
from django.db import close_old_connections, connection, connections, transaction
from django.utils import timezone

from apps.tasks.models import Task, TaskExecution
from apps.tasks.tasks_system import _claim_task
from apps.tasks.utils import handle_task_error, update_task_status
from tests.unit.tasks.test_task_patch_locking import _wait_for_lock

pytestmark = pytest.mark.unit


def _claimed(**kwargs):
    task = Task.objects.create(name="t", function_name="hello_world", **kwargs)
    return _claim_task(task.pk)


@pytest.mark.django_db
@pytest.mark.parametrize("outcome", ["failed", "error"])
def test_failure_after_cancellation_keeps_the_task_cancelled(outcome):
    """Cancel while running, then the worker fails: the Task stays cancelled, so it is not retried."""
    task, execution = _claimed(max_attempts=3)
    Task.objects.filter(pk=task.pk).update(status="cancelled")

    if outcome == "error":
        handle_task_error(task, execution, error_message="boom")
    else:
        update_task_status(task, execution, status="failed", error_message="boom")

    task.refresh_from_db()
    execution.refresh_from_db()
    assert task.status == "cancelled"
    assert task.error_message == ""
    assert execution.status == "failed"


@pytest.mark.django_db
def test_success_after_cancellation_completes_the_task():
    """Cancelling does not stop the worker, so work that did complete is recorded."""
    task, execution = _claimed()
    Task.objects.filter(pk=task.pk).update(status="cancelled")

    update_task_status(task, execution, status="completed", result_data={"r": 1})

    task.refresh_from_db()
    execution.refresh_from_db()
    assert task.status == execution.status == "completed"
    assert task.result_data == {"r": 1}


@pytest.mark.django_db
def test_late_result_does_not_overwrite_a_timeout():
    """Timed out to failed (and so up for retry): a late result changes neither the Task nor the attempt."""
    task, execution = _claimed(max_attempts=3)
    Task.objects.filter(pk=task.pk).update(status="failed", error_message="timed out")
    TaskExecution.objects.filter(pk=execution.pk).update(status="failed", error_message="timed out")

    update_task_status(task, execution, status="completed", result_data={"r": 1})

    task.refresh_from_db()
    execution.refresh_from_db()
    assert (task.status, task.error_message) == ("failed", "timed out")
    assert (execution.status, execution.error_message) == ("failed", "timed out")


@pytest.mark.django_db
def test_late_result_does_not_overwrite_a_newer_claim():
    """Timeout -> retry -> new claim: the old worker's result touches neither the Task nor the new attempt."""
    task, old_execution = _claimed(max_attempts=3)
    # What timeout recovery does to an overdue attempt.
    Task.objects.filter(pk=task.pk).update(status="failed", started_at=timezone.now() - timedelta(hours=2))
    TaskExecution.objects.filter(pk=old_execution.pk).update(status="failed", error_message="timed out")
    assert Task.objects.get(pk=task.pk).retry()
    _, new_execution = _claim_task(task.pk)

    update_task_status(task, old_execution, status="completed", result_data={"stale": True})

    task.refresh_from_db()
    old_execution.refresh_from_db()
    new_execution.refresh_from_db()
    assert (task.status, task.attempts) == ("running", 2)
    assert task.result_data != {"stale": True}
    assert old_execution.status == "failed"
    assert new_execution.status == "running"


@pytest.mark.django_db(transaction=True)
def test_failure_waiting_for_a_cancellation_lock_keeps_it_cancelled():
    """The check is evaluated after the lock wait, against the cancelled row."""
    task, execution = _claimed()
    backend: Queue[int] = Queue()

    def finish() -> None:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '5s'")
                cursor.execute("SELECT pg_backend_pid()")
                backend.put(cursor.fetchone()[0])
            update_task_status(task, execution, status="failed", error_message="boom")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            Task.objects.select_for_update().get(pk=task.pk)
            future = executor.submit(finish)
            _wait_for_lock(backend.get(timeout=5))
            Task.objects.filter(pk=task.pk).update(status="cancelled")
        future.result(timeout=10)

    task.refresh_from_db()
    execution.refresh_from_db()
    assert task.status == "cancelled"
    assert execution.status == "failed"
