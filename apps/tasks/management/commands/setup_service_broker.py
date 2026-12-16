"""Explicitly install the SQL Server objects used by dispatcherd."""

from collections.abc import Callable

from ansible_base.lib.mssql.vendor import is_mssql
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connections

_ROLE_MEMBERSHIP_SQL = (
    "SELECT role_principal.name "
    "FROM sys.database_role_members members "
    "JOIN sys.database_principals role_principal ON members.role_principal_id = role_principal.principal_id "
    "JOIN sys.database_principals member_principal ON members.member_principal_id = member_principal.principal_id "
    "WHERE role_principal.name = 'dispatcherd_runtime' AND member_principal.name = %s"
)

# Fixed batch: the runtime principal is bound as a parameter and looked up in the
# catalog; the DDL is built only from the catalog name via QUOTENAME, and an
# unknown principal aborts the batch via THROW.
_GRANT_MEMBERSHIP_SQL = (
    "DECLARE @ddl nvarchar(4000);\n"
    "SELECT @ddl = N'ALTER ROLE dispatcherd_runtime ADD MEMBER ' + QUOTENAME(name)\n"
    "FROM sys.database_principals\n"
    "WHERE name = %s;\n"
    "IF @ddl IS NULL\n"
    "    THROW 50001, 'The runtime database principal was not found.', 1;\n"
    "EXEC sys.sp_executesql @ddl;"
)


def setup_service_broker(
    using: str = "default", *, runtime_principal: str | None = None, output: Callable[[str], None] = print
) -> None:
    """Install broker objects and grant the specified database runtime principal."""
    connection = connections[using]
    if not is_mssql(connection):
        output("Service Broker setup is not required for this database backend; skipping.")
        return
    if runtime_principal == "":
        raise CommandError("The runtime database principal must not be empty.")

    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT is_broker_enabled, is_read_committed_snapshot_on FROM sys.databases WHERE database_id = DB_ID()"
            )
            flags = cursor.fetchone()
        if not flags or not all(flags):
            raise CommandError("Enable Service Broker and READ_COMMITTED_SNAPSHOT before running setup.")

        from ansible_base.lib.mssql.notify import sql_server_conn_string_from_settings_dict
        from dispatcherd.brokers.sqlserver import Broker

        # Provision only the database whose flags were checked above; notification
        # overrides may intentionally point at a different connection.
        Broker.setup_database(
            {"connection_string": sql_server_conn_string_from_settings_dict(connection.settings_dict)}
        )

        with connection.cursor() as cursor:
            cursor.execute("SELECT USER_NAME(), IS_SRVROLEMEMBER('sysadmin')")
            current_principal, is_sysadmin = cursor.fetchone()
            principal = runtime_principal or current_principal
            if not isinstance(principal, str) or not principal:
                raise CommandError("The runtime database principal could not be resolved.")
            if principal != "dbo" and (runtime_principal is not None or not is_sysadmin):
                cursor.execute(_ROLE_MEMBERSHIP_SQL, [principal])
                if cursor.fetchone() is None:
                    try:
                        cursor.execute(_GRANT_MEMBERSHIP_SQL, [principal])
                    except DatabaseError:
                        # Another installer may have granted membership since our check, or the
                        # principal may not exist (THROW). Only accept the failure if the
                        # intended membership now exists.
                        cursor.execute(_ROLE_MEMBERSHIP_SQL, [principal])
                        if cursor.fetchone() is None:
                            raise
    except CommandError:
        raise
    except Exception as error:
        raise CommandError(f"Service Broker setup failed ({type(error).__name__}); details suppressed.") from None

    output("Service Broker objects and runtime access are configured.")


class Command(BaseCommand):
    """Run SQL Server Service Broker setup as an installation step."""

    help = "Install dispatcherd Service Broker objects (no-op for other database backends)"

    def add_arguments(self, parser):
        parser.add_argument("--database", default="default", help="Django database alias used for provisioning")
        parser.add_argument("--runtime-principal", help="Database user that receives the dispatcherd runtime role")

    def handle(self, *args, **options):
        setup_service_broker(
            using=options["database"], runtime_principal=options["runtime_principal"], output=self.stdout.write
        )
