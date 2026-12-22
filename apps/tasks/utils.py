"""
Utility functions for task management and execution.
"""

import contextlib
import logging
from datetime import UTC, timedelta
from typing import Any

from ansible_base.lib.mssql.vendor import is_mssql
from django.conf import settings
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

STUCK_TASK_ERROR_MESSAGE = "Task timed out — worker died before completion"


def fail_stuck_tasks(task_queryset: Any, now: Any, timeout_seconds: int | None = None) -> int:
    """Fail running tasks older than the timeout and return the number of Task rows updated.

    ``task_queryset`` narrows the candidate set (all tasks for the scheduler, a single
    task for API recovery). Only IDs are selected so large ``task_data``/``result_data``
    JSONB columns are never fetched just to reconcile stuck tasks. Task executions are
    updated before tasks to match the scheduler recovery lock order, avoiding deadlocks
    when both paths recover the same overdue task concurrently. Returns the actual Task
    UPDATE row count (0 when there are no candidates or the update loses a race).
    """
    from .models import Task, TaskExecution

    if timeout_seconds is None:
        timeout_seconds = settings.TASK_TIMEOUT
    cutoff = now - timedelta(seconds=timeout_seconds)

    with transaction.atomic():
        ids = list(task_queryset.filter(status="running", started_at__lt=cutoff).values_list("id", flat=True))
        if not ids:
            return 0
        TaskExecution.objects.filter(
            task__id__in=ids,
            status="running",
            task__status="running",
            task__started_at__lt=cutoff,
        ).update(status="failed", error_message=STUCK_TASK_ERROR_MESSAGE, completed_at=now)
        return Task.objects.filter(id__in=ids, status="running", started_at__lt=cutoff).update(
            status="failed", error_message=STUCK_TASK_ERROR_MESSAGE, completed_at=now
        )


# Engine string of DAB's transparent Microsoft SQL Server backend, as configured through
# METRICS_SERVICE_DATABASES__default__ENGINE. Checked without opening a connection.
MSSQL_ENGINE = "ansible_base.backends.mssql"


def default_database_is_sql_server() -> bool:
    """
    Return True when the service's own database is configured for Microsoft SQL Server.

    Reads the configured engine only, so no database connection or round-trip is needed;
    safe to call during task registration and in task entry points before any SQL.
    """
    return getattr(settings, "DATABASES", {}).get("default", {}).get("ENGINE") == MSSQL_ENGINE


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


def _lock_one(queryset: Any) -> Any:
    """Lock and return the row matching queryset, or None.

    Unsliced, unlike .first(): LIMIT together with FOR UPDATE is backend-dependent (SQL Server).
    """
    return next(iter(queryset.select_for_update()), None)


def _finalize_claim(
    task_instance: Any,
    execution_instance: Any,
    status: str,
    error_message: str = "",
    result_data: dict[str, Any] | None = None,
) -> None:
    """
    Record the outcome of a claimed attempt on its Task and TaskExecution.

    Each row is written only if it still belongs to this attempt:

    - the Task only while it carries the ``attempts`` value this claim set. Every claim increments
      ``attempts`` and nothing resets it, so a mismatch means the Task was retried and claimed again.
      With a matching claim, a result applies to a ``running`` Task, and a success also to a
      ``cancelled`` one: cancelling never stops the worker, so work that did complete is recorded,
      while a failure leaves the Task cancelled and therefore not retried. A Task timed out to
      ``failed`` is left alone.
    - the TaskExecution only while it is ``running``, so the attempt keeps the first recorded outcome,
      either the worker's own or timeout recovery's.

    Both conditions are on the locked row's own columns, so they still hold after waiting for a
    concurrent writer's lock.
    """
    from .models import Task, TaskExecution

    now = timezone.now()
    with transaction.atomic():
        replaceable = ("running", "cancelled") if status == "completed" else ("running",)
        task = _lock_one(
            Task.objects.filter(pk=task_instance.pk, attempts=task_instance.attempts, status__in=replaceable)
        )
        if task is None:
            logger.info(f"Task {task_instance.pk} no longer accepts this attempt's '{status}' result, dropping it")
        else:
            task.status = status
            task.completed_at = now
            if result_data is not None:
                task.result_data = result_data
            if error_message or status == "completed":
                task.error_message = error_message
            task.save(update_fields=["status", "result_data", "error_message", "completed_at", "modified"])
            task_instance.status, task_instance.completed_at = task.status, task.completed_at
            task_instance.result_data, task_instance.error_message = task.result_data, task.error_message

        execution = _lock_one(TaskExecution.objects.filter(pk=execution_instance.pk, status="running"))
        if execution is not None:
            execution.status = status
            execution.completed_at = now
            if result_data is not None:
                execution.result_data = result_data
            if error_message:
                execution.error_message = error_message
            execution.save(
                update_fields=[
                    "status",
                    "result_data",
                    "error_message",
                    "completed_at",
                    "execution_time_seconds",
                    "modified",
                ]
            )
            execution_instance.status, execution_instance.completed_at = execution.status, execution.completed_at


