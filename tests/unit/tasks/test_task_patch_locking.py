"""Task edits must not restore stale lifecycle fields."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic

import pytest
from django.db import close_old_connections, connection, connections, transaction
from rest_framework.reverse import reverse
from rest_framework.test import APIClient

from apps.tasks.models import Task

pytestmark = [pytest.mark.unit, pytest.mark.django_db(transaction=True)]


def test_patch_waiting_for_completion_preserves_terminal_state(authenticated_client: APIClient) -> None:
    """A validated PATCH must not overwrite a concurrent task completion."""
    task = Task.objects.create(name="before", function_name="hello_world", status="running")
    url = reverse("tasks:v1:task-detail", args=[task.pk])
    backend: Queue[int] = Queue()

    def patch_task() -> int:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '5s'")
                cursor.execute("SET statement_timeout = '10s'")
                cursor.execute("SELECT pg_backend_pid()")
                backend.put(cursor.fetchone()[0])
            return authenticated_client.patch(url, {"name": "after"}, format="json").status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            Task.objects.select_for_update().get(pk=task.pk)
            future = executor.submit(patch_task)
            _wait_for_lock(backend.get(timeout=5))
            Task.objects.filter(pk=task.pk).update(status="completed", result_data={"saved": True})
        assert future.result(timeout=10) == 200

    task.refresh_from_db()
    assert task.name == "after"
    assert task.status == "completed"
    assert task.result_data == {"saved": True}


def _wait_for_lock(backend_pid: int) -> None:
    """Wait for the competing connection to reach a real PostgreSQL lock."""
    deadline = monotonic() + 5
    pause = Event()
    while monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [backend_pid])
            if cursor.fetchone()[0]:
                return
        pause.wait(0.01)
    pytest.fail("The PATCH never reached the held database lock")
