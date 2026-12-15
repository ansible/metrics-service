"""SQL Server leaderboard query compilation without a database connection."""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.db.models import QuerySet
from django.db.utils import ConnectionHandler

from apps.dashboard_reports.models import JobData
from apps.dashboard_reports.viewsets.dashboard_leaderboards import _build_activity_levels


@pytest.mark.unit
@pytest.mark.parametrize(
    "vendor,engine",
    [("microsoft", "ansible_base.backends.mssql"), ("postgresql", "django.db.backends.postgresql")],
)
def test_activity_levels_compile_with_existing_filters(vendor, engine):
    backend = ConnectionHandler({"default": {"ENGINE": engine}})["default"]
    if vendor == "microsoft":
        backend.__dict__["sql_server_version"] = 2022
    runs = JobData.objects.filter(
        status="successful",
        job_type="job",
        finished__gte=datetime(2025, 1, 1, tzinfo=UTC),
        finished__lte=datetime(2025, 2, 1, tzinfo=UTC),
    )
    compiled = []

    def capture(queryset):
        if queryset._result_cache is None:
            compiled.append(queryset.query.get_compiler(connection=backend).as_sql())
            queryset._result_cache = []
        return iter(queryset._result_cache)

    with (
        patch.object(connection, "vendor", vendor),
        patch.object(QuerySet, "__iter__", capture),
        patch.object(QuerySet, "__len__", return_value=0),
    ):
        result = _build_activity_levels(runs, None)

    assert [level["total_users"] for level in result] == [0, 0, 0]
    assert len(compiled) == 2
    username_sql, username_params = compiled[0]
    if vendor == "microsoft":
        assert "ROW_NUMBER() OVER" in username_sql
        assert "PARTITION BY" in username_sql
    else:
        assert "DISTINCT ON" in username_sql
    assert "IS NOT NULL" in username_sql
    assert "successful" in username_params
    assert "job" in username_params


@pytest.mark.unit
@pytest.mark.parametrize("current_user_id,current_rank,current_runs", [(1, 2, 2), (12, 3, 2), (13, 13, 1)])
def test_mssql_activity_levels_rank_latest_filtered_usernames_without_writes(
    django_db_blocker, current_user_id, current_rank, current_runs
):
    """Run the window branch against a read-only inline dataset, never a fixture table."""
    sqlite = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})["default"]
    connections["leaderboard_test"] = sqlite
    rows = [
        (1, 1, "Zoe", "2025-01-01 10:00:00", 1, "successful", "job"),
        (2, 1, "alpha", "2025-01-02 10:00:00", 2, "successful", "job"),
        (3, 2, "Alpha", "2025-01-01 10:00:00", 1, "successful", "job"),
        (4, 2, "Alpha", "2025-01-02 10:00:00", 2, "successful", "job"),
        *[(user + 2, user, f"user{user:02d}", "2025-01-01 10:00:00", 1, "successful", "job") for user in range(3, 12)],
        (14, 12, "Old", "2025-01-01 10:00:00", 1, "successful", "job"),
        (15, 12, None, "2025-01-02 10:00:00", 2, "successful", "job"),
        (16, 13, "zz", "2025-01-01 10:00:00", 1, "successful", "job"),
        (17, None, "anonymous", "2025-01-01 10:00:00", 1, "successful", "job"),
        (18, 1, "wrong-status", "2025-01-03 10:00:00", 3, "failed", "job"),
        (19, 1, "wrong-type", "2025-01-04 10:00:00", 3, "successful", "systemjob"),
        (20, 1, "out-of-window", "2025-02-02 10:00:00", 3, "successful", "job"),
    ]
    values = ", ".join("(%s, %s, %s, %s, %s, %s, %s)" for _ in rows)
    source = (
        "WITH dashboard_job_data (id, launched_by_id, launched_by_username, finished, template_id, status, job_type) "
        f"AS (VALUES {values}) "
    )
    source_params = tuple(value for row in rows for value in row)
    statements = []

    def inline_rows(execute, sql, params, many, context):
        assert sql.lstrip().upper().startswith("SELECT")
        statements.append(sql)
        return execute(source + sql, (*source_params, *params), many, context)

    try:
        runs = JobData.objects.using("leaderboard_test").filter(
            status="successful",
            job_type="job",
            finished__gte=datetime(2025, 1, 1, tzinfo=UTC),
            finished__lte=datetime(2025, 2, 1, tzinfo=UTC),
        )
        with (
            django_db_blocker.unblock(),
            patch.object(sqlite, "vendor", "microsoft"),
            sqlite.execute_wrapper(inline_rows),
        ):
            levels = _build_activity_levels(runs, current_user_id)
    finally:
        sqlite.close()
        del connections["leaderboard_test"]

    assert len(statements) == 2
    for level in levels:
        assert level["total_users"] == 13
        assert level["current_user_rank"] == current_rank
        assert level["current_user_runs"] == current_runs
        assert level["leaderboard"] == [
            {"rank": 1, "username": "AL", "runs": 2},
            (
                {"rank": 2, "username": "alpha", "runs": 2, "is_current_user": True}
                if current_user_id == 1
                else {"rank": 2, "username": "AL", "runs": 2}
            ),
            (
                {"rank": 3, "username": "", "runs": 2, "is_current_user": True}
                if current_user_id == 12
                else {"rank": 3, "username": "", "runs": 2}
            ),
            *[{"rank": rank, "username": "US", "runs": 1} for rank in range(4, 11)],
        ]
