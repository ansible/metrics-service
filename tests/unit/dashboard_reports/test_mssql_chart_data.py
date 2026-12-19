"""SQL Server chart parity against PostgreSQL, without mutating database fixtures."""

from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.db.utils import ConnectionHandler
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from apps.dashboard_reports.filters import ReportParams
from apps.dashboard_reports.models import AnyArray
from apps.dashboard_reports.read_scope import ReadScope, ReadScopeKind
from apps.dashboard_reports.viewsets.dashboard_report import DashboardReportViewSet


def _pin_global_read_scope(view: DashboardReportViewSet) -> DashboardReportViewSet:
    """Give the view an authenticated-equivalent GLOBAL read scope.

    These tests exercise chart aggregation, not access control; since #667 the
    dashboard reads are default-deny, so an unscoped view would aggregate an
    empty queryset. Pin the scope on the request the way the read-scope tests do.
    """
    if getattr(view, "request", None) is None:
        view.request = APIRequestFactory().get("/")
    view.request._read_scope = ReadScope(ReadScopeKind.GLOBAL)
    return view


@pytest.mark.unit
@pytest.mark.parametrize("method", ["get", "post"])
def test_mssql_chart_matches_postgres_across_dst_and_filters(django_db_blocker, method):
    """Both backends emit the same in-range buckets; filtered endpoint bounds remain inclusive."""
    tz = ZoneInfo("America/New_York")
    view = DashboardReportViewSet()
    factory = APIRequestFactory()
    if method == "post":
        view.request = factory.post("/", {}, format="json")
        view.request.report_params = ReportParams({"organization": [1], "label": [100], "tz": str(tz)})
    else:
        view.request = factory.get("/", {"organization": 1, "label": 100, "tz": str(tz)})
    _pin_global_read_scope(view)
    view.kwargs = {
        "start_date": datetime(2025, 3, 9, 1, 20, tzinfo=tz),
        "end_date": datetime(2025, 3, 9, 5, 10, tzinfo=tz),
    }
    source = """
        WITH dashboard_job_data (id, finished, num_hosts, organization_id, job_type, launch_type) AS (
            VALUES
                (1, TIMESTAMPTZ '2025-03-09 06:19:00+00', 8, 1, 'job', NULL),
                (2, TIMESTAMPTZ '2025-03-09 06:20:00+00', 2, 1, 'job', NULL),
                (3, TIMESTAMPTZ '2025-03-09 07:00:00+00', 3, 1, 'job', NULL),
                (4, TIMESTAMPTZ '2025-03-09 07:30:00+00', 9, 2, 'job', NULL),
                (5, TIMESTAMPTZ '2025-03-09 08:10:00+00', 6, 1, 'job', NULL),
                (6, TIMESTAMPTZ '2025-03-09 09:10:00+00', 4, 1, 'job', NULL),
                (7, TIMESTAMPTZ '2025-03-09 09:11:00+00', 7, 1, 'job', NULL),
                (8, TIMESTAMPTZ '2025-03-09 09:00:00+00', 5, 1, 'job', 'sync'),
                (9, TIMESTAMPTZ '2025-03-09 09:05:00+00', 5, 1, 'systemjob', NULL)
        ), dashboard_job_data_label (job_data_id, label_id) AS (
            VALUES (1, 100), (2, 100), (3, 100), (4, 100), (5, 999),
                   (6, 100), (7, 100), (8, 100), (9, 100)
        )
    """
    statements = []

    def inject_rows(execute, sql, params, many, context):
        statements.append(sql)
        return execute(source + sql, params, many, context)

    with django_db_blocker.unblock(), timezone.override("UTC"), connection.execute_wrapper(inject_rows):
        expected = view.get_chart_data()
        statements.clear()
        # Exercise the SQL Server branch using the live PostgreSQL database. Keep its
        # array syntax for the unrelated ID lookup while both paths use the same rows.
        with patch.object(connection, "vendor", "microsoft"), patch.object(AnyArray, "as_microsoft", AnyArray.as_sql):
            actual = view.get_chart_data()

    labels = [datetime(2025, 3, 9, hour, tzinfo=UTC) for hour in (6, 7, 8, 9)]
    assert expected["job_chart"] == {
        "kind": "hour",
        "items": [{"label": label, "value": value} for label, value in zip(labels, [1, 1, 0, 1], strict=True)],
    }
    assert expected["host_chart"]["items"] == [
        {"label": label, "value": value} for label, value in zip(labels, [2, 3, 0, 4], strict=True)
    ]
    assert actual == expected
    assert len(statements) == 1
    assert "generate_series" not in statements[0].lower()


