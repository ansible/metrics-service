from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.tasks.cron_scheduler import UnifiedTaskScheduler, _inject_dispatch_timestamps


@pytest.mark.unit
@pytest.mark.django_db
class TestCleanupStaleAdvisoryLocks:
    """Test _cleanup_stale_advisory_locks in the scheduler."""

    def test_terminates_stale_sessions(self):
        """Sessions holding advisory locks idle beyond the timeout are terminated."""
        scheduler = UnifiedTaskScheduler()

        fake_hash_values = [(999000,), (999001,)]
        stale_pids = [(201,), (202,)]

        mock_cursor = MagicMock()
        mock_cursor.fetchall.side_effect = [fake_hash_values, stale_pids]
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)

        with patch("django.db.connection") as mock_conn:
            mock_conn.cursor.return_value = mock_cursor
            scheduler._cleanup_stale_advisory_locks()

        calls = mock_cursor.execute.call_args_list
        expected_lock_ids = [h % (2**63) for (h,) in fake_hash_values]
        pid_query_call = [c for c in calls if "pg_locks" in str(c)]
        assert len(pid_query_call) == 1
        assert pid_query_call[0][0][1][1] == expected_lock_ids

        assert any("pg_terminate_backend" in str(c) and 201 in c[0][1] for c in calls)
        assert any("pg_terminate_backend" in str(c) and 202 in c[0][1] for c in calls)

    def test_skips_when_no_stale_locks(self):
        """No termination calls when there are no stale advisory locks."""
        scheduler = UnifiedTaskScheduler()

        fake_hash_values = [(999000,)]

        mock_cursor = MagicMock()
        mock_cursor.fetchall.side_effect = [fake_hash_values, []]
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)

        with patch("django.db.connection") as mock_conn:
            mock_conn.cursor.return_value = mock_cursor
            scheduler._cleanup_stale_advisory_locks()

        calls = mock_cursor.execute.call_args_list
        assert not any("pg_terminate_backend" in str(c) for c in calls)

    def test_only_targets_known_task_lock_names(self):
        """The hashtext query is scoped to TASK_LOCKS names, not arbitrary locks."""
        from apps.tasks.tasks import TASK_LOCKS

        scheduler = UnifiedTaskScheduler()

        mock_cursor = MagicMock()
        mock_cursor.fetchall.side_effect = [[(1,)], []]
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)

        with patch("django.db.connection") as mock_conn:
            mock_conn.cursor.return_value = mock_cursor
            scheduler._cleanup_stale_advisory_locks()

        hashtext_call = mock_cursor.execute.call_args_list[0]
        assert "hashtext" in hashtext_call[0][0]
        passed_names = set(hashtext_call[0][1][0])
        assert passed_names == TASK_LOCKS

    def test_hashtext_lookup_cached_per_instance(self):
        """The hashtext lookup runs once per instance; pg_locks runs on every call."""
        scheduler = UnifiedTaskScheduler()

        mock_cursor = MagicMock()
        mock_cursor.fetchall.side_effect = [[(999000,)], [], []]
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)

        with patch("django.db.connection") as mock_conn:
            mock_conn.cursor.return_value = mock_cursor
            scheduler._cleanup_stale_advisory_locks()
            scheduler._cleanup_stale_advisory_locks()

        calls = mock_cursor.execute.call_args_list
        assert sum(1 for c in calls if "hashtext" in str(c)) == 1
        assert sum(1 for c in calls if "pg_locks" in str(c)) == 2
        assert scheduler._lock_ids == [999000]

    def test_fresh_instance_runs_hashtext_lookup_again(self):
        """Caching is per instance, so a new scheduler re-resolves its lock IDs."""
        mock_cursor = MagicMock()
        mock_cursor.fetchall.side_effect = [[(999000,)], [], [(999000,)], []]
        mock_cursor.__enter__ = MagicMock(return_value=mock_cursor)
        mock_cursor.__exit__ = MagicMock(return_value=False)

        with patch("django.db.connection") as mock_conn:
            mock_conn.cursor.return_value = mock_cursor
            UnifiedTaskScheduler()._cleanup_stale_advisory_locks()
            UnifiedTaskScheduler()._cleanup_stale_advisory_locks()

        calls = mock_cursor.execute.call_args_list
        assert sum(1 for c in calls if "hashtext" in str(c)) == 2

    def test_handles_db_error_gracefully(self):
        """Database errors in lock cleanup are caught and logged, not raised."""
        scheduler = UnifiedTaskScheduler()

        with patch("django.db.connection") as mock_conn:
            mock_conn.cursor.side_effect = Exception("connection lost")
            scheduler._cleanup_stale_advisory_locks()


