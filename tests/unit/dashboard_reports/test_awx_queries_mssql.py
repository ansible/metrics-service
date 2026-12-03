"""SQL Server-compatible Controller dashboard filter queries."""

from contextlib import contextmanager

import pytest
from django.db.utils import ConnectionHandler

from apps.dashboard_reports.awx_queries import fetch_ids_matching_search, fetch_job_types_for_ids, fetch_organizations


@pytest.fixture
def sql_server_shaped_database(django_db_blocker):
    with django_db_blocker.unblock():
        handler = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
        connection = handler["default"]
        connection.vendor = "microsoft"
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE main_organization (id INTEGER, name TEXT)")
            cursor.execute("INSERT INTO main_organization VALUES (1, 'North'), (2, 'South'), (3, 'literal%_[x]')")
            cursor.execute("CREATE TABLE django_content_type (id INTEGER, model TEXT)")
            cursor.execute("INSERT INTO django_content_type VALUES (1, 'job')")
            cursor.execute("CREATE TABLE main_unifiedjob (id INTEGER, polymorphic_ctype_id INTEGER)")
            cursor.execute("INSERT INTO main_unifiedjob VALUES (101, 1), (102, 1)")
        try:
            yield connection
        finally:
            connection.close()


@pytest.mark.unit
def test_sql_server_search_is_case_insensitive_and_escapes_wildcards(sql_server_shaped_database):
    db = sql_server_shaped_database
    assert fetch_organizations(db_connection=db, search_str="north") == ([{"id": 1, "name": "North"}], 1)
    assert fetch_organizations(db_connection=db, search_str="%_[x]") == ([{"id": 3, "name": "literal%_[x]"}], 1)
    assert fetch_ids_matching_search("organization", ["north", "%_[x]"], db) == {1, 3}


@pytest.mark.unit
def test_sql_server_job_types_accept_many_ids(sql_server_shaped_database):
    ids = list(range(1, 2205))
    assert fetch_job_types_for_ids(sql_server_shaped_database, ids) == {101: "job", 102: "job"}


@pytest.mark.unit
def test_sql_server_search_batches_many_terms(sql_server_shaped_database):
    assert fetch_ids_matching_search("organization", ["not present"] * 500 + ["north"], sql_server_shaped_database) == {
        1
    }


@pytest.mark.unit
def test_sql_server_pagination_preserves_total_and_page(sql_server_shaped_database):
    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def execute(self, query, params):
            suffix = " OFFSET %s ROWS FETCH NEXT %s ROWS ONLY"
            if query.endswith(suffix):
                query = query[: -len(suffix)] + " LIMIT %s OFFSET %s"
                params = [*params[:-2], params[-1], params[-2]]
            return self.cursor.execute(query, params)

        def __getattr__(self, name):
            return getattr(self.cursor, name)

    class Database:
        vendor = "microsoft"

        @contextmanager
        def cursor(self):
            with sql_server_shaped_database.cursor() as cursor:
                yield Cursor(cursor)

    db = Database()
    assert fetch_organizations(db_connection=db, limit=1, offset=1) == ([{"id": 2, "name": "South"}], 3)
    assert fetch_organizations(db_connection=db, limit=0) == ([], 3)
