"""SQL Server stale-lock recovery must fail safely and visibly."""

import logging
from unittest.mock import MagicMock, patch

import pytest

from apps.tasks.cron_scheduler import UnifiedTaskScheduler


@pytest.mark.unit
def test_sql_server_stale_lock_cleanup_fails_without_executing_sql():
    connection = MagicMock(vendor="microsoft")

    with (
        patch("django.db.connection", connection),
        pytest.raises(RuntimeError, match="SQL Server.*stale.*lock.*recovery"),
    ):
        UnifiedTaskScheduler()._cleanup_stale_advisory_locks()

    connection.cursor.assert_not_called()


@pytest.mark.unit
def test_periodic_sync_logs_sql_server_recovery_failure(caplog):
    scheduler = UnifiedTaskScheduler()
    connection = MagicMock(vendor="microsoft")

    with (
        caplog.at_level(logging.ERROR, logger="apps.tasks.cron_scheduler"),
        patch("apps.tasks.cron_scheduler.logger.handlers", [caplog.handler]),
        patch("django.db.connection", connection),
        patch("apps.tasks.cron_scheduler.close_old_connections"),
        patch.object(scheduler, "_fail_stuck_tasks"),
        patch.object(scheduler, "_retry_failed_tasks"),
        patch.object(scheduler, "_check_db_readiness_and_log", return_value=True),
        patch("apps.tasks.models.Task.immediate_tasks", return_value=[]),
        patch("apps.tasks.models.Task.scheduled_tasks", return_value=[]),
        patch("apps.tasks.models.Task.recurring_tasks", return_value=[]),
    ):
        scheduler._periodic_database_sync()

    assert "SQL Server stale advisory lock recovery is unsupported" in caplog.text
    connection.cursor.assert_not_called()


@pytest.mark.unit
def test_postgresql_stale_lock_cleanup_preserves_existing_queries():
    scheduler = UnifiedTaskScheduler()
    cursor = MagicMock()
    cursor.fetchall.side_effect = [[(-1,), (42,)], [(201,)]]
    connection = MagicMock(vendor="postgresql")
    connection.cursor.return_value.__enter__.return_value = cursor

    with patch("django.db.connection", connection):
        scheduler._cleanup_stale_advisory_locks()

    calls = cursor.execute.call_args_list
    assert "hashtext" in calls[0].args[0]
    assert "pg_locks" in calls[1].args[0]
    assert calls[1].args[1][1] == [2**63 - 1, 42]
    assert calls[2].args == ("SELECT pg_terminate_backend(%s)", [201])