@pytest.mark.unit
@pytest.mark.django_db
class TestSchedulerQueryEfficiency:
    """Scheduler hot paths must not fetch large or unused Task columns."""

    def test_fail_stuck_tasks_selects_only_ids(self, user):
        """_fail_stuck_tasks must not load task_data/result_data JSONB payloads."""
        from apps.tasks.models import Task

        task = Task.objects.create(
            name="Heavy Stuck Task",
            function_name="hello_world",
            task_data={"payload": "x" * 100},
            created_by=user,
        )
        Task.objects.filter(id=task.id).update(
            status="running",
            started_at=timezone.now() - timedelta(hours=2),
        )

        scheduler = UnifiedTaskScheduler()
        with CaptureQueriesContext(connection) as ctx:
            scheduler._fail_stuck_tasks()

        task_selects = [
            q["sql"]
            for q in ctx.captured_queries
            if 'FROM "tasks_task"' in q["sql"] and q["sql"].lstrip().upper().startswith("SELECT")
        ]
        assert task_selects, "expected an id lookup against tasks_task"
        for sql in task_selects:
            assert "task_data" not in sql
            assert "result_data" not in sql

        task.refresh_from_db()
        assert task.status == "failed"

    @pytest.mark.parametrize("method_name", ["immediate_tasks", "scheduled_tasks", "recurring_tasks"])
    def test_task_discovery_querysets_defer_large_columns(self, user, method_name):
        """Discovery querysets omit result_data, error_message and description."""
        from apps.tasks.models import Task

        Task.objects.create(name="Immediate", function_name="hello_world", task_data={}, created_by=user)
        Task.objects.create(
            name="Scheduled",
            function_name="hello_world",
            task_data={},
            created_by=user,
            scheduled_time=timezone.now() + timedelta(hours=1),
        )
        Task.objects.create(
            name="Recurring",
            function_name="hello_world",
            task_data={},
            created_by=user,
            cron_expression="0 * * * *",
        )

        with CaptureQueriesContext(connection) as ctx:
            list(getattr(Task, method_name)())

        sql = ctx.captured_queries[-1]["sql"]
        assert 'FROM "tasks_task"' in sql
        assert "result_data" not in sql
        assert "error_message" not in sql
        assert "description" not in sql

    def test_retry_failed_tasks_scan_defers_large_columns(self, user):
        """The retry scan omits result payloads but keeps task_data for the retry delay."""
        from apps.tasks.models import Task

        retryable_ids = []
        for index in range(3):
            task = Task.objects.create(
                name=f"Retry Scan {index}",
                function_name="hello_world",
                task_data={"retry_delay_seconds": 10},
                created_by=user,
                status="failed",
                max_attempts=3,
                result_data={"blob": "x" * 1000},
                error_message="boom",
                description="heavy description",
            )
            Task.objects.filter(id=task.id).update(attempts=index)
            retryable_ids.append(task.id)
        exhausted = Task.objects.create(
            name="Retry Scan Exhausted",
            function_name="hello_world",
            task_data={"retry_delay_seconds": 10},
            created_by=user,
            status="failed",
            max_attempts=3,
            result_data={"blob": "x" * 1000},
        )
        Task.objects.filter(id=exhausted.id).update(attempts=3)

        scheduler = UnifiedTaskScheduler()
        with CaptureQueriesContext(connection) as ctx:
            scheduler._retry_failed_tasks()

        task_selects = [
            q["sql"]
            for q in ctx.captured_queries
            if 'FROM "tasks_task"' in q["sql"] and q["sql"].lstrip().upper().startswith("SELECT")
        ]
        # Exactly one SELECT: the deferred scan itself. Reading a deferred column
        # would issue an additional per-row lazy SELECT.
        assert len(task_selects) == 1
        sql = task_selects[0]
        assert "task_data" in sql
        assert "result_data" not in sql
        assert "error_message" not in sql
        assert "description" not in sql

        retryable = Task.objects.filter(id__in=retryable_ids).order_by("attempts")
        assert list(retryable.values_list("status", flat=True)) == ["pending", "pending", "pending"]
        assert list(retryable.values_list("attempts", flat=True)) == [0, 1, 2]
        exhausted.refresh_from_db()
        assert exhausted.status == "failed"
        assert exhausted.scheduled_time is None


