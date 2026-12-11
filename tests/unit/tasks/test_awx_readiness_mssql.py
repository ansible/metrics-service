"""Controller readiness uses a database-neutral query and Django's cursor wrapper."""

from unittest.mock import patch

import pytest
from django.db.utils import ConnectionHandler

from apps.tasks.utils import awx_db_ready, get_db_connection


@pytest.mark.unit
def test_sql_server_collector_connection_accepts_django_parameters(django_db_blocker):
    with django_db_blocker.unblock():
        handler = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
        connection = handler["default"]
        connection.vendor = "microsoft"
        try:
            with patch("django.db.connections", {"awx": connection}):
                collector_connection = get_db_connection("awx")
                with collector_connection.cursor() as cursor:
                    cursor.execute("SELECT %s", ["value"])
                    assert cursor.fetchone() == ("value",)
        finally:
            connection.close()


@pytest.mark.unit
def test_sql_server_readiness_uses_django_cursor_for_bound_parameters(django_db_blocker):
    with django_db_blocker.unblock():
        handler = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
        connection = handler["default"]
        with connection.cursor() as cursor:
            cursor.execute("ATTACH DATABASE ':memory:' AS information_schema")
            cursor.execute("CREATE TABLE information_schema.tables (table_name TEXT)")
            cursor.execute("INSERT INTO information_schema.tables VALUES (%s)", ["main_unifiedjob"])

        class SqlServerConnection:
            vendor = "microsoft"

            def cursor(self):
                return connection.cursor()

        try:
            with (
                patch("django.db.connections", {"awx": SqlServerConnection()}),
                patch("apps.tasks.utils.get_db_connection", return_value=object()),
            ):
                assert awx_db_ready() is True
                with connection.cursor() as cursor:
                    cursor.execute("DELETE FROM information_schema.tables")
                assert awx_db_ready() is False
        finally:
            connection.close()
