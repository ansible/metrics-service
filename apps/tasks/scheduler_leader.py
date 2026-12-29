"""Scheduler session lock, independent of Django worker connections."""

import logging
from contextlib import closing
from threading import Lock
from time import sleep

from ansible_base.lib.mssql.vendor import is_mssql
from django.db import Error, OperationalError, connection
from django.db.backends.utils import CursorWrapper

logger = logging.getLogger(__name__)

# Two-int keys occupy a separate namespace from the bigint collector locks.
_LOCK = (0x4D455452, 1)  # METR, scheduler
_RESOURCE = "metrics-service:scheduler"
RETRY_SECONDS = 5


def _try_lock(cursor: CursorWrapper) -> bool:
    if is_mssql(cursor.db):
        cursor.execute(
            "DECLARE @result int; "
            "EXEC @result = sys.sp_getapplock @Resource=%s, @LockMode='Exclusive', "
            "@LockOwner='Session', @LockTimeout=0; SELECT @result",
            [_RESOURCE],
        )
        row = cursor.fetchone()
        if not row or row[0] not in (-1, 0, 1):
            raise OperationalError(f"SQL Server scheduler lock failed: {row}")
        return row[0] != -1  # timeout: another scheduler owns the lock
    cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", _LOCK)
    return cursor.fetchone()[0]


def _holds_lock(cursor: CursorWrapper) -> bool:
    if is_mssql(cursor.db):
        cursor.execute("SELECT APPLOCK_MODE('public', %s, 'Session')", [_RESOURCE])
        return cursor.fetchone()[0] == "Exclusive"
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT FROM pg_locks WHERE locktype = 'advisory' AND granted
            AND pid = pg_backend_pid() AND classid = %s AND objid = %s AND objsubid = 2
        )
        """,
        _LOCK,
    )
    return cursor.fetchone()[0]


def _run_as_leader(cursor: CursorWrapper) -> None:
    from .cron_scheduler import get_scheduler, start_scheduler, stop_scheduler

    # Serialize heartbeat and callback checks on the original cursor. Opening
    # another cursor after a disconnect could silently reconnect without the lock.
    mutex = Lock()

    def is_leader() -> bool:
        with mutex:
            try:
                return _holds_lock(cursor)
            except Error:
                logger.exception("Cannot verify scheduler leadership")
                return False

    logger.info("Acquired scheduler leadership")
    scheduler = get_scheduler()
    scheduler.is_leader = is_leader
    try:
        start_scheduler()
        while scheduler.running and scheduler.is_leader():
            sleep(RETRY_SECONDS)
        logger.warning("Scheduler stopped or lost leadership; rejoining election")
    finally:
        # Drain callbacks before releasing the session on clean shutdown.
        stop_scheduler()


def _release_lock(cursor: CursorWrapper) -> None:
    # A dead session must not replace a pending KeyboardInterrupt with a retry.
    try:
        if is_mssql(cursor.db):
            cursor.execute("EXEC sys.sp_releaseapplock @Resource=%s, @LockOwner='Session'", [_RESOURCE])
        else:
            cursor.execute("SELECT pg_advisory_unlock(%s, %s)", _LOCK)
    except Error:
        logger.warning("Could not release scheduler lock; closing session", exc_info=True)


def run_election() -> None:
    """Wait for leadership, run APScheduler until ownership is lost, then rejoin."""
    while True:
        try:
            with closing(connection.copy()) as session:
                session.inc_thread_sharing()
                with session.cursor() as cursor:
                    logger.info("Waiting for scheduler leadership")
                    while not _try_lock(cursor):
                        sleep(RETRY_SECONDS)
                    try:
                        _run_as_leader(cursor)
                    finally:
                        # Explicit release before returning a session to a pool.
                        _release_lock(cursor)
        except Error:
            logger.exception("Scheduler election connection failed; retrying")
        sleep(RETRY_SECONDS)
