"""On-demand collection must detect an in-flight window on every backend.

``Task.task_data`` is a ``JSONField`` and the original implementation filtered it
with ``task_data__contains``. mssql-django 1.7.4 declares
``supports_json_field_contains = False``, so Django raises ``NotSupportedError``
while *compiling* the queryset -- before any SQL reaches SQL Server -- for the
first trigger of a new window and for every retry of a failed one.

The fix keeps the containment lookup on PostgreSQL (the compatibility anchor:
its statement and plan must not change) and uses the JSON key transform on SQL
Server, where it compiles to ``JSON_VALUE``/``JSON_QUERY``.
"""

import pytest
from django.db.utils import ConnectionHandler

from apps.analytics.v1.views import live_collector_tasks
from apps.tasks.models import Task

COLLECTOR = "controller.unified_jobs_dashboard"


def _mssql_connection():
    """A Django connection wrapper for SQL Server that is never opened."""
    connection = ConnectionHandler({"default": {"ENGINE": "ansible_base.backends.mssql"}})["default"]
    connection.__dict__["sql_server_version"] = 2022
    return connection


def _postgresql_connection():
    return ConnectionHandler({"default": {"ENGINE": "django.db.backends.postgresql"}})["default"]


def _compile(queryset, connection):
    return queryset.query.get_compiler(connection=connection).as_sql()


@pytest.mark.unit
def test_sql_server_lookup_compiles_to_json_value_without_containment():
    sql, params = _compile(live_collector_tasks(_mssql_connection(), COLLECTOR), _mssql_connection())

    assert "JSON_VALUE" in sql
    # The containment operator is exactly what mssql-django cannot compile.
    assert "@>" not in sql
    # The pending/running restriction and the collector value are still bound.
    assert {"pending", "running", COLLECTOR} <= set(params)


@pytest.mark.unit
def test_postgresql_lookup_still_uses_json_containment():
    """Guard the deliberate decision that only the SQL Server branch changes.

    PostgreSQL is the compatibility anchor: its statement must stay the
    containment lookup it ships today, or SQL Server support silently starts
    moving PostgreSQL's plan and behavior.

    The assertions are token-based on purpose. Comparing the whole statement
    would pin Django's SQL formatting, so a Django upgrade with no behavior
    change would fail this test for the wrong reason.
    """
    sql, _ = _compile(live_collector_tasks(_postgresql_connection(), COLLECTOR), _postgresql_connection())

    assert "@>" in sql
    assert "JSON_VALUE" not in sql


@pytest.mark.unit
@pytest.mark.django_db
def test_sql_server_predicate_selects_only_live_tasks_of_the_same_collector():
    """The SQL Server predicate is executed here on PostgreSQL: the key-transform
    semantics are backend-independent, SQL Server compilation is covered above."""
    live = Task.objects.create(
        name="live-collect",
        function_name="collect_analytics_on_demand",
        task_data={"collector": COLLECTOR, "since": "2026-08-17T10:00:00Z"},
        status="running",
    )
    Task.objects.create(
        name="completed-collect",
        function_name="collect_analytics_on_demand",
        task_data={"collector": COLLECTOR},
        status="completed",
    )
    Task.objects.create(
        name="other-collector",
        function_name="collect_analytics_on_demand",
        task_data={"collector": "controller.config"},
        status="pending",
    )

    tasks = live_collector_tasks(_mssql_connection(), COLLECTOR)

    assert list(tasks) == [live]


@pytest.mark.unit
@pytest.mark.django_db
def test_sql_server_predicate_excludes_the_requeued_task():
    live = Task.objects.create(
        name="live-collect",
        function_name="collect_analytics_on_demand",
        task_data={"collector": COLLECTOR},
        status="running",
    )

    assert live_collector_tasks(_mssql_connection(), COLLECTOR, exclude_pk=live.pk).first() is None
