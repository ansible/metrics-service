"""Database scheduling and recovery driven by dispatcherd ticks."""

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ansible_base.lib.mssql.vendor import is_mssql
from croniter import croniter
from django.conf import settings as django_settings
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from .dispatcherd_config import SCHEDULER_INTERVAL

if TYPE_CHECKING:
    from .models import Task

logger = logging.getLogger(__name__)

STUCK_TASK_TIMEOUT_SECONDS: int = django_settings.TASK_TIMEOUT

# Functions that pin hour_timestamp to the previous full hour at dispatch time.
_PREVIOUS_HOUR_FUNCTIONS = {"collect_hourly_metrics"}


def _inject_dispatch_timestamps(function_name: str, task_data: dict) -> dict:
    """
    Inject a fixed time-window timestamp into task_data at the moment a recurring
    task is dispatched by the scheduler.

    Time-sensitive collectors compute their target window from timezone.now() when
    no explicit timestamp is present. If the task is retried hours later, "now" has
    shifted and the retry collects the wrong window. By pinning the timestamp here —
    before the task is even submitted — every retry of the same execution copy
    operates on the originally intended window.

    Only sets the key when it is absent, so manually created tasks that already
    carry an explicit timestamp are left untouched.
    """
    task_data = task_data.copy()

    if function_name in _PREVIOUS_HOUR_FUNCTIONS and "hour_timestamp" not in task_data:
        now = timezone.now()
        task_data["hour_timestamp"] = (now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)).isoformat()

    elif function_name == "collect_snapshot_metrics" and "collection_timestamp" not in task_data:
        now = timezone.now()
        task_data["collection_timestamp"] = (
            now.replace(hour=23, minute=0, second=0, microsecond=0) - timedelta(days=1)
        ).isoformat()

    elif function_name == "collect_daily_metrics" and "hour_timestamp" not in task_data:
        now = timezone.now()
        task_data["hour_timestamp"] = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()

    elif function_name == "daily_reconcile_dashboard_data" and "date" not in task_data:
        from apps.dashboard_reports.reconcile import previous_utc_day  # circular import

        task_data["date"] = previous_utc_day(timezone.now()).isoformat()

    return task_data


