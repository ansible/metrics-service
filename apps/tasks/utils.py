"""
Utility functions for task management and execution.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Exists, F, Q, QuerySet, Value
from django.db.models.functions import Extract
from django.utils import timezone

if TYPE_CHECKING:
    from .models import Task

logger = logging.getLogger(__name__)

STUCK_TASK_ERROR_MESSAGE = "Task timed out — worker died before completion"
LEGACY_PENDING_ERROR_MESSAGE = "Legacy pending execution timed out before a worker claim"


def fail_stuck_tasks(
    task_queryset: QuerySet["Task"],
    now: datetime,
    timeout_seconds: int,
    *,
    include_cancelled: bool = False,
) -> list[int]:
    """Fail overdue work while locking parent Tasks before their executions.

    Return only the IDs of Tasks changed from running to failed. Scheduler recovery
    can also close overdue executions of cancelled Tasks, without changing those
    Tasks or making them retryable. Analytics uses the same locking protocol but
    keeps its caller-driven retry policy.
    """
    from .models import Task, TaskExecution

    cutoff = now - timedelta(seconds=timeout_seconds)
    candidates = Q(status="running", started_at__lt=cutoff)
    if include_cancelled:
        overdue_executions = TaskExecution.objects.filter(status="running", started_at__lt=cutoff)
        candidates |= Q(status="cancelled", pk__in=overdue_executions.values("task_id"))

    with transaction.atomic():
        # Lock in a stable order and never load the potentially large JSONB columns.
        rows = list(task_queryset.filter(candidates).order_by("pk").select_for_update().values_list("pk", "status"))
        if not rows:
            return []
        failed_ids = [pk for pk, status in rows if status == "running"]
        cancelled_ids = [pk for pk, status in rows if status == "cancelled"]

        # Keep the scan cutoff stable, but do not backdate completion across a lock wait.
        completed_at = timezone.now()
        updates = {
            "status": "failed",
            "error_message": STUCK_TASK_ERROR_MESSAGE,
            "completed_at": completed_at,
            "modified": completed_at,
        }
        Task.objects.filter(pk__in=failed_ids, status="running").update(**updates)
        TaskExecution.objects.filter(status="running").filter(
            Q(task_id__in=failed_ids) | Q(task_id__in=cancelled_ids, started_at__lt=cutoff)
        ).update(**updates, execution_time_seconds=Extract(Value(completed_at) - F("started_at"), "epoch"))

    if cancelled_ids:
        logger.warning("Reconciled overdue executions for cancelled tasks: %s", cancelled_ids)
    return failed_ids


def fail_orphaned_executions(task_queryset: QuerySet["Task"], now: datetime, timeout_seconds: int) -> list[int]:
    """Close overdue execution rows blocking Tasks that are still pending.

    Old dispatchers created pending rows before publication; older races could
    also leave a running execution behind after a parent was retried. Under the
    current lifecycle neither row claims a pending Task. Keep the Task pending
    and let the ordinary submission scan rediscover it.
    """
    from .models import TaskExecution

    cutoff = now - timedelta(seconds=timeout_seconds)
    overdue = TaskExecution.objects.filter(status__in=("pending", "running"), started_at__lt=cutoff)

    with transaction.atomic():
        task_ids = list(
            task_queryset.filter(status="pending", pk__in=overdue.values("task_id"))
            .order_by("pk")
            .select_for_update()
            .values_list("pk", flat=True)
        )
        executions = list(
            TaskExecution.objects.filter(task_id__in=task_ids, status__in=("pending", "running"), started_at__lt=cutoff)
            .order_by("task_id", "pk")
            .select_for_update()
            .only("id", "task_id", "status", "started_at")
        )
        completed_at = timezone.now()
        for execution in executions:
            updates = {
                "status": "failed",
                "error_message": LEGACY_PENDING_ERROR_MESSAGE
                if execution.status == "pending"
                else STUCK_TASK_ERROR_MESSAGE,
                "completed_at": completed_at,
                "modified": completed_at,
            }
            if execution.status == "running":
                updates["execution_time_seconds"] = (completed_at - execution.started_at).total_seconds()
            _save_lifecycle_updates(execution, updates)

    return sorted({execution.task_id for execution in executions})


def _refresh_if_present(instance: Any) -> None:
    """Refresh a lifecycle row, tolerating one deleted while the worker was running."""
    if instance is None:
        return
    try:
        instance.refresh_from_db()
    except ObjectDoesNotExist:
        logger.warning(
            "%s %s was deleted while its task was being finalized; in-memory state is stale",
            type(instance).__name__,
            instance.pk,
        )


def _lock_task_row(task_pk: int) -> None:
    """Acquire the lifecycle lock before evaluating claim state on a fresh snapshot."""
    from .models import Task

    Task.objects.select_for_update().only("id").get(pk=task_pk)


def _lock_execution_row(task_pk: int, execution_instance: Any) -> None:
    """Lock a claimed execution after its Task, if the row still exists."""
    from .models import TaskExecution

    if execution_instance is not None:
        TaskExecution.objects.select_for_update().filter(pk=execution_instance.pk, task_id=task_pk).exists()


def _save_lifecycle_updates(instance: Any, updates: dict[str, Any]) -> None:
    """Save guarded lifecycle updates through model signals for activity history."""
    for field, value in updates.items():
        setattr(instance, field, value)
    instance.save(update_fields=list(updates))


@contextmanager
def locked_execution_reference(execution_id: int | str | None) -> Iterator[int | str | None]:
    """Keep an optional execution FK stable while persisting collected data.

    Deletion and lifecycle writers lock the parent Task before its execution.
    If either row is gone, persist the data without the optional history link.
    """
    if execution_id is None:
        yield None
        return

    from .models import Task, TaskExecution

    with transaction.atomic():
        task_id = TaskExecution.objects.filter(pk=execution_id).values_list("task_id", flat=True).first()
        task_exists = task_id is not None and Task.objects.select_for_update().filter(pk=task_id).exists()
        execution_exists = (
            task_exists and TaskExecution.objects.select_for_update().filter(pk=execution_id, task_id=task_id).exists()
        )
        if not execution_exists:
            logger.warning(
                "Task execution %s was deleted before data persistence; saving without its link", execution_id
            )
        yield execution_id if execution_exists else None


def ignore_database_override(task_name: str, kwargs: dict[str, Any]) -> None:
    """Log and ignore obsolete task database-alias overrides.

    Some persisted task definitions still contain the historical ``awx_database``
    or ``database`` arguments. Controller-backed tasks always use the configured
    ``awx`` Django alias, so those arguments must not redirect a task to another
    database.
    """
    ignored = [name for name in ("awx_database", "database") if name in kwargs]
    if ignored:
        logger.warning(
            "%s: ignoring unsupported database override(s) %s; using the configured 'awx' alias",
            task_name,
            ", ".join(ignored),
        )


def _live_claim(task_pk: int, execution_instance: Any) -> Exists:
    """
    Return a filter matching only while execution_instance is still the task's live claim.

    The TaskExecution row *is* the claim identity. Callers hold the Task and
    execution locks before evaluating this predicate and saving either row;
    nothing has to be mirrored between the models for the guard to stay correct.
    """
    from .models import TaskExecution

    return Exists(TaskExecution.objects.filter(pk=execution_instance.pk, task_id=task_pk, status="running"))


def _fail_task_row(task_instance: Any, execution_instance: Any, error_message: str, now: Any) -> int:
    """
    Mark the task failed, but only for the claim this error came from.

    A timed-out worker must not overwrite a retry that has already been claimed.
    Returns the number of rows updated, which is 0 when the write was rejected.
    """
    from .models import Task

    task_updates = {"status": "failed", "error_message": error_message, "completed_at": now, "modified": now}
    task_queryset = Task.objects.filter(pk=task_instance.pk)

    if execution_instance:
        task_queryset = task_queryset.filter(_live_claim(task_instance.pk, execution_instance), status="running")
    elif task_instance.status == "pending":
        task_queryset = task_queryset.filter(status="pending")
    else:
        # A dispatch whose claim rolled back does not own another dispatch's running Task.
        return 0

    task = task_queryset.first()
    if task is None:
        return 0
    if execution_instance is None:
        # Failed before reaching "running", so no claim incremented attempts.
        task_updates["attempts"] = task.attempts + 1
    _save_lifecycle_updates(task, task_updates)
    return 1


def _fail_execution_row(task_instance: Any, execution_instance: Any, error_message: str, now: Any) -> int:
    """
    Record the failure on the attempt, unless something already finalized it.

    Returns the number of rows updated, which is 0 when the write was rejected
    (for example by stuck-task recovery having already failed this attempt).
    """
    from .models import TaskExecution

    execution = TaskExecution.objects.filter(
        pk=execution_instance.pk,
        task_id=task_instance.pk if task_instance else execution_instance.task_id,
        status="running",
    ).first()
    if execution is None:
        return 0
    execution_updates = {
        "status": "failed",
        "error_message": error_message,
        "completed_at": now,
        "modified": now,
        "execution_time_seconds": (now - execution.started_at).total_seconds(),
    }
    _save_lifecycle_updates(execution, execution_updates)
    return 1


def _log_dropped_writes(
    status: str,
    task_instance: Any,
    task_updated: int,
    execution_instance: Any,
    execution_updated: int,
    *,
    result_provided: bool = False,
) -> None:
    """Record rejected writes, warning only when a supplied result was not stored."""
    if task_instance is not None and not task_updated:
        logger.info(
            f"Dropped stale '{status}' result for task {task_instance.pk}: "
            f"task is '{task_instance.status}' and is no longer running this attempt"
        )
    if execution_instance is not None and not execution_updated:
        logger.info(
            f"Dropped stale '{status}' result for execution {execution_instance.pk}: "
            f"execution is '{execution_instance.status}', not running"
        )
    if result_provided and not task_updated and not execution_updated:
        logger.warning(
            "Discarded stale '%s' result for task %s, execution %s: neither lifecycle write was accepted",
            status,
            task_instance.pk if task_instance is not None else None,
            execution_instance.pk if execution_instance is not None else None,
        )


def ensure_django_setup():
    """
    Ensure Django is properly configured for dispatcherd workers.

    This function must be called at the beginning of any task function
    that needs to access Django models or ORM functionality, since
    dispatcherd workers run in separate processes without Django initialized.
    """
    import django
    from django.conf import settings

    if not settings.configured:
        import os

        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "metrics_service.settings")
        django.setup()


def _fetch_task_by_id(task_id: int) -> Any:
    """Fetch a Task instance by ID, returning None and logging on failure."""
    try:
        from .models import Task

        return Task.objects.get(id=task_id)
    except Task.DoesNotExist:
        logger.error(f"Task instance not found for task_id: {task_id}")
        return None
    except Exception:
        logger.exception(f"Failed to get task instance for task_id: {task_id}")
        return None


def _fetch_execution_by_id(execution_id: int) -> Any:
    """Fetch a TaskExecution instance by ID, returning None and logging on failure."""
    try:
        from .models import TaskExecution

        return TaskExecution.objects.get(id=execution_id)
    except TaskExecution.DoesNotExist:
        logger.error(f"Execution instance not found for execution_id: {execution_id}")
        return None
    except Exception:
        logger.exception(f"Failed to get execution instance for execution_id: {execution_id}")
        return None


def handle_task_error(
    task_instance: Any = None,
    execution_instance: Any = None,
    error_message: str = "",
    exception: Exception | None = None,
    task_id: int | None = None,
    execution_id: int | None = None,
) -> dict[str, Any]:
    """
    Standardized error handling for task execution.

    This function provides a common way to handle task execution errors,
    reducing duplication across task execution functions.

    Args:
        task_instance: The task model instance (can be None if task_id provided)
        execution_instance: Optional task execution instance
        error_message (str): Custom error message
        exception (Exception): Optional exception that caused the error
        task_id (int): Optional task ID if task_instance is None
        execution_id (int): Optional execution ID if execution_instance is None

    Returns:
        dict: Error result dictionary
    """
    if exception:
        error_message = error_message or f"Task execution failed: {str(exception)}"

    if not task_instance and task_id:
        task_instance = _fetch_task_by_id(task_id)

    if not execution_instance and execution_id:
        execution_instance = _fetch_execution_by_id(execution_id)

    task_updated = 0
    execution_updated = 0

    try:
        with transaction.atomic():
            # Lock even a terminal parent before touching its still-running attempt.
            # Read status/claim state only after any lock wait has finished.
            if task_instance or execution_instance:
                task_pk = task_instance.pk if task_instance else execution_instance.task_id
                _lock_task_row(task_pk)
                _lock_execution_row(task_pk, execution_instance)
            if task_instance:
                task_instance.refresh_from_db(fields=["status"])
            now = timezone.now()

            # Task before TaskExecution, matching _claim_task and
            # _fail_stuck_tasks, so concurrent finalizers serialize on the task
            # row rather than deadlocking against each other.
            if task_instance:
                task_updated = _fail_task_row(task_instance, execution_instance, error_message, now)
            if execution_instance:
                execution_updated = _fail_execution_row(task_instance, execution_instance, error_message, now)

        if task_instance:
            task_instance.refresh_from_db()
        if execution_instance:
            execution_instance.refresh_from_db()

    except Exception as save_error:
        logger.exception(f"Failed to update task status after error: {save_error}")
    else:
        _log_dropped_writes("failed", task_instance, task_updated, execution_instance, execution_updated)

    # Deferred past the transaction so status=="failed" and attempts are incremented before can_retry() is called.
    # Defaults to ERROR when no task context is available.
    if task_instance and task_instance.can_retry():
        logger.warning(error_message)
    else:
        logger.error(error_message)

    return create_task_result("error", error=error_message)


def update_task_status(
    task_instance: Any,
    execution_instance: Any,
    status: str = "",
    result_data: dict[str, Any] | None = None,
    error_message: str = "",
) -> None:
    """
    Standardized task status updating.

    This function provides a common way to update task and execution status,
    reducing duplication across task execution functions.

    Args:
        task_instance: The task model instance
        execution_instance: The claimed task execution instance
        status (str): New status for the task
        result_data (dict): Optional result data
        error_message (str): Optional error message

    Returns:
        None

    Note:
        This does not handle the transition to "running". Claiming a task
        (setting started_at and incrementing attempts) is owned exclusively by
        _claim_task, which does it atomically. Completion and failure updates
        require execution_instance and only apply while it is still the task's
        live claim, so cancellation and later retries cannot be overwritten by
        stale worker results. A rejected stale write is logged, not raised;
        omitting the claim is an invalid caller error.
    """
    if status == "running":
        raise ValueError("update_task_status cannot set status='running'; use _claim_task to claim a task")
    if status not in {"completed", "failed"}:
        raise ValueError("update_task_status only accepts status='completed' or status='failed'")
    if execution_instance is None:
        raise ValueError("update_task_status requires the claimed execution instance")

    with transaction.atomic():
        from .models import Task, TaskExecution

        # A predicate in a blocked UPDATE can retain a pre-wait execution snapshot.
        # Acquire Task first, then evaluate the live-claim guard in a new statement.
        try:
            _lock_task_row(task_instance.pk)
        except Task.DoesNotExist:
            # Deleting the Task cascades its execution, so neither can store the
            # outcome. Do not report completed work as a worker exception.
            logger.warning(
                "Task %s was deleted while execution %s was being finalized; outcome discarded",
                task_instance.pk,
                execution_instance.pk,
            )
            return
        _lock_execution_row(task_instance.pk, execution_instance)
        now = timezone.now()
        task_updates = {"status": status, "completed_at": now, "modified": now}
        if result_data is not None:
            task_updates["result_data"] = result_data
        if error_message or status == "completed":
            task_updates["error_message"] = error_message

        # Task before TaskExecution, matching _claim_task and _fail_stuck_tasks,
        # so concurrent finalizers serialize on the task row rather than
        # deadlocking against each other.
        task_filter = Task.objects.filter(pk=task_instance.pk, status="running")
        if execution_instance:
            task_filter = task_filter.filter(_live_claim(task_instance.pk, execution_instance))
        task = task_filter.first()
        task_updated = int(task is not None)
        if task is not None:
            _save_lifecycle_updates(task, task_updates)

        # A cancelled task remains cancelled, while its still-running execution
        # can record the result the worker actually produced. A timed-out or
        # superseded execution is left untouched.
        execution_updated = 0
        if execution_instance:
            execution_updates = {"status": status, "completed_at": now, "modified": now}
            if result_data is not None:
                execution_updates["result_data"] = result_data
            if error_message or status == "completed":
                execution_updates["error_message"] = error_message
            execution = TaskExecution.objects.filter(
                pk=execution_instance.pk,
                task_id=task_instance.pk,
                status="running",
            ).first()
            if execution is not None:
                execution_updates["execution_time_seconds"] = (now - execution.started_at).total_seconds()
                _save_lifecycle_updates(execution, execution_updates)
                execution_updated = 1

    # A lifecycle row can be deleted underneath a live worker (task deletion or history
    # cleanup). Losing the claim is already logged
    # as a dropped write; it must not turn a finished task into an unhandled exception.
    _refresh_if_present(task_instance)
    _refresh_if_present(execution_instance)

    _log_dropped_writes(
        status,
        task_instance,
        task_updated,
        execution_instance,
        execution_updated,
        result_provided=result_data is not None,
    )


def create_task_result(status: str, data: dict[str, Any] | None = None, error: str = "") -> dict[str, Any]:
    """
    Create a standardized task result dictionary.

    This function provides a consistent format for task results,
    reducing duplication across task functions.

    Args:
        status (str): Task status (success, error, etc.)
        data (dict): Optional result data
        error (str): Optional error message

    Returns:
        dict: Standardized result dictionary
    """
    result = {
        "status": status,
        "timestamp": timezone.now().isoformat(),
    }

    if data:
        result.update(data)

    if error:
        result["error"] = error

    return result


def log_task_execution(task_name: str, operation: str, details: str = "", level: str = "info"):
    """
    Standardized logging for task execution.

    This function provides consistent logging format across all task operations,
    reducing duplication in logging statements.

    Args:
        task_name (str): Name of the task
        operation (str): Operation being performed (start, complete, error, etc.)
        details (str): Additional details to log
        level (str): Log level (info, warning, error, debug)

    Returns:
        None
    """
    message = f"Task '{task_name}' {operation}"
    if details:
        message += f": {details}"

    log_func = getattr(logger, level.lower(), logger.info)
    log_func(message)


def parse_datetime_string(date_str: str | None) -> Any:
    """
    Parse an ISO datetime string, return None if invalid.

    Naive datetimes (without timezone info) are assumed to be UTC.

    Args:
        date_str: ISO format datetime string (supports 'Z' suffix)

    Returns:
        timezone-aware datetime object or None if invalid/empty
    """
    from datetime import datetime

    if not date_str:
        return None
    try:
        # Replace 'Z' with '+00:00' for ISO parsing
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))

        # If naive datetime, make it timezone-aware (assume UTC)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)

        return dt
    except (ValueError, AttributeError):
        return None


_AWX_PROBE_TABLES = ("main_unifiedjob",)


def _check_db_ready(connection, probe_tables):
    """Return True if at least one probe table exists in the database."""
    with connection.cursor() as cursor:
        for table in probe_tables:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = %s)",
                [table],
            )
            if cursor.fetchone()[0]:
                return True
    return False


def get_db_connection(db_name: str = "awx"):
    """
    Get a raw database connection that supports PostgreSQL COPY commands.

    Django's CursorDebugWrapper doesn't support the COPY command, so we need
    to use the raw connection for metrics-utility collectors that use COPY
    for efficient data extraction.

    Args:
        db_name: Database name from Django settings (default: 'awx')

    Returns:
        Raw database connection object (psycopg3 connection)

    Note:
        DO NOT CLOSE the returned connection. It is a Django-managed singleton
        shared across multiple tasks. Django handles connection lifecycle.
    """
    from django.db import connections

    # Get the raw connection to bypass Django's cursor wrapper
    # This is necessary for PostgreSQL COPY commands used by metrics-utility
    # NOTE: Do not call close_old_connections() here as it closes ALL connections
    # including the default connection that may be holding advisory locks in run_with_lock()
    django_connection = connections[db_name]

    # Django's ensure_connection() only reconnects when self.connection is None.
    # A connection dropped by the server is not None — it is a stale psycopg3
    # object. Probe it with SELECT 1 before handing it to the collector:
    #   - catches connections already marked closed (.closed == True)
    #   - catches silent network drops where .closed is still False
    # Five collectors run per hour so the round-trip overhead is negligible.
    if django_connection.connection is not None:
        try:
            django_connection.connection.execute("SELECT 1")
        except Exception:
            logger.warning(f"Database connection '{db_name}' is stale, reconnecting")
            django_connection.close()

    django_connection.ensure_connection()

    return django_connection.connection


def awx_db_ready() -> bool:
    """
    Check if AWX controller database tables are available.

    This prevents scheduling collector tasks before controller migrations complete,
    avoiding startup race conditions. Useful for any component that needs to wait
    for controller DB initialization.

    Returns:
        True if at least one AWX probe table exists, False otherwise
    """
    try:
        # Use get_db_connection() to inherit stale-connection recovery logic
        # (SELECT 1 probe + reconnect), preventing false negatives on transient stale connections
        raw_conn = get_db_connection("awx")
        return _check_db_ready(raw_conn, _AWX_PROBE_TABLES)
    except Exception as e:
        logger.debug(f"AWX DB readiness check failed: {e}")
        return False


def run_with_lock(lock_key: str, task_name: str, fn, **kwargs):
    """
    Execute a task function under a PostgreSQL advisory lock.

    If the lock cannot be acquired (another instance of the same task is running),
    returns an error result which triggers auto-retry.

    Args:
        lock_key: Unique key for the advisory lock
        task_name: Task name for logging
        fn: Task function to execute
        **kwargs: Arguments to pass to fn
    """
    from django.db import close_old_connections, connection
    from metrics_utility.library.lock import lock

    # Close any stale/unusable connections before acquiring lock
    close_old_connections()

    with lock(lock_key, wait=False, db=connection) as acquired:
        if not acquired:
            msg = f"Could not acquire lock '{lock_key}' — another {task_name} instance is running"
            logger.warning(msg)
            log_task_execution(task_name, "skipped", msg)
            return create_task_result("error", error=msg)
        return fn(**kwargs)


def generate_salt() -> str:
    """
    Generate a unique UUID4 salt for anonymization.

    Returns:
        str: UUID4 string
    """
    import uuid

    return str(uuid.uuid4())


def _serialize_args(kwargs):
    """Convert task kwargs to a JSON-serializable dict, turning datetime values into ISO strings."""
    if not kwargs:
        return {}

    params = {}

    for key, value in kwargs.items():
        # Convert datetime objects to ISO strings for database storage
        if hasattr(value, "isoformat"):
            params[key] = value.isoformat()
        else:
            params[key] = value

    return params


def _run_post_collect_hook(hook, raw_data: Any, collector_type: str) -> None:
    """Call hook(raw_data), logging failures without aborting the rollup pipeline."""
    try:
        hook(raw_data)
    except Exception as hook_exc:
        error_msg = f"post_collect_hook failed for {collector_type}: {hook_exc}"
        logger.warning(error_msg)


def _persist_collection(
    collection_model: Any,
    collector_type: str,
    collection_mode: str,
    timestamp: Any,
    rollup_data: Any,
    collection_params: dict,
    task_execution_id: int | None,
) -> dict[str, Any]:
    """Upsert an HourlyMetricsCollection record and return a task result dict.

    Treats a concurrent-write IntegrityError as success — the other execution
    already persisted the data, so there is nothing left to do.
    """
    from django.db import IntegrityError

    from .models import TaskExecution

    try:
        with locked_execution_reference(task_execution_id) as execution_id:
            execution = TaskExecution.objects.get(pk=execution_id) if execution_id is not None else None
            collection, created = collection_model.objects.update_or_create(
                collector_type=collector_type,
                collection_timestamp=timestamp,
                defaults={
                    "raw_data": rollup_data,
                    "status": "collected",
                    "error_message": "",
                    "collection_parameters": collection_params,
                    "task_execution": execution,
                },
            )
    except IntegrityError:
        logger.warning(
            f"Duplicate collection skipped for {collector_type} at {timestamp.isoformat()} "
            f"(unique constraint violation - record already written by concurrent execution)"
        )
        return create_task_result(
            "success",
            {
                "message": f"Skipped duplicate {collection_mode} collection for {collector_type}",
                "task_type": f"collect_{collector_type}",
                "collector_type": collector_type,
                "timestamp": timestamp.isoformat(),
            },
        )

    action = "Created" if created else "Updated"
    log_task_execution(f"collect_{collector_type}", "completed", f"{action} {collection_mode} ID: {collection.id}")
    return create_task_result(
        "success",
        {
            "message": f"{action} {collection_mode} collection for {collector_type}",
            "task_type": f"collect_{collector_type}",
            "collection_id": collection.id,
            "collector_type": collector_type,
            "timestamp": timestamp.isoformat(),
        },
    )


def generic_collect_metrics(
    collector_type: str,
    collector_registry: dict[str, dict[str, Any]],
    collection_mode: str,
    timestamp: Any,
    db_connection: Any,
    collector_kwargs: dict[str, Any] | None = None,
    task_execution_id: int | None = None,
    post_collect_hook=None,
) -> dict[str, Any]:
    """Generic metrics collection for hourly/snapshot collectors with optional rollup processing."""
    import contextlib

    from apps.tasks.models import HourlyMetricsCollection, TaskExecution

    if collector_type not in collector_registry:
        valid = ", ".join(sorted(collector_registry.keys()))
        return create_task_result("error", error=f"Unknown collector_type: {collector_type}. Valid types: {valid}")

    config = collector_registry[collector_type]
    log_task_execution(f"collect_{collector_type}", "processing", f"Collecting {collector_type} ({collection_mode})")

    collection_params = _serialize_args(collector_kwargs)

    try:
        # For snapshot collectors, filter out collection_time (audit-only param, not used by collector)
        actual_collector_kwargs = collector_kwargs.copy() if collector_kwargs else {}
        if collection_mode == "snapshot" and "collection_time" in actual_collector_kwargs:
            actual_collector_kwargs.pop("collection_time")

        collector = config["collector_func"](db=db_connection, **actual_collector_kwargs)
        gather_started = timezone.now()
        raw_data = collector.gather()
        gather_finished = timezone.now()

        # Persist the raw pre-prepare() output for the analytics API (enabled collectors only).
        # Best-effort and non-invasive: failures are swallowed inside the helper so the existing
        # rollup path below is never affected. Lazy import avoids a tasks<->analytics import cycle.
        from apps.analytics.exclusions import apply_exclusions
        from apps.analytics.persist import persist_analytics_payload
        from apps.analytics.registry import get_entry_by_type

        persist_analytics_payload(
            collector_type,
            raw_data,
            since=actual_collector_kwargs.get("since"),
            until=actual_collector_kwargs.get("until"),
            started_at=gather_started,
            finished_at=gather_finished,
            raise_on_error=not config.get("persist_to_hourly", True),
            db_connection=db_connection,
        )

        if post_collect_hook is not None:
            # Hooks get the unfiltered output on purpose: exclude_columns guards data leaving the
            # service, and the dashboard JobData sync is an in-service consumer that needs the
            # excluded columns (see apps.analytics.exclusions).
            _run_post_collect_hook(post_collect_hook, raw_data, collector_type)

        if not config.get("persist_to_hourly", True):
            return create_task_result(
                "success",
                {
                    "message": f"Persisted analytics-only collection for {collector_type}",
                    "task_type": f"collect_{collector_type}",
                    "collector_type": collector_type,
                },
            )

        entry = get_entry_by_type(collector_type)
        collected = apply_exclusions(raw_data, entry.exclude_columns, entry.key_field) if entry else raw_data

        rollup_data = config["rollup_processor"]().prepare(collected) if config["rollup_processor"] else collected

        return _persist_collection(
            HourlyMetricsCollection,
            collector_type,
            collection_mode,
            timestamp,
            rollup_data,
            collection_params,
            task_execution_id,
        )

    except Exception as e:
        logger.exception(f"Failed to collect {collector_type} {collection_mode} metrics: {str(e)}")

        # Store failed collection for audit trail (critical for diagnosing missing rollup data).
        # Analytics-only collectors deliberately do not use the hourly collection table.
        if config.get("persist_to_hourly", True):
            with contextlib.suppress(Exception), locked_execution_reference(task_execution_id) as execution_id:
                execution = TaskExecution.objects.get(pk=execution_id) if execution_id is not None else None
                HourlyMetricsCollection.objects.update_or_create(
                    collector_type=collector_type,
                    collection_timestamp=timestamp,
                    defaults={
                        "raw_data": {},
                        "status": "failed",
                        "error_message": str(e),
                        "collection_parameters": collection_params,
                        "task_execution": execution,
                    },
                )

        return create_task_result(
            "error",
            {"task_type": f"collect_{collector_type}", "collector_type": collector_type},
            error=f"Collection failed: {str(e)}",
        )
