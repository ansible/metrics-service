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
def test_periodic_sync_skips_sql_server_stale_lock_cleanup_and_warns_once(caplog, monkeypatch):
    """A healthy SQL Server scheduler must not log an error on every tick.

    Session-owned application locks cannot be released by the scheduler, so the
    PostgreSQL-only cleanup is unsupported there. It is skipped instead of being
    raised into the periodic-sync catch-all (which logged "Error in periodic
    database sync" every 30 seconds); the limitation is reported once, and the
    stuck-task and retry checks keep running.
    """
    # In the default development mode the "apps" logger does not propagate, so
    # caplog (attached to the root logger) would miss the warning; CI runs with
    # METRICS_SERVICE_MODE=test where it does propagate.
    monkeypatch.setattr(logging.getLogger("apps"), "propagate", True)
    scheduler = UnifiedTaskScheduler()
    connection = MagicMock(vendor="microsoft")

    with (
        caplog.at_level(logging.WARNING, logger="apps.tasks.cron_scheduler"),
        patch("django.db.connection", connection),
        patch("apps.tasks.cron_scheduler.close_old_connections"),
        patch.object(scheduler, "_fail_stuck_tasks") as fail_stuck,
        patch.object(scheduler, "_retry_failed_tasks") as retry_failed,
        patch.object(scheduler, "_check_db_readiness_and_log", return_value=True),
        patch("apps.tasks.models.Task.immediate_tasks", return_value=[]),
        patch("apps.tasks.models.Task.scheduled_tasks", return_value=[]),
        patch("apps.tasks.models.Task.recurring_tasks", return_value=[]),
    ):
        scheduler._periodic_database_sync()
        scheduler._periodic_database_sync()

    connection.cursor.assert_not_called()
    assert fail_stuck.call_count == 2
    assert retry_failed.call_count == 2
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "stale advisory lock" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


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