class UnifiedTaskScheduler:
    """Worker-local caches only; scheduling state is stored in the database."""

    check_interval = SCHEDULER_INTERVAL

    def __init__(self) -> None:
        # DB readiness tracking for error escalation
        self._db_not_ready_since = None  # Timestamp when DB first became unready
        self._db_ready_grace_period = timedelta(minutes=10)  # Grace period before escalating to ERROR

        # Cached advisory lock IDs (hashtext of TASK_LOCKS), resolved lazily once per instance
        self._lock_ids: list[int] | None = None

        # SQL Server: stale-lock cleanup is unsupported; report it once, not every tick
        self._stale_lock_cleanup_warned = False

    def _check_db_readiness_and_log(self) -> bool:
        """
        Check DB readiness and log appropriate messages based on grace period.

        Returns:
            True if DB is ready, False otherwise
        """
        from apps.tasks.utils import awx_db_ready

        if not awx_db_ready():
            # Track when DB first became unready
            if self._db_not_ready_since is None:
                self._db_not_ready_since = timezone.now()

            # Check if we've exceeded the grace period
            elapsed = timezone.now() - self._db_not_ready_since
            if elapsed > self._db_ready_grace_period:
                logger.error(
                    f"AWX database still not ready after {elapsed.total_seconds():.0f}s "
                    f"(grace period: {self._db_ready_grace_period.total_seconds():.0f}s). "
                    "This likely indicates controller migrations failed. "
                    "Skipping task scheduling (will retry on the next tick)"
                )
            else:
                logger.warning(
                    f"AWX database not ready yet ({elapsed.total_seconds():.0f}s elapsed), "
                    f"skipping task scheduling (will retry on the next tick)"
                )
            return False

        # DB is ready - clear the tracking timestamp
        if self._db_not_ready_since is not None:
            elapsed = timezone.now() - self._db_not_ready_since
            logger.info(f"AWX database is now ready (was unready for {elapsed.total_seconds():.0f}s)")
            self._db_not_ready_since = None

        return True

    def _task_feature_flag_enabled(self, task, feature_flags: dict[str, bool] | None = None) -> bool:
        """Return False if the task carries a feature flag that is currently disabled.

        ``feature_flags`` is scoped to one scheduler synchronization pass. It avoids
        resolving the same flag once per task while preserving the uncached default
        behavior for task execution, where flags must be re-read on every fire.
        """
        feature_flag = task.task_data.get("_feature_flag") if task.task_data else None
        if not feature_flag:
            return True

        if feature_flags is not None and feature_flag in feature_flags:
            return feature_flags[feature_flag]

        from .task_groups import get_feature_enabled_from_db

        enabled = get_feature_enabled_from_db(feature_flag)
        if feature_flags is not None:
            feature_flags[feature_flag] = enabled
        return enabled

    @property
    def running(self) -> bool:
        """Report whether any worker has completed a scan recently."""
        from .models import SchedulerHeartbeat

        cutoff = timezone.now() - timedelta(seconds=3 * self.check_interval)
        return SchedulerHeartbeat.objects.filter(pk=1, last_tick__gte=cutoff).exists()

    def tick(self) -> None:
        """Run recovery and scheduling, then record progress for the status API."""
        from .models import SchedulerHeartbeat

        try:
            if self._periodic_database_sync():
                SchedulerHeartbeat.objects.update_or_create(pk=1, defaults={"last_tick": timezone.now()})
        finally:
            close_old_connections()

    def _advance_template(self, template: "Task", now: datetime, flags: dict[str, bool]) -> None:
        """Advance a due template and create its pending child in the same transaction."""
        from .models import Task

        # Bootstrap existing templates on first sight without replaying historical runs.
        # Include the current minute if the template existed before its boundary.
        cron = croniter(template.cron_expression, now, day_or=False)
        following = cron.get_next(datetime)
        due = template.next_run_at is not None
        if not due:
            previous = cron.get_prev(datetime)
            due = previous >= max(template.created, now.replace(second=0, microsecond=0))

        enabled = due and self._task_feature_flag_enabled(template, flags)
        with transaction.atomic():
            won = Task.objects.filter(
                pk=template.pk,
                status="pending",
                cron_expression=template.cron_expression,
                next_run_at=template.next_run_at,
            ).update(next_run_at=following)
            if not won or not enabled:
                return
            Task.objects.create(
                name=f"{template.name} (Execution {now:%Y-%m-%d %H:%M:%S})",
                function_name=template.function_name,
                task_data=_inject_dispatch_timestamps(template.function_name, template.task_data or {}),
                max_attempts=template.max_attempts,
                created_by_id=template.created_by_id,
                is_system_task=template.is_system_task,
            )

    def _dispatch_due_tasks(self) -> None:
        """Materialize cron occurrences, then publish eligible one-shots after commit."""
        from .models import Task
        from .tasks_system import submit_task_to_dispatcher

        now = timezone.now()
        due = Q(next_run_at__isnull=True) | Q(next_run_at__lte=now)
        flags: dict[str, bool] = {}
        for template in Task.recurring_tasks().filter(due):
            try:
                self._advance_template(template, now, flags)
            except Exception:
                logger.exception("Could not schedule recurring task %s", template.pk)

        # A failed notification or a crash after this update must not strand work.
        # Worker execution still requires the atomic pending -> running claim.
        ready = Task.ready_to_run().filter(due)
        retry_at = now + timedelta(seconds=2 * self.check_interval)
        for task in ready.defer("result_data", "error_message", "description"):
            try:
                if not self._task_feature_flag_enabled(task, flags):
                    continue
                if ready.filter(pk=task.pk).update(next_run_at=retry_at):
                    submit_task_to_dispatcher(task)
            except Exception:
                logger.exception("Could not publish pending task %s", task.pk)

    def _periodic_database_sync(self) -> bool:
        """Recover failed work even while the controller database is unavailable."""
        close_old_connections()

        # Always check for stuck tasks, regardless of AWX DB readiness.
        # Stuck task timeout reconciliation should not be paused during controller startup.
        try:
            self._fail_stuck_tasks()
        except Exception as e:
            logger.exception(f"Error failing stuck tasks: {e}")

        try:
            self._retry_failed_tasks()
        except Exception as e:
            logger.exception(f"Error retrying failed tasks: {e}")

        # Early exit if AWX DB is not ready yet (during controller startup).
        # This prevents collector tasks from being scheduled before migrations complete,
        # without blocking API responses or individual tasks.
        if not self._check_db_readiness_and_log():
            return False

        try:
            self._dispatch_due_tasks()

            # Clean up advisory locks held by sessions that outlived their process
            from django.db import connection

            if is_mssql(connection):
                # SQL Server application locks are session-owned and cannot be released
                # by the scheduler, so the PostgreSQL-only cleanup does not apply. Report
                # the limitation once instead of raising into the catch-all below, which
                # logged "Error in periodic database sync" on every tick.
                if not self._stale_lock_cleanup_warned:
                    logger.warning(
                        "SQL Server stale advisory lock cleanup is unsupported and will not run; "
                        "stale locks may block task retries and must be released through the documented DBA procedure"
                    )
                    self._stale_lock_cleanup_warned = True
            else:
                self._cleanup_stale_advisory_locks()
            return True

        except Exception as e:
            logger.exception(f"Error in periodic database sync: {e}")
            return False

    def _fail_stuck_tasks(self):
        """Mark tasks stuck in running status as failed after their timeout."""
        from .models import Task
        from .utils import fail_stuck_tasks

        failed_count = fail_stuck_tasks(Task.objects.all(), timezone.now(), STUCK_TASK_TIMEOUT_SECONDS)
        if failed_count:
            logger.warning(f"Failed {failed_count} stuck task(s)")

    def _retry_failed_tasks(self):
        """Schedule retries for failed tasks that still have attempts remaining."""
        from django.db.models import F

        from .models import Task
        from .tasks_system import _schedule_retry

        # Defer the result payload so failed tasks are not scanned with their large
        # JSONB columns; task_data is kept because _schedule_retry reads retry_delay_seconds.
        retryable = (
            Task.objects.filter(Task.non_recurring_filter(), status="failed")
            .exclude(attempts__gte=F("max_attempts"))
            .defer("result_data", "error_message", "description")
        )

        for task in retryable:
            _schedule_retry(task)

    def _cleanup_stale_advisory_locks(self):
        """Terminate PostgreSQL sessions holding advisory locks that appear stale.

        A session is considered stale when it has been idle longer than the task
        timeout — at that point the corresponding Task has already been marked
        failed by the stuck-task detector above, but a network partition can keep
        the PostgreSQL session (and its lock) alive for hours.

        Only cleans up locks matching TASK_LOCKS function names, not arbitrary
        advisory locks that other applications might hold.

        SQL Server session-owned application locks cannot be released by this
        scheduler connection. Fail visibly rather than terminate other sessions
        or silently leave stale locks blocking task retries.
        """
        from django.db import connection

        if is_mssql(connection):
            raise RuntimeError(
                "SQL Server stale advisory lock recovery is unsupported: session-owned application locks "
                "cannot safely be released by the scheduler; stale locks may block task retries"
            )

        from .tasks import TASK_LOCKS

        try:
            with connection.cursor() as cursor:
                # Compute our lock IDs the same way lock.py does:
                # hashtext(name)::bigint, then Python-style modulo 2**63.
                # The mapping is stable at runtime, so resolve it only once per
                # scheduler instance instead of on every periodic tick.
                if self._lock_ids is None:
                    cursor.execute("SELECT hashtext(name)::bigint FROM unnest(%s::text[]) AS name", [list(TASK_LOCKS)])
                    self._lock_ids = [row[0] % (2**63) for row in cursor.fetchall()]

                cursor.execute(
                    """
                    SELECT l.pid
                    FROM pg_locks l
                    JOIN pg_stat_activity a ON l.pid = a.pid
                    WHERE l.locktype = 'advisory'
                      AND l.granted = true
                      AND a.pid != pg_backend_pid()
                      AND a.state = 'idle'
                      AND a.state_change < NOW() - interval '1 second' * %s
                      AND ((l.classid::bigint << 32) | (l.objid::bigint & x'ffffffff'::bigint)) = ANY(%s)
                    """,
                    [STUCK_TASK_TIMEOUT_SECONDS, self._lock_ids],
                )
                stale_pids = [row[0] for row in cursor.fetchall()]

                for pid in stale_pids:
                    cursor.execute("SELECT pg_terminate_backend(%s)", [pid])
                    logger.warning(f"Terminated stale session {pid} holding an advisory lock")

                if stale_pids:
                    logger.warning(f"Cleaned up {len(stale_pids)} stale advisory lock(s)")
        except Exception as e:
            logger.exception(f"Error cleaning up stale advisory locks: {e}")


# Global scheduler instance
_scheduler_instance: UnifiedTaskScheduler | None = None


def get_scheduler() -> UnifiedTaskScheduler:
    """Get the global scheduler instance."""
    global _scheduler_instance
    if _scheduler_instance is None:
        _scheduler_instance = UnifiedTaskScheduler()
    return _scheduler_instance
