"""Service Broker setup must be explicit and avoid disconnecting database sessions."""

import importlib
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError
from django.db import DatabaseError


class Database:
    vendor = "microsoft"

    def __init__(self, rows):
        self.rows = iter(rows)
        self.statements = []
        self.settings_dict = {"HOST": "admin-db.example", "NAME": "metrics"}
        self.ops = SimpleNamespace(quote_name=lambda name: f"[{name}]")

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, params=None):
        self.statements.append((sql, params))

    def fetchone(self):
        return next(self.rows)


@pytest.mark.unit
def test_postgresql_service_broker_setup_is_a_noop():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    messages = []
    with patch.object(module, "connections", {"default": SimpleNamespace(vendor="postgresql")}):
        module.setup_service_broker(output=messages.append)
    assert messages == ["Service Broker setup is not required for this database backend; skipping."]


@pytest.mark.unit
@pytest.mark.parametrize("flags", [(False, True), (True, False)])
def test_sql_server_setup_requires_broker_and_snapshot_without_altering_database(flags):
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    database = Database([flags])
    with patch.object(module, "connections", {"default": database}), pytest.raises(CommandError):
        module.setup_service_broker(output=lambda _: None)
    assert len(database.statements) == 1
    assert "ALTER DATABASE" not in database.statements[0][0]


@pytest.mark.unit
def test_sql_server_setup_installs_objects_and_grants_runtime_role():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    database = Database([(True, True), ("metrics_user", 0), None])
    messages = []
    with (
        patch.object(module, "connections", {"default": database}),
        patch(
            "ansible_base.lib.mssql.notify.sql_server_conn_string_from_settings_dict",
            return_value="synthetic-connection",
        ),
        patch("dispatcherd.brokers.sqlserver.Broker.setup_database") as provision,
    ):
        module.setup_service_broker(output=messages.append)
    provision.assert_called_once_with({"connection_string": "synthetic-connection"})
    grants = [(sql, params) for sql, params in database.statements if "sys.sp_executesql" in sql]
    assert len(grants) == 1
    assert grants[0][1] == ["metrics_user"]
    assert "metrics_user" not in grants[0][0]
    assert all("ROLLBACK IMMEDIATE" not in sql for sql, _ in database.statements)
    assert messages == ["Service Broker objects and runtime access are configured."]


@pytest.mark.unit
def test_admin_can_grant_broker_access_to_a_separate_runtime_principal():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    database = Database([(True, True), ("dbo", 1), None])
    with (
        patch.object(module, "connections", {"default": database}),
        patch(
            "ansible_base.lib.mssql.notify.sql_server_conn_string_from_settings_dict",
            return_value="synthetic-connection",
        ),
        patch("dispatcherd.brokers.sqlserver.Broker.setup_database"),
    ):
        module.setup_service_broker(runtime_principal="metrics_runtime", output=lambda _: None)
    grants = [(sql, params) for sql, params in database.statements if "sys.sp_executesql" in sql]
    assert len(grants) == 1
    assert grants[0][1] == ["metrics_runtime"]


@pytest.mark.unit
def test_bracket_principal_is_bound_as_parameter_not_interpolated():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    database = Database([(True, True), ("dbo", 1), None])
    principal = "name];evil]--"
    with (
        patch.object(module, "connections", {"default": database}),
        patch(
            "ansible_base.lib.mssql.notify.sql_server_conn_string_from_settings_dict",
            return_value="synthetic-connection",
        ),
        patch("dispatcherd.brokers.sqlserver.Broker.setup_database"),
    ):
        module.setup_service_broker(runtime_principal=principal, output=lambda _: None)
    grants = [(sql, params) for sql, params in database.statements if "sys.sp_executesql" in sql]
    assert len(grants) == 1
    sql, params = grants[0]
    assert params == [principal]
    assert principal not in sql
    assert "QUOTENAME(name)" in sql
    assert "sys.database_principals" in sql
    assert "THROW" in sql


@pytest.mark.unit
@pytest.mark.parametrize("member_after_failure", [True, False])
def test_concurrent_role_grant_is_accepted_only_if_membership_is_confirmed(member_after_failure):
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")

    class ConcurrentGrantDatabase(Database):
        def execute(self, sql, params=None):
            super().execute(sql, params)
            if "sys.sp_executesql" in sql:
                raise DatabaseError("role grant failed")

    database = ConcurrentGrantDatabase(
        [(True, True), ("dbo", 1), None, ("dispatcherd_runtime",) if member_after_failure else None]
    )
    with (
        patch.object(module, "connections", {"default": database}),
        patch(
            "ansible_base.lib.mssql.notify.sql_server_conn_string_from_settings_dict",
            return_value="synthetic-connection",
        ),
        patch("dispatcherd.brokers.sqlserver.Broker.setup_database"),
    ):
        if member_after_failure:
            module.setup_service_broker(runtime_principal="metrics_runtime", output=lambda _: None)
        else:
            with pytest.raises(CommandError, match="Service Broker setup failed"):
                module.setup_service_broker(runtime_principal="metrics_runtime", output=lambda _: None)
    membership_checks = [(sql, params) for sql, params in database.statements if "sys.database_role_members" in sql]
    assert len(membership_checks) == 2
    assert all(params == ["metrics_runtime"] for _, params in membership_checks)


