"""Transaction-scoped serialization for on-demand collector requests."""

from ansible_base.lib.mssql.vendor import is_mssql
from django.db import OperationalError
from django.db.transaction import TransactionManagementError


def acquire_collector_lock(connection, collector: str) -> None:
    """Hold an exclusive collector lock until the current transaction finishes."""
    resource = f"analytics:collect:{collector}"
    if is_mssql(connection):
        if not connection.in_atomic_block:
            raise TransactionManagementError("SQL Server collector locks require an active transaction")
        with connection.cursor() as cursor:
            cursor.execute(
                "DECLARE @result int; "
                "EXEC @result = sys.sp_getapplock @Resource=%s, @LockMode='Exclusive', "
                "@LockOwner='Transaction', @LockTimeout=-1; SELECT @result",
                [resource],
            )
            result = cursor.fetchone()
            if not result or result[0] is None or result[0] < 0:
                raise OperationalError("Unable to acquire the SQL Server collector lock")
        return

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", [resource])