@pytest.mark.unit
class TestInjectDispatchTimestamps:
    """
    Test that _inject_dispatch_timestamps pins the correct time-window key into
    task_data at dispatch time so retries always collect the originally intended window.
    """

    def test_injects_hour_timestamp_for_hourly_collector(self):
        """collect_hourly_metrics tasks get hour_timestamp set to the previous full hour."""
        fixed_now = timezone.now().replace(minute=30, second=0, microsecond=0)
        expected = (fixed_now.replace(minute=0) - timedelta(hours=1)).isoformat()

        with patch("apps.tasks.cron_scheduler.timezone") as mock_tz:
            mock_tz.now.return_value = fixed_now
            result = _inject_dispatch_timestamps("collect_hourly_metrics", {"collector_type": "unified_jobs"})

        assert result["hour_timestamp"] == expected

    def test_injects_collection_timestamp_for_snapshot_collector(self):
        """collect_snapshot_metrics tasks get collection_timestamp set to yesterday at 23:00."""
        fixed_now = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        expected = (fixed_now.replace(hour=23) - timedelta(days=1)).isoformat()

        with patch("apps.tasks.cron_scheduler.timezone") as mock_tz:
            mock_tz.now.return_value = fixed_now
            result = _inject_dispatch_timestamps("collect_snapshot_metrics", {"collector_type": "config"})

        assert result["collection_timestamp"] == expected

    def test_does_not_overwrite_existing_hour_timestamp(self):
        """An explicit hour_timestamp already in task_data must not be replaced."""
        fixed_ts = "2024-01-15T10:00:00+00:00"
        result = _inject_dispatch_timestamps(
            "collect_hourly_metrics", {"collector_type": "unified_jobs", "hour_timestamp": fixed_ts}
        )
        assert result["hour_timestamp"] == fixed_ts

    def test_does_not_modify_unrelated_functions(self):
        """Functions not in the injection map are returned unchanged."""
        original = {"some_key": "some_value"}
        result = _inject_dispatch_timestamps("hello_world", original)
        assert result == original

    def test_returns_a_copy_not_the_original_dict(self):
        """The original task_data dict must not be mutated."""
        original = {"collector_type": "unified_jobs"}
        result = _inject_dispatch_timestamps("collect_hourly_metrics", original)
        assert "hour_timestamp" not in original
        assert "hour_timestamp" in result

    def test_injects_hour_timestamp_for_daily_collector(self):
        """collect_daily_metrics tasks get hour_timestamp set to today's midnight (UTC)."""
        fixed_now = timezone.now().replace(hour=14, minute=30, second=0, microsecond=0)
        expected = fixed_now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()

        with patch("apps.tasks.cron_scheduler.timezone") as mock_tz:
            mock_tz.now.return_value = fixed_now
            result = _inject_dispatch_timestamps("collect_daily_metrics", {"collector_type": "task_executions_service"})

        assert result["hour_timestamp"] == expected

    def test_does_not_overwrite_existing_hour_timestamp_for_daily_collector(self):
        """An explicit hour_timestamp already in daily task_data must not be replaced."""
        fixed_ts = "2024-01-15T00:00:00+00:00"
        result = _inject_dispatch_timestamps(
            "collect_daily_metrics",
            {"collector_type": "task_executions_service", "hour_timestamp": fixed_ts},
        )
        assert result["hour_timestamp"] == fixed_ts

    def test_injects_hour_timestamp_for_indirect_nodes_collector(self):
        """collect_hourly_metrics indirect_managed_nodes tasks get hour_timestamp set to the previous full hour."""
        fixed_now = timezone.now().replace(minute=45, second=0, microsecond=0)
        expected = (fixed_now.replace(minute=0) - timedelta(hours=1)).isoformat()

        with patch("apps.tasks.cron_scheduler.timezone") as mock_tz:
            mock_tz.now.return_value = fixed_now
            result = _inject_dispatch_timestamps("collect_hourly_metrics", {"collector_type": "indirect_managed_nodes"})

        assert result["hour_timestamp"] == expected

    def test_does_not_overwrite_existing_hour_timestamp_for_indirect_nodes(self):
        """An explicit hour_timestamp in indirect_managed_nodes task_data must not be replaced."""
        fixed_ts = "2024-01-15T09:00:00+00:00"
        result = _inject_dispatch_timestamps(
            "collect_hourly_metrics", {"collector_type": "indirect_managed_nodes", "hour_timestamp": fixed_ts}
        )
        assert result["hour_timestamp"] == fixed_ts


