"""SQL Server compilation of the shared dashboard ID filters."""

import json

import pytest
from django.db import connection
from django.db.models import F
from django.db.utils import ConnectionHandler

from apps.dashboard_reports.models import AnyArray, JobData


@pytest.fixture
def sql_server_connection():
    """Compile with the real SQL Server backend without connecting to a server."""
    connection = ConnectionHandler({"default": {"ENGINE": "ansible_base.backends.mssql"}})["default"]
    connection.__dict__["sql_server_version"] = 2022
    return connection


def compile_query(queryset, connection):
    return queryset.order_by().query.get_compiler(connection=connection).as_sql()


@pytest.mark.unit
def test_sql_server_id_filter_binds_a_single_json_array(sql_server_connection):
    ids = [*range(5000), 2**63, -(2**63) - 1]

    sql, params = compile_query(JobData.objects.templates(ids), sql_server_connection)

    assert "OPENJSON(%s)" in sql
    assert "TRY_CONVERT(int, [value])" in sql
    assert "TRY_CONVERT(int, [value]) IS NOT NULL" in sql
    assert len(params) == 1
    assert json.loads(params[0]) == ids


@pytest.mark.unit
@pytest.mark.parametrize("field", ["organization", "project", "template", "label"])
def test_sql_server_exclusions_keep_nulls_and_bind_ids(field, sql_server_connection):
    sql, params = compile_query(JobData.objects.exclude_ids(field, [1, 2]), sql_server_connection)

    assert "OPENJSON(%s)" in sql
    assert any(isinstance(param, str) and json.loads(param) == [1, 2] for param in params)
    if field == "label":
        assert "NOT EXISTS" in sql
    else:
        assert "IS NULL" in sql
        assert "NOT (" in sql


@pytest.mark.unit
def test_postgresql_id_filter_still_binds_an_array():
    connection = ConnectionHandler({"default": {"ENGINE": "django.db.backends.postgresql"}})["default"]
    ids = list(range(5000))

    sql, params = compile_query(JobData.objects.templates(ids), connection)

    assert "= ANY(%s)" in sql
    assert params == (ids,)


@pytest.mark.unit
def test_sql_server_id_values_are_bound_not_interpolated(sql_server_connection):
    ids = [1, "1); DROP TABLE dashboard_job_data;--"]

    sql, params = compile_query(JobData.objects.filter(AnyArray(F("template_id"), ids)), sql_server_connection)

    assert "DROP TABLE" not in sql
    assert json.loads(params[0]) == ids


@pytest.mark.unit
def test_sql_server_combined_large_filters_use_one_parameter_each(sql_server_connection):
    ids = list(range(5000))
    queryset = JobData.objects.organizations(ids).templates(ids).projects(ids).labels(ids).exclude_ids("label", ids)

    sql, params = compile_query(queryset, sql_server_connection)

    assert sql.count("OPENJSON(%s)") == 5
    assert [json.loads(param) for param in params if isinstance(param, str)] == [ids] * 5
    assert len(params) < 2100


@pytest.mark.unit
@pytest.mark.parametrize(
    "method,ids,expected",
    [
        ("organizations", [1], {101, 104}),
        ("organizations", list(range(1, 5001)), {101, 102, 104}),
        ("organizations", [2**31], set()),
        ("labels", [100], {101, 104}),
        ("exclude_organization", [2**31, -(2**31) - 1], {101, 102, 103, 104}),
        ("exclude_organization", [1, 2**63], {102, 103}),
        ("exclude_label", [100, 2**63], {102, 103}),
        ("exclude_template", [], {101, 102, 103, 104}),
    ],
)
def test_id_filter_results_on_configured_database(method, ids, expected, django_db_blocker):
    """Exercise actual backend SQL with CTE rows only; no tables or fixtures are changed."""
    if method.startswith("exclude_"):
        queryset = JobData.objects.exclude_ids(method.removeprefix("exclude_"), ids)
    else:
        queryset = getattr(JobData.objects, method)(ids)
    sql, params = compile_query(queryset.values_list("job_id", flat=True), connection)
    source_rows = """
        WITH dashboard_job_data (id, job_id, organization_id, project_id, template_id) AS (
            SELECT * FROM (VALUES
                (1, 101, 1, 10, 1000), (2, 102, 2, 20, 2000),
                (3, 103, NULL, NULL, NULL), (4, 104, 1, 10, 1000)
            ) AS jobs (id, job_id, organization_id, project_id, template_id)
        ), dashboard_job_data_label (job_data_id, label_id) AS (
            SELECT * FROM (VALUES (1, 100), (4, 100), (4, 200)) AS labels (job_data_id, label_id)
        )
    """
    with django_db_blocker.unblock(), connection.cursor() as cursor:
        cursor.execute(source_rows + sql, params)
        assert {row[0] for row in cursor.fetchall()} == expected