@pytest.mark.unit
def test_empty_runtime_principal_is_rejected_before_database_changes():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    database = Database([])
    with patch.object(module, "connections", {"default": database}), pytest.raises(CommandError):
        module.setup_service_broker(runtime_principal="", output=lambda _: None)
    assert database.statements == []


@pytest.mark.unit
def test_setup_uses_verified_admin_database_not_notification_overrides():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    database = Database([(True, True), ("dbo", 1)])
    with (
        patch.object(module, "connections", {"default": database}),
        patch("ansible_base.lib.mssql.notify.get_sql_server_notify_conn_string", return_value="other-database"),
        patch("ansible_base.lib.mssql.notify.sql_server_conn_string_from_settings_dict", return_value="admin-database"),
        patch("dispatcherd.brokers.sqlserver.Broker.setup_database") as provision,
    ):
        module.setup_service_broker(output=lambda _: None)
    provision.assert_called_once_with({"connection_string": "admin-database"})


@pytest.mark.unit
@pytest.mark.parametrize("principal_row", [("dbo", 0), ("system_admin", 1), ("runtime", 0)])
def test_existing_or_privileged_runtime_access_is_not_regranted(principal_row):
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    database = Database([(True, True), principal_row, ("dispatcherd_runtime",)])
    with (
        patch.object(module, "connections", {"default": database}),
        patch(
            "ansible_base.lib.mssql.notify.sql_server_conn_string_from_settings_dict",
            return_value="synthetic-connection",
        ),
        patch("dispatcherd.brokers.sqlserver.Broker.setup_database"),
    ):
        module.setup_service_broker(output=lambda _: None)
    assert not any("ALTER ROLE" in sql for sql, _ in database.statements)


@pytest.mark.unit
def test_missing_runtime_principal_fails_instead_of_granting():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")

    class MissingPrincipalDatabase(Database):
        def execute(self, sql, params=None):
            super().execute(sql, params)
            if "sys.sp_executesql" in sql:
                # Simulates the batch aborting via THROW for an unknown principal.
                raise DatabaseError("THROW 50001: principal not found")

    database = MissingPrincipalDatabase([(True, True), ("dbo", 1), None, None])
    with (
        patch.object(module, "connections", {"default": database}),
        patch(
            "ansible_base.lib.mssql.notify.sql_server_conn_string_from_settings_dict",
            return_value="synthetic-connection",
        ),
        patch("dispatcherd.brokers.sqlserver.Broker.setup_database"),
        pytest.raises(CommandError, match="Service Broker setup failed"),
    ):
        module.setup_service_broker(runtime_principal="ghost_principal", output=lambda _: None)
    grants = [(sql, params) for sql, params in database.statements if "sys.sp_executesql" in sql]
    assert len(grants) == 1
    assert grants[0][1] == ["ghost_principal"]
    assert "ghost_principal" not in grants[0][0]


@pytest.mark.unit
def test_grant_batch_is_fixed_and_builds_ddl_from_catalog():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    batch = module._GRANT_MEMBERSHIP_SQL
    assert batch.count("%s") == 1
    assert "sys.database_principals" in batch
    assert "QUOTENAME(name)" in batch
    assert "nvarchar(4000)" in batch
    assert "THROW" in batch
    assert "sys.sp_executesql" in batch
    assert "ALTER ROLE dispatcherd_runtime ADD MEMBER" in batch


@pytest.mark.unit
def test_setup_error_does_not_expose_driver_exception():
    module = importlib.import_module("apps.tasks.management.commands.setup_service_broker")
    database = Database([(True, True)])
    marker = "sensitive-driver-detail"
    with (
        patch.object(module, "connections", {"default": database}),
        patch(
            "ansible_base.lib.mssql.notify.sql_server_conn_string_from_settings_dict",
            return_value="synthetic-connection",
        ),
        patch("dispatcherd.brokers.sqlserver.Broker.setup_database", side_effect=RuntimeError(marker)),
        pytest.raises(CommandError) as error,
    ):
        module.setup_service_broker(output=lambda _: None)
    assert marker not in str(error.value)