@pytest.mark.unit
@pytest.mark.django_db
class TestStuckTaskDetection:
    """Test stuck task detection in _periodic_database_sync."""

    def _run_sync(self, scheduler):
        """Run _periodic_database_sync with scheduling methods and connection teardown stubbed out."""
        from apps.tasks.models import Task

        with (
            patch("apps.tasks.cron_scheduler.close_old_connections"),
            patch("apps.tasks.utils.awx_db_ready", return_value=True),
            patch.object(Task, "immediate_tasks", return_value=[]),
            patch.object(Task, "scheduled_tasks", return_value=[]),
            patch.object(scheduler, "_dispatch_due_tasks"),
        ):
            scheduler._periodic_database_sync()

    def test_fails_task_stuck_beyond_timeout(self, user):
        """Task running longer than TASK_TIMEOUT is marked failed (non-retryable)."""
        from apps.tasks.models import Task

        task = Task.objects.create(
            name="Stuck Task",
            function_name="hello_world",
            task_data={},
            created_by=user,
            status="running",
            max_attempts=1,
        )
        Task.objects.filter(id=task.id).update(started_at=timezone.now() - timedelta(hours=2), attempts=1)

        self._run_sync(UnifiedTaskScheduler())

        task.refresh_from_db()
        assert task.status == "failed"
        assert task.completed_at is not None
        assert task.error_message != ""

    def test_ignores_task_within_timeout(self, user):
        """Task running less than TASK_TIMEOUT is left alone."""
        from apps.tasks.models import Task

        task = Task.objects.create(
            name="Running Task",
            function_name="hello_world",
            task_data={},
            created_by=user,
            status="running",
        )
        Task.objects.filter(id=task.id).update(
            started_at=timezone.now() - timedelta(seconds=settings.TASK_TIMEOUT // 2)
        )

        self._run_sync(UnifiedTaskScheduler())

        assert Task.objects.get(id=task.id).status == "running"

    def test_ignores_task_with_no_started_at(self, running_task):
        """Task with no started_at is not touched."""
        from apps.tasks.models import Task

        Task.objects.filter(id=running_task.id).update(started_at=None)

        self._run_sync(UnifiedTaskScheduler())

        assert Task.objects.get(id=running_task.id).status == "running"

    def test_fails_associated_task_execution(self, user):
        """TaskExecution record for a stuck task is also marked failed."""
        from apps.tasks.models import Task, TaskExecution

        task = Task.objects.create(
            name="Stuck Task",
            function_name="hello_world",
            task_data={},
            created_by=user,
            status="running",
        )
        Task.objects.filter(id=task.id).update(started_at=timezone.now() - timedelta(hours=2))
        task.refresh_from_db()

        execution = TaskExecution.objects.create(task=task, status="running")

        self._run_sync(UnifiedTaskScheduler())

        execution.refresh_from_db()
        assert execution.status == "failed"
        assert execution.completed_at is not None


@pytest.mark.unit
@pytest.mark.django_db
class TestRetryFailedTasks:
    """Test _retry_failed_tasks picks up failed retryable tasks."""

    def _run_sync(self, scheduler):
        """Run _periodic_database_sync with scheduling methods and connection teardown stubbed out."""
        from apps.tasks.models import Task

        with (
            patch("apps.tasks.cron_scheduler.close_old_connections"),
            patch("apps.tasks.utils.awx_db_ready", return_value=True),
            patch.object(Task, "immediate_tasks", return_value=[]),
            patch.object(Task, "scheduled_tasks", return_value=[]),
            patch.object(scheduler, "_dispatch_due_tasks"),
        ):
            scheduler._periodic_database_sync()

    @pytest.mark.parametrize("cron_expression", [None, ""])
    def test_retries_failed_task_with_remaining_attempts(self, user, cron_expression):
        """A failed task with attempts < max_attempts is retried."""
        from apps.tasks.models import Task

        task = Task.objects.create(
            name="Retryable Task",
            cron_expression=cron_expression,
            function_name="hello_world",
            task_data={},
            created_by=user,
            status="failed",
            max_attempts=3,
        )
        Task.objects.filter(id=task.id).update(attempts=1)

        self._run_sync(UnifiedTaskScheduler())

        task.refresh_from_db()
        assert task.status == "pending"
        assert task.scheduled_time is not None

    def test_retries_multiple_rows_state_delay_and_attempts(self, user):
        """Multiple failed rows are retried with backoff delays; attempts are preserved."""
        from apps.tasks.models import Task
        from apps.tasks.tasks_system import compute_retry_delay

        before = timezone.now()
        rows = []
        for attempts in (0, 1, 2):
            task = Task.objects.create(
                name=f"Backoff {attempts}",
                function_name="hello_world",
                task_data={"retry_delay_seconds": 10},
                created_by=user,
                status="failed",
                max_attempts=5,
                result_data={"blob": "x" * 500},
                error_message="boom",
            )
            Task.objects.filter(id=task.id).update(attempts=attempts)
            rows.append((task, attempts))

        exhausted = Task.objects.create(
            name="Backoff Exhausted",
            function_name="hello_world",
            task_data={"retry_delay_seconds": 10},
            created_by=user,
            status="failed",
            max_attempts=2,
            error_message="boom",
        )
        Task.objects.filter(id=exhausted.id).update(attempts=2)

        UnifiedTaskScheduler()._retry_failed_tasks()

        for task, attempts in rows:
            task.refresh_from_db()
            assert task.status == "pending"
            assert task.attempts == attempts  # attempts are not reset by a retry
            assert task.error_message == ""
            assert task.started_at is None
            assert task.completed_at is None
            expected_delay = compute_retry_delay(10, attempts)
            assert expected_delay == (10 if attempts <= 1 else 20)
            assert task.scheduled_time is not None
            delta = (task.scheduled_time - before).total_seconds()
            assert expected_delay - 1 <= delta <= expected_delay + 10

        exhausted.refresh_from_db()
        assert exhausted.status == "failed"
        assert exhausted.scheduled_time is None

    def test_skips_failed_task_at_max_attempts(self, user):
        """A failed task with attempts >= max_attempts is not retried."""
        from apps.tasks.models import Task

        task = Task.objects.create(
            name="Exhausted Task",
            function_name="hello_world",
            task_data={},
            created_by=user,
            status="failed",
            max_attempts=3,
        )
        Task.objects.filter(id=task.id).update(attempts=3)

        self._run_sync(UnifiedTaskScheduler())

        task.refresh_from_db()
        assert task.status == "failed"

    def test_skips_recurring_template_tasks(self, user):
        """Recurring (cron) template tasks are never retried by the periodic check."""
        from apps.tasks.models import Task

        task = Task.objects.create(
            name="Recurring Template",
            function_name="hello_world",
            task_data={},
            created_by=user,
            status="failed",
            max_attempts=3,
            cron_expression="0 * * * *",
        )
        Task.objects.filter(id=task.id).update(attempts=1)

        self._run_sync(UnifiedTaskScheduler())

        task.refresh_from_db()
        assert task.status == "failed"

    def test_stuck_task_then_retried_in_same_sync(self, user):
        """A stuck task force-failed by _fail_stuck_tasks is retried in the same sync tick."""
        from apps.tasks.models import Task

        task = Task.objects.create(
            name="Stuck Then Retry",
            function_name="hello_world",
            task_data={},
            created_by=user,
            status="running",
            max_attempts=3,
        )
        Task.objects.filter(id=task.id).update(
            attempts=1,
            started_at=timezone.now() - timedelta(hours=2),
        )

        self._run_sync(UnifiedTaskScheduler())

        task.refresh_from_db()
        assert task.status == "pending"
        assert task.scheduled_time is not None


@pytest.mark.unit
@pytest.mark.django_db
class TestTaskFeatureFlagCache:
    """Test _task_feature_flag_enabled caching semantics."""

    def test_caches_flag_lookup_in_supplied_dict(self):
        scheduler = UnifiedTaskScheduler()
        task = MagicMock(task_data={"_feature_flag": "CACHED_FLAG"})
        feature_flags = {}

        with patch("apps.tasks.task_groups.get_feature_enabled_from_db", return_value=False) as mock_get:
            assert scheduler._task_feature_flag_enabled(task, feature_flags) is False
            assert scheduler._task_feature_flag_enabled(task, feature_flags) is False

        mock_get.assert_called_once_with("CACHED_FLAG")
        assert feature_flags == {"CACHED_FLAG": False}

    def test_bypasses_cache_without_a_flag_dict(self):
        scheduler = UnifiedTaskScheduler()
        task = MagicMock(task_data={"_feature_flag": "UNCACHED_FLAG"})

        with patch("apps.tasks.task_groups.get_feature_enabled_from_db", return_value=True) as mock_get:
            assert scheduler._task_feature_flag_enabled(task) is True
            assert scheduler._task_feature_flag_enabled(task) is True

        assert mock_get.call_count == 2