@pytest.mark.unit
def test_mssql_chart_rejects_non_utc_active_timezone():
    view = DashboardReportViewSet()
    view.kwargs = {
        "start_date": datetime(2025, 3, 9, 5, tzinfo=UTC),
        "end_date": datetime(2025, 3, 10, 5, tzinfo=UTC),
    }
    with (
        patch.object(connection, "vendor", "microsoft"),
        patch.object(view, "_prepare_chart_querysets", side_effect=AssertionError("must reject before querying")),
        timezone.override("America/New_York"),
        pytest.raises(NotImplementedError, match="timezone"),
    ):
        view.get_chart_data()


@pytest.mark.unit
@pytest.mark.parametrize(
    "start,end,kind,job_dates,labels,counts",
    [
        (
            datetime(2024, 2, 28, 12, tzinfo=UTC),
            datetime(2024, 3, 1, 12, tzinfo=UTC),
            "day",
            [datetime(2024, 2, 28, 12, tzinfo=UTC), datetime(2024, 3, 1, 12, tzinfo=UTC)],
            [(2024, 2, 28), (2024, 2, 29), (2024, 3, 1)],
            [1, 0, 1],
        ),
        (
            datetime(2023, 12, 15, tzinfo=UTC),
            datetime(2024, 3, 20, tzinfo=UTC),
            "month",
            [datetime(2023, 12, 15, tzinfo=UTC), datetime(2024, 3, 20, tzinfo=UTC)],
            [(2023, 12, 1), (2024, 1, 1), (2024, 2, 1), (2024, 3, 1)],
            [1, 0, 0, 1],
        ),
        (
            datetime(2023, 12, 15, tzinfo=UTC),
            datetime(2025, 3, 20, tzinfo=UTC),
            "year",
            [datetime(2023, 12, 15, tzinfo=UTC), datetime(2025, 3, 20, tzinfo=UTC)],
            [(2023, 1, 1), (2024, 1, 1), (2025, 1, 1)],
            [1, 0, 1],
        ),
        (
            datetime(2024, 2, 28, 12, tzinfo=UTC),
            datetime(2024, 3, 1, 12, tzinfo=UTC),
            "day",
            [datetime(2024, 2, 28, 11, tzinfo=UTC)],
            [(2024, 2, 28), (2024, 2, 29), (2024, 3, 1)],
            [0, 0, 0],
        ),
        (
            datetime(2025, 11, 2, 4, 30, tzinfo=UTC),
            datetime(2025, 11, 2, 8, 30, tzinfo=UTC),
            "hour",
            [datetime(2025, 11, 2, 5, 30, tzinfo=UTC), datetime(2025, 11, 2, 6, 30, tzinfo=UTC)],
            [(2025, 11, 2, hour) for hour in (4, 5, 6, 7, 8)],
            [0, 1, 1, 0, 0],
        ),
        (
            datetime(2024, 1, 1, 12, tzinfo=UTC),
            datetime(2024, 1, 1, 12, tzinfo=UTC),
            "hour",
            [datetime(2024, 1, 1, 12, tzinfo=UTC)],
            [(2024, 1, 1, 12)],
            [1],
        ),
        (
            datetime(2024, 2, 28, 12, tzinfo=UTC),
            datetime(2024, 3, 1, 12, tzinfo=UTC),
            "day",
            [
                datetime(2024, 2, 28, 12, tzinfo=UTC),
                datetime(2024, 2, 28, 13, tzinfo=UTC),
                datetime(2024, 3, 1, 12, tzinfo=UTC),
            ],
            [(2024, 2, 28), (2024, 2, 29), (2024, 3, 1)],
            [2, 0, 1],
        ),
        (
            datetime(2025, 6, 15, 10, tzinfo=UTC),
            datetime(2025, 6, 20, 23, tzinfo=UTC),
            "day",
            [datetime(2025, 6, 15, 10, tzinfo=UTC), datetime(2025, 6, 20, 23, tzinfo=UTC)],
            [(2025, 6, day) for day in range(15, 21)],
            [1, 0, 0, 0, 0, 1],
        ),
    ],
)
def test_mssql_chart_periods_match_postgres(start, end, kind, job_dates, labels, counts, django_db_blocker):
    view = DashboardReportViewSet()
    view.request = APIRequestFactory().get("/")
    _pin_global_read_scope(view)
    view.kwargs = {"start_date": start, "end_date": end}
    placeholders = ", ".join("(%s, %s, %s, %s, %s)" for _ in job_dates)
    source = f"""
        WITH dashboard_job_data (id, finished, num_hosts, job_type, launch_type) AS
            (VALUES {placeholders})
    """
    source_params = [value for index, date in enumerate(job_dates, 1) for value in (index, date, 3, "job", None)]

    def inject_rows(execute, sql, params, many, context):
        return execute(source + sql, (*source_params, *params), many, context)

    with django_db_blocker.unblock(), timezone.override("UTC"), connection.execute_wrapper(inject_rows):
        expected = view.get_chart_data()
        with patch.object(connection, "vendor", "microsoft"):
            actual = view.get_chart_data()

    assert actual == expected
    assert actual["job_chart"] == {
        "kind": kind,
        "items": [
            {"label": datetime(*label, tzinfo=UTC), "value": value} for label, value in zip(labels, counts, strict=True)
        ],
    }
    assert [item["value"] for item in actual["host_chart"]["items"]] == [value * 3 for value in counts]


