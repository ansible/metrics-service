"""Scheduler election and callback ownership checks."""

from unittest.mock import MagicMock, Mock, patch

import psycopg
import pytest
from django.core.management import call_command
from django.db import OperationalError, connection

from apps.tasks import cron_scheduler, scheduler_leader


@pytest.mark.unit
def test_no_dispatch_or_reconciliation_after_lock_loss():
    scheduler = cron_scheduler.UnifiedTaskScheduler()
    scheduler.is_leader = Mock(return_value=False)
    with (
        patch.object(scheduler, "_fail_stuck_tasks") as reconcile,
        patch.object(scheduler, "_retry_failed_tasks") as retry,
        patch.object(scheduler, "_check_db_readiness_and_log", return_value=False),
        patch("apps.tasks.models.Task.objects") as tasks,
        patch("apps.tasks.tasks_system.submit_task_to_dispatcher") as submit,
    ):
        tasks.get.return_value.cron_expression = "* * * * *"
        tasks.get.return_value.task_data = {}
        scheduler._periodic_database_sync()
        scheduler._execute_database_task(1)
    reconcile.assert_not_called()
    retry.assert_not_called()
    tasks.create.assert_not_called()
    submit.assert_not_called()


@pytest.mark.unit
def test_connection_failure_retries_without_starting():
    with (
        patch.object(connection, "copy", side_effect=OperationalError),
        patch.object(scheduler_leader, "sleep", side_effect=KeyboardInterrupt) as delay,
        patch.object(cron_scheduler, "start_scheduler") as start,
        pytest.raises(KeyboardInterrupt),
    ):
        scheduler_leader.run_election()
    start.assert_not_called()
    delay.assert_called_once_with(scheduler_leader.RETRY_SECONDS)


@pytest.mark.unit
def test_sql_server_waits_for_exclusive_session_lock_and_steps_down():
    session = MagicMock(vendor="microsoft")
    cursor = session.cursor.return_value.__enter__.return_value
    cursor.db = session
    cursor.fetchone.side_effect = [(-1,), (0,), ("Exclusive",), ("NoLock",)]
    scheduler = Mock(running=True)

    def steps():
        start.assert_not_called()
        yield
        start.assert_called_once()
        yield
        stop.assert_called_once()
        session.close.assert_called_once()
        raise KeyboardInterrupt

    with (
        patch("apps.tasks.management.commands.run_task_scheduler.connection", vendor="microsoft"),
        patch.object(connection, "copy", return_value=session),
        patch.object(cron_scheduler, "get_scheduler", return_value=scheduler),
        patch.object(cron_scheduler, "start_scheduler") as start,
        patch.object(cron_scheduler, "stop_scheduler") as stop,
        patch.object(scheduler_leader, "sleep", side_effect=steps()),
    ):
        call_command("run_task_scheduler")

    acquire, retry, check, lost, release = cursor.execute.call_args_list
    assert acquire == retry
    assert "sp_getapplock" in acquire.args[0]
    assert "@LockOwner='Session'" in acquire.args[0]
    assert "@LockMode='Exclusive'" in acquire.args[0]
    assert "@LockTimeout=0" in acquire.args[0]
    assert check == lost
    assert "APPLOCK_MODE" in check.args[0]
    assert "sp_releaseapplock" in release.args[0]
    assert acquire.args[1] == check.args[1] == release.args[1] == ["metrics-service:scheduler"]


@pytest.mark.unit
@pytest.mark.parametrize("row", [None, (None,), (-2,), (-3,), (-999,)])
def test_sql_server_lock_errors_are_not_leadership(row):
    cursor = Mock()
    cursor.db.vendor = "microsoft"
    cursor.fetchone.return_value = row
    with pytest.raises(OperationalError):
        scheduler_leader._try_lock(cursor)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_postgres_standby_takes_over_and_rejoins_after_disconnect():
    """Drive two real lock sessions through takeover without wall-clock sleeps."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL session locks required")

    params = connection.get_connection_params()
    copy = connection.copy
    sessions = []
    scheduler = Mock(running=True)

    def candidate():
        session = copy()
        sessions.append(session)
        return session

    with (
        psycopg.connect(**params, autocommit=True) as incumbent,
        patch.object(connection, "copy", side_effect=candidate),
        patch.object(cron_scheduler, "get_scheduler", return_value=scheduler),
        patch.object(cron_scheduler, "start_scheduler") as start,
        patch.object(cron_scheduler, "stop_scheduler") as stop,
    ):
        assert incumbent.execute("SELECT pg_try_advisory_lock(%s, %s)", scheduler_leader._LOCK).fetchone()[0]

        def steps():
            start.assert_not_called()
            with sessions[0].cursor() as cursor:
                assert not scheduler_leader._holds_lock(cursor)
            incumbent.close()
            yield
            start.assert_called_once()
            assert scheduler.is_leader()
            sessions[0].close()
            assert not scheduler.is_leader()
            yield
            stop.assert_called_once()
            yield
            assert start.call_count == 2
            assert scheduler.is_leader()
            raise KeyboardInterrupt

        with patch.object(scheduler_leader, "sleep", side_effect=steps()):
            call_command("run_task_scheduler")

        assert stop.call_count == 2
        assert all(session.connection is None for session in sessions)