def handle_task_error(
    task_instance: Any = None,
    execution_instance: Any = None,
    error_message: str = "",
    exception: Exception | None = None,
    task_id: int | None = None,
) -> dict[str, Any]:
    """
    Record a task error and return an error result.

    With a claimed attempt (``task_instance`` and ``execution_instance``) the attempt is failed via
    ``_finalize_claim``. Without a claim nothing is written: ``_claim_task`` either rolled back or never
    ran, so the Task is still ``pending`` and the periodic sync submits it again.

    Args:
        task_instance: The claimed task, if the claim succeeded
        execution_instance: The claimed execution, if the claim succeeded
        error_message (str): Custom error message
        exception (Exception): Optional exception that caused the error
        task_id (int): Task ID, for logging when there is no claim

    Returns:
        dict: Error result dictionary
    """
    if exception:
        error_message = error_message or f"Task execution failed: {str(exception)}"

    if task_instance is None or execution_instance is None:
        logger.warning(f"Task {task_id} failed before it was claimed, leaving it for the next sync: {error_message}")
        return create_task_result("error", error=error_message)

    try:
        _finalize_claim(task_instance, execution_instance, "failed", error_message=error_message)
    except Exception as save_error:
        logger.exception(f"Failed to update task status after error: {save_error}")

    if task_instance.can_retry():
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
    Record the result of a claimed attempt.

    Args:
        task_instance: The claimed task
        execution_instance: The execution created by the claim
        status (str): "completed" or "failed"
        result_data (dict): Optional result data
        error_message (str): Optional error message

    Note:
        Only ``_claim_task`` moves a task to "running" (it also sets started_at and increments
        attempts), so only terminal results are accepted here. Results of an attempt that no
        longer owns the task are dropped, see ``_finalize_claim``.
    """
    if status not in ("completed", "failed"):
        raise ValueError(f"update_task_status only records 'completed' or 'failed', not {status!r}")

    _finalize_claim(task_instance, execution_instance, status, error_message=error_message, result_data=result_data)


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


def _check_db_ready(connection, probe_tables, *, vendor="postgresql"):
    """Return True if at least one probe table exists in the database."""
    with connection.cursor() as cursor:
        for table in probe_tables:
            if vendor == "microsoft":
                cursor.execute("SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = %s", [table])
            else:
                cursor.execute("SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = %s)", [table])
            if cursor.fetchone()[0]:
                return True
    return False


def get_db_connection(db_name: str = "awx"):
    """
    Get a collector connection for the selected database.

    PostgreSQL uses its raw connection to retain COPY support. SQL Server uses
    the Django wrapper so its cursor translates parameters and returns tuples.

    Args:
        db_name: Database name from Django settings (default: 'awx')

    Returns:
        The raw psycopg3 connection or the Django SQL Server connection wrapper.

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

    if is_mssql(django_connection):
        return django_connection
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
        from django.db import connections

        # Use get_db_connection() to inherit stale-connection recovery logic
        # (SELECT 1 probe + reconnect), preventing false negatives on transient stale connections
        raw_conn = get_db_connection("awx")
        django_connection = connections["awx"]
        if is_mssql(django_connection):
            # Django's cursor translates %s placeholders to pyodbc's qmark style.
            return _check_db_ready(django_connection, _AWX_PROBE_TABLES, vendor="microsoft")
        return _check_db_ready(raw_conn, _AWX_PROBE_TABLES)
    except Exception as e:
        logger.debug(f"AWX DB readiness check failed: {e}")
        return False


