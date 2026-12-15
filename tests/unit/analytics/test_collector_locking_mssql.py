"""Collector request locks must remain transaction-scoped on each backend."""

from contextlib import contextmanager

import pytest
from django.db import OperationalError
from django.db.transaction import TransactionManagementError


class Database:
    def __init__(self, vendor, result=None, in_atomic_block=True):
        self.vendor = vendor
        self.result = result
        self.in_atomic_block = in_atomic_block
        self.statements = []

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, query, params):
        self.statements.append((query, params))

    def fetchone(self):
        return self.result


@pytest.mark.unit
def test_sql_server_collector_lock_uses_bound_transaction_owned_resource():
    from apps.analytics.locking import acquire_collector_lock

    database = Database("microsoft", (0,))
    acquire_collector_lock(database, "collector];unexpected")
    query, params = database.statements[0]
    assert "sp_getapplock" in query
    assert "@LockOwner='Transaction'" in query
    assert "collector];unexpected" not in query
    assert params == ["analytics:collect:collector];unexpected"]


@pytest.mark.unit
@pytest.mark.parametrize("result", [None, (-1,), (-2,), (-3,), (-999,)])
def test_sql_server_collector_lock_fails_closed_if_not_acquired(result):
    from apps.analytics.locking import acquire_collector_lock

    with pytest.raises(OperationalError, match="collector lock"):
        acquire_collector_lock(Database("microsoft", result), "collector")


@pytest.mark.unit
def test_sql_server_collector_lock_requires_a_transaction():
    from apps.analytics.locking import acquire_collector_lock

    database = Database("microsoft", (0,), in_atomic_block=False)
    with pytest.raises(TransactionManagementError):
        acquire_collector_lock(database, "collector")
    assert database.statements == []


@pytest.mark.unit
def test_postgresql_collector_lock_keeps_existing_sql():
    from apps.analytics.locking import acquire_collector_lock

    database = Database("postgresql")
    acquire_collector_lock(database, "collector")
    assert database.statements == [
        ("SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)", ["analytics:collect:collector"])
    ]
