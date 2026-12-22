"""Cancelling only applies to pending or running tasks, as checked on the locked row."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue

import pytest
from django.db import close_old_connections, connection, connections, transaction

from apps.tasks.models import Task
from tests.unit.tasks.test_task_patch_locking import _wait_for_lock

pytestmark = pytest.mark.unit


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["pending", "running"])
def test_cancel_records_completion_time(status):
    task = Task.objects.create(name="t", function_name="hello_world", status=status)

    assert task.cancel() is True

    task.refresh_from_db()
    assert task.status == "cancelled"
    assert task.completed_at is not None


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_cancel_leaves_other_states_alone(status):
    task = Task.objects.create(name="t", function_name="hello_world", status=status)

    assert task.cancel() is False

    task.refresh_from_db()
    assert task.status == status


@pytest.mark.django_db(transaction=True)
def test_cancel_waiting_for_a_completion_does_not_overwrite_it():
    """The status check runs after the lock wait, against the completed row."""
    task = Task.objects.create(name="t", function_name="hello_world", status="running")
    backend: Queue[int] = Queue()

    def cancel() -> bool:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '5s'")
                cursor.execute("SELECT pg_backend_pid()")
                backend.put(cursor.fetchone()[0])
            return Task.objects.get(pk=task.pk).cancel()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            Task.objects.select_for_update().get(pk=task.pk)
            future = executor.submit(cancel)
            _wait_for_lock(backend.get(timeout=5))
            Task.objects.filter(pk=task.pk).update(status="completed", result_data={"saved": True})
        assert future.result(timeout=10) is False

    task.refresh_from_db()
    assert task.status == "completed"
    assert task.result_data == {"saved": True}


@pytest.mark.django_db
def test_cancelled_running_task_is_not_retried_after_its_worker_fails():
    """Cancelling a running task keeps its failure from being retried."""
    from apps.tasks.cron_scheduler import UnifiedTaskScheduler
    from apps.tasks.tasks_system import _claim_task
    from apps.tasks.utils import handle_task_error

    pending = Task.objects.create(name="t", function_name="hello_world", max_attempts=3)
    task, execution = _claim_task(pending.pk)
    assert Task.objects.get(pk=task.pk).cancel() is True

    handle_task_error(task, execution, error_message="boom")
    UnifiedTaskScheduler()._retry_failed_tasks()

    task.refresh_from_db()
    execution.refresh_from_db()
    assert task.status == "cancelled"
    assert execution.status == "failed"