def run_with_lock(lock_key: str, task_name: str, fn, **kwargs):
    """
    Execute a task function under a database advisory lock.

    If the lock cannot be acquired (another instance of the same task is running),
    returns an error result which triggers auto-retry.

    Args:
        lock_key: Unique key for the advisory lock
        task_name: Task name for logging
        fn: Task function to execute
        **kwargs: Arguments to pass to fn
    """
    from django.db import close_old_connections, connection

    # Close any stale/unusable connections before acquiring lock
    close_old_connections()

    if is_mssql(connection):
        from ansible_base.lib.utils.db import advisory_lock

        task_lock = advisory_lock(lock_key, wait=False)
    else:
        # Preserve the existing PostgreSQL lock IDs and rolling-upgrade behavior.
        from metrics_utility.library.lock import lock

        task_lock = lock(lock_key, wait=False, db=connection)

    with task_lock as acquired:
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


def _run_post_collect_hook(hook, raw_data: Any, collector_type: str, task_execution_instance: Any) -> None:
    """Call hook(raw_data), swallowing exceptions to protect the rollup pipeline.

    On failure logs a warning and writes a failed TaskExecution record so the
    failure is visible in task monitoring without aborting the anonymisation pipeline.
    """
    try:
        hook(raw_data)
    except Exception as hook_exc:
        error_msg = f"post_collect_hook failed for {collector_type}: {hook_exc}"
        logger.warning(error_msg)
        if task_execution_instance is not None:
            try:
                from apps.tasks.models import TaskExecution

                TaskExecution.objects.create(
                    task=task_execution_instance.task,
                    status="failed",
                    error_message=error_msg,
                    completed_at=timezone.now(),
                )
            except Exception:
                logger.warning("Failed to persist hook failure as TaskExecution")


def _persist_collection(
    collection_model: Any,
    collector_type: str,
    collection_mode: str,
    timestamp: Any,
    rollup_data: Any,
    collection_params: dict,
    task_execution_instance: Any,
) -> dict[str, Any]:
    """Upsert an HourlyMetricsCollection record and return a task result dict."""
    collection, created = collection_model.objects.update_or_create(
        collector_type=collector_type,
        collection_timestamp=timestamp,
        defaults={
            "raw_data": rollup_data,
            "status": "collected",
            "error_message": "",
            "collection_parameters": collection_params,
            "task_execution": task_execution_instance,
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


def _record_collection_failure(collection_model: Any, collector_type: str, timestamp: Any, failure: dict) -> None:
    """Record a failed bucket only if a concurrent collection hasn't already succeeded."""
    with contextlib.suppress(Exception), transaction.atomic():
        collection, created = collection_model.objects.select_for_update().get_or_create(
            collector_type=collector_type,
            collection_timestamp=timestamp,
            defaults=failure,
        )
        if not created and collection.status not in ("collected", "processed"):
            for field, value in failure.items():
                setattr(collection, field, value)
            collection.save(update_fields=[*failure, "modified"])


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
    from apps.tasks.models import HourlyMetricsCollection

    if collector_type not in collector_registry:
        valid = ", ".join(sorted(collector_registry.keys()))
        return create_task_result("error", error=f"Unknown collector_type: {collector_type}. Valid types: {valid}")

    config = collector_registry[collector_type]
    log_task_execution(f"collect_{collector_type}", "processing", f"Collecting {collector_type} ({collection_mode})")

    collection_params = _serialize_args(collector_kwargs)

    task_execution_instance = None
    if task_execution_id:
        try:
            from apps.tasks.models import TaskExecution

            task_execution_instance = TaskExecution.objects.get(id=task_execution_id)
        except Exception:
            logger.debug(f"TaskExecution {task_execution_id} not found, proceeding without link")

    try:
        # For snapshot collectors, filter out collection_time (audit-only param, not used by collector)
        actual_collector_kwargs = collector_kwargs.copy() if collector_kwargs else {}
        if collection_mode == "snapshot":
            actual_collector_kwargs.pop("collection_time", None)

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
            _run_post_collect_hook(post_collect_hook, raw_data, collector_type, task_execution_instance)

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
            task_execution_instance,
        )

    except Exception as e:
        logger.exception(f"Failed to collect {collector_type} {collection_mode} metrics: {str(e)}")

        # Lock and recheck the bucket so a failure cannot overwrite a concurrent success.
        # Analytics-only collectors deliberately do not use the hourly collection table.
        if config.get("persist_to_hourly", True):
            _record_collection_failure(
                HourlyMetricsCollection,
                collector_type,
                timestamp,
                {
                    "raw_data": {},
                    "status": "failed",
                    "error_message": str(e),
                    "collection_parameters": collection_params,
                    "task_execution": task_execution_instance,
                },
            )

        return create_task_result(
            "error",
            {"task_type": f"collect_{collector_type}", "collector_type": collector_type},
            error=f"Collection failed: {str(e)}",
        )
