"""The database, not the worker's process-local tick, owns each occurrence."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connections
from django.utils import timezone

from apps.tasks.cron_scheduler import UnifiedTaskScheduler
from apps.tasks.models import SchedulerHeartbeat, Task
from apps.tasks.tasks_system import _claim_task, process_due_tasks
from apps.tasks.v1.serializers import TaskSerializer

PUBLISH = "apps.tasks.tasks_system.submit_task_to_dispatcher"


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_concurrent_workers_materialize_one_occurrence():
    now = timezone.now()
    template = Task.objects.create(
        name="concurrent", function_name="hello_world", cron_expression="* * * * *", next_run_at=now
    )
    barrier = Barrier(2, timeout=10)

    def run():
        try:
            snapshot = Task.objects.get(pk=template.pk)
            barrier.wait()
            UnifiedTaskScheduler()._advance_template(snapshot, now, {})
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)

    template.refresh_from_db()
    assert template.next_run_at > now
    child = Task.objects.get(name__startswith="concurrent (Execution")
    assert child.cron_expression is None
    assert child.status == "pending"
    assert _claim_task(child.pk)[0].pk == child.pk
    assert _claim_task(child.pk) == (None, None)


@pytest.mark.unit
@pytest.mark.django_db
class TestDispatcherdScheduling:
    def test_failed_child_insert_rolls_back_cursor(self):
        now = timezone.now()
        template = Task.objects.create(
            name="rollback", function_name="hello_world", cron_expression="* * * * *", next_run_at=now
        )
        with (
            patch.object(Task.objects, "create", side_effect=RuntimeError("interrupted")),
            pytest.raises(RuntimeError, match="interrupted"),
        ):
            UnifiedTaskScheduler()._advance_template(template, now, {})
        template.refresh_from_db()
        assert template.next_run_at == now

    def test_first_scan_and_cron_change(self):
        template = Task.objects.create(name="schedule", function_name="hello_world", cron_expression="5 * * * *")
        scheduler = UnifiedTaskScheduler()
        now = timezone.now().replace(minute=4, second=45, microsecond=0) + timedelta(hours=1)
        scheduler._advance_template(template, now, {})
        template.refresh_from_db()
        assert template.next_run_at == now + timedelta(seconds=15)
        assert not Task.objects.filter(name__startswith="schedule (Execution").exists()
        TaskSerializer().update(template, {"cron_expression": "10 * * * *"})
        template.refresh_from_db()
        assert template.next_run_at is None
        scheduler._advance_template(template, now, {})
        template.refresh_from_db()
        assert template.next_run_at.minute == 10

    def test_first_tick_after_minute_boundary_and_repeated_scans(self):
        template = Task.objects.create(
            name="hourly", function_name="collect_hourly_metrics", cron_expression="0 * * * *", max_attempts=7
        )
        now = timezone.now().replace(minute=0, second=8, microsecond=0) + timedelta(hours=1)
        with patch("apps.tasks.cron_scheduler.timezone.now", return_value=now), patch(PUBLISH) as publish:
            UnifiedTaskScheduler()._dispatch_due_tasks()
            UnifiedTaskScheduler()._dispatch_due_tasks()
        publish.assert_called_once()
        child = Task.objects.get(name__startswith="hourly (Execution")
        assert child.max_attempts == 7
        assert child.task_data["hour_timestamp"] == (now - timedelta(hours=1, seconds=8)).isoformat()
        template.refresh_from_db()
        assert template.next_run_at == now + timedelta(hours=1, seconds=-8)

    def test_lost_publication_is_retried_after_expiry(self):
        task = Task.objects.create(name="lost", function_name="hello_world")
        scheduler = UnifiedTaskScheduler()
        with patch(PUBLISH, side_effect=RuntimeError("offline")) as publish:
            scheduler._dispatch_due_tasks()
            scheduler._dispatch_due_tasks()
            publish.assert_called_once()
        Task.objects.filter(pk=task.pk).update(next_run_at=timezone.now() - timedelta(seconds=1))
        with patch(PUBLISH) as publish:
            scheduler._dispatch_due_tasks()
            publish.assert_called_once_with(task)

    def test_only_due_enabled_pending_rows_are_published(self):
        now = timezone.now()
        due = Task.objects.create(name="due", function_name="hello_world", scheduled_time=now)
        for name, fields in [
            ("future", {"scheduled_time": now + timedelta(hours=1)}),
            ("done", {"status": "completed"}),
            ("cancelled", {"status": "cancelled"}),
            ("disabled", {"task_data": {"_feature_flag": "OFF"}}),
            (
                "disabled cron",
                {"cron_expression": "* * * * *", "next_run_at": now, "task_data": {"_feature_flag": "OFF"}},
            ),
            ("invalid cron", {"cron_expression": "invalid"}),
        ]:
            Task.objects.create(name=name, function_name="hello_world", **fields)
        with patch("apps.tasks.task_groups.get_feature_enabled_from_db", return_value=False), patch(PUBLISH) as publish:
            UnifiedTaskScheduler()._dispatch_due_tasks()
        publish.assert_called_once_with(due)
        assert not Task.objects.filter(name__startswith="disabled cron (Execution").exists()

    def test_heartbeat_only_after_ready_scan(self):
        reader = UnifiedTaskScheduler()
        with (
            patch("apps.tasks.cron_scheduler.close_old_connections"),
            patch("apps.tasks.utils.awx_db_ready", side_effect=[False, True]),
            patch.object(UnifiedTaskScheduler, "_cleanup_stale_advisory_locks"),
            patch(PUBLISH),
        ):
            process_due_tasks()
            assert not reader.running
            process_due_tasks()
            assert reader.running
        SchedulerHeartbeat.objects.update(last_tick=timezone.now() - timedelta(minutes=1))
        assert not reader.running