@pytest.mark.unit
def test_mssql_chart_rejects_non_utc_database_timezone():
    view = DashboardReportViewSet()
    view.kwargs = {
        "start_date": datetime(2025, 3, 9, 5, tzinfo=UTC),
        "end_date": datetime(2025, 3, 10, 5, tzinfo=UTC),
    }
    with (
        patch.object(connection, "vendor", "microsoft"),
        patch.object(connection, "timezone_name", "America/New_York"),
        timezone.override("UTC"),
        pytest.raises(NotImplementedError, match="timezone"),
    ):
        view.get_chart_data()


@pytest.mark.unit
def test_mssql_chart_rejects_disabled_timezone_support():
    view = DashboardReportViewSet()
    view.kwargs = {
        "start_date": datetime(2025, 3, 9, 5, tzinfo=UTC),
        "end_date": datetime(2025, 3, 10, 5, tzinfo=UTC),
    }
    with (
        override_settings(USE_TZ=False),
        patch.object(connection, "vendor", "microsoft"),
        pytest.raises(NotImplementedError, match="timezone"),
    ):
        view.get_chart_data()


@pytest.mark.unit
@pytest.mark.parametrize("hosts,total", [((2147483640, 20), 2147483660), ((None, None), 0)])
def test_mssql_chart_preserves_host_totals(django_db_blocker, hosts, total):
    view = DashboardReportViewSet()
    view.request = APIRequestFactory().get("/")
    _pin_global_read_scope(view)
    view.kwargs = {
        "start_date": datetime(2025, 1, 1, tzinfo=UTC),
        "end_date": datetime(2025, 1, 1, 1, tzinfo=UTC),
    }
    source = """
        WITH dashboard_job_data (id, finished, num_hosts, job_type, launch_type) AS (VALUES
            (1, TIMESTAMPTZ '2025-01-01 00:10:00+00', %s::integer, 'job', NULL),
            (2, TIMESTAMPTZ '2025-01-01 00:20:00+00', %s::integer, 'job', NULL)
        )
    """

    def inject_rows(execute, sql, params, many, context):
        return execute(source + sql, (*hosts, *params), many, context)

    with django_db_blocker.unblock(), timezone.override("UTC"), connection.execute_wrapper(inject_rows):
        expected = view.get_chart_data()
        with patch.object(connection, "vendor", "microsoft"):
            actual = view.get_chart_data()

    assert actual == expected
    assert len(actual["job_chart"]["items"]) == 2
    assert actual["host_chart"]["items"][0]["value"] == total
    assert actual["job_chart"]["items"][0]["value"] == 2


@pytest.mark.unit
def test_mssql_chart_compiles_filtered_grouped_query():
    """Compile the actual chart queryset with SQL Server without opening a connection."""
    sql_server = ConnectionHandler({"default": {"ENGINE": "ansible_base.backends.mssql"}})["default"]
    sql_server.__dict__["sql_server_version"] = 2022
    view = DashboardReportViewSet()
    view.request = APIRequestFactory().get("/", {"organization": 1, "label": 100})
    _pin_global_read_scope(view)
    view.kwargs = {
        "start_date": datetime(2025, 3, 9, 5, tzinfo=UTC),
        "end_date": datetime(2025, 3, 10, 5, tzinfo=UTC),
    }
    compiled = []

    def capture(queryset):
        compiled.append(queryset.query.get_compiler(connection=sql_server).as_sql())
        return iter(())

    with patch.object(connection, "vendor", "microsoft"), patch.object(QuerySet, "__iter__", capture):
        result = view.get_chart_data()

    assert [item["value"] for item in result["job_chart"]["items"]] == [0, 0]
    assert len(compiled) == 1
    sql, params = compiled[0]
    assert "GROUP BY" in sql
    assert sql.count("SUM(CAST(") == 2
    assert sql.count("OPENJSON(%s)") == 2
    assert "generate_series" not in sql.lower()
    assert "[1]" in params
    assert "[100]" in params
