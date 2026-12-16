"""SQL Server-compatible Controller dashboard filter queries."""

import uuid
from contextlib import contextmanager

import pytest
from django.db.utils import ConnectionHandler

from apps.dashboard_reports import awx_queries
from apps.dashboard_reports.awx_queries import (
    fetch_ids_matching_search,
    fetch_job_types_for_ids,
    fetch_labels,
    fetch_organization_details_for_uuids,
    fetch_organizations,
    fetch_templates,
)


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


UUID_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
UUID_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture
def sql_server_scoped_database(django_db_blocker):
    """SQL Server-shaped option tables with a resource registry, mirroring the Postgres fixture
    in test_awx_queries.py (sqlite stands in for SQL Server, like sql_server_shaped_database)."""
    with django_db_blocker.unblock():
        handler = ConnectionHandler({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
        connection = handler["default"]
        connection.vendor = "microsoft"
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE main_organization (id INTEGER, name TEXT)")
            cursor.execute("INSERT INTO main_organization VALUES (1, 'Alpha'), (2, 'Beta'), (3, 'Gamma')")
            cursor.execute("CREATE TABLE django_content_type (id INTEGER, app_label TEXT, model TEXT)")
            cursor.execute(
                "INSERT INTO django_content_type VALUES (1, 'main', 'organization'), (2, 'main', 'jobtemplate')"
            )
            # Registry rows: orgs 1 and 2 are shared; UUID_A also sits under the jobtemplate
            # content type, which the org queries must ignore.
            cursor.execute(
                "CREATE TABLE dab_resource_registry_resource (content_type_id INTEGER, object_id TEXT, ansible_id TEXT)"
            )
            cursor.execute("INSERT INTO dab_resource_registry_resource VALUES (1, '1', ?)", [str(UUID_A)])
            cursor.execute("INSERT INTO dab_resource_registry_resource VALUES (1, '2', ?)", [str(UUID_B)])
            cursor.execute("INSERT INTO dab_resource_registry_resource VALUES (2, '3', ?)", [str(UUID_A)])
            cursor.execute("CREATE TABLE main_unifiedjobtemplate (id INTEGER, name TEXT, organization_id INTEGER)")
            cursor.execute(
                "INSERT INTO main_unifiedjobtemplate VALUES "
                "(10, 'Alpha deploy', 1), (11, 'Beta deploy', 2), (12, 'Gamma deploy', 3), (13, 'Orphan', NULL)"
            )
            cursor.execute("CREATE TABLE main_jobtemplate (unifiedjobtemplate_ptr_id INTEGER)")
            cursor.execute("INSERT INTO main_jobtemplate VALUES (10), (11), (12), (13)")
            cursor.execute("INSERT INTO main_unifiedjobtemplate VALUES (101, 'Project A', 1), (102, 'Project B', 2)")
            cursor.execute("CREATE TABLE main_project (unifiedjobtemplate_ptr_id INTEGER)")
            cursor.execute("INSERT INTO main_project VALUES (101), (102)")
            cursor.execute("CREATE TABLE main_label (id INTEGER, name TEXT, organization_id INTEGER)")
            cursor.execute("INSERT INTO main_label VALUES (1, 'prod', 1), (2, 'prod', 3), (3, 'unique', 2)")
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


@pytest.mark.unit
def test_sql_server_scope_clause_uses_in_placeholders():
    """The SQL Server scope clause binds one placeholder per ID and keeps the fail-closed default."""
    clause, params = awx_queries._build_where_clause(
        "ujt.", None, None, org_column="ujt.organization_id", allowed_organization_ids=[1, 2], vendor="microsoft"
    )
    assert clause == " WHERE ujt.organization_id IN (%s, %s)"
    assert params == [1, 2]

    # Combined with the SQL Server search and pk clauses.
    clause, params = awx_queries._build_where_clause(
        "l.", "prod", 7, org_column="l.organization_id", allowed_organization_ids=[5], vendor="microsoft"
    )
    assert clause == " WHERE LOWER(l.name) LIKE LOWER(%s) ESCAPE '\\' AND l.id = %s AND l.organization_id IN (%s)"
    assert params == ["%prod%", 7, 5]

    # Without a vendor the PostgreSQL array bind must be preserved untouched.
    clause, params = awx_queries._build_where_clause(
        "ujt.", None, None, org_column="ujt.organization_id", allowed_organization_ids=[1, 2]
    )
    assert clause == " WHERE ujt.organization_id = ANY(%s)"
    assert params == [[1, 2]]


@pytest.mark.unit
def test_sql_server_org_registry_constants_derive_from_the_postgresql_skeleton():
    """The SQL Server registry queries stay in lockstep with the PostgreSQL literals."""
    for query in (awx_queries.MSSQL_ORGANIZATIONS_FOR_UUIDS, awx_queries.MSSQL_ORGANIZATION_DETAILS_FOR_UUIDS):
        assert "::text" not in query
        assert "= ANY" not in query
        assert "IN ({placeholders})" in query
    assert "CAST(o.id AS NVARCHAR(30))" in awx_queries.MSSQL_ORGANIZATIONS_FOR_UUIDS
    details = awx_queries.MSSQL_ORGANIZATION_DETAILS_FOR_UUIDS
    assert details.count("IN ({placeholders})") == 1
    assert details.count("CAST(o.id AS NVARCHAR(30))") == 1
    assert details.count("CAST(o2.id AS NVARCHAR(30))") == 1


@pytest.mark.unit
def test_sql_server_registry_resolves_org_uuids(sql_server_scoped_database):
    db = sql_server_scoped_database
    assert awx_queries.fetch_allowed_organization_ids(db, [UUID_A, UUID_B]) == [1, 2]
    assert awx_queries.fetch_allowed_organization_ids(db, [str(UUID_B)]) == [2]
    # UUID_A is also registered under the jobtemplate content type; only the organization row counts.
    assert awx_queries.fetch_allowed_organization_ids(db, [UUID_A]) == [1]
    assert awx_queries.fetch_allowed_organization_ids(db, [uuid.UUID(int=0)]) == []
    assert awx_queries.fetch_allowed_organization_ids(db, []) == []


@pytest.mark.unit
def test_sql_server_registry_details_resolve_and_normalize_uuids(sql_server_scoped_database):
    db = sql_server_scoped_database
    assert awx_queries.fetch_organization_details_for_uuids(db, [UUID_A, UUID_B]) == [
        (1, "Alpha", UUID_A),
        (2, "Beta", UUID_B),
    ]
    assert awx_queries.fetch_organization_details_for_uuids(db, []) == []


@pytest.mark.unit
def test_sql_server_org_scoped_listing_and_search(sql_server_scoped_database):
    db = sql_server_scoped_database
    items, total = fetch_templates(db_connection=db, allowed_organization_ids=[1, 3], search_str="deploy")
    assert items == [{"id": 10, "name": "Alpha deploy"}, {"id": 12, "name": "Gamma deploy"}]
    assert total == 2

    # Unscoped keeps returning every row.
    items, total = fetch_templates(db_connection=db)
    assert {item["id"] for item in items} == {10, 11, 12, 13}
    assert total == 4

    # Scoped search resolution matches only options inside the allowed organizations.
    assert fetch_ids_matching_search("template", ["deploy"], db, allowed_organization_ids=[2]) == {11}
    assert fetch_ids_matching_search("label", ["prod"], db, allowed_organization_ids=[3]) == {2}
    assert fetch_ids_matching_search("template", ["deploy"], db, allowed_organization_ids=[]) == set()


@pytest.mark.unit
def test_sql_server_org_scoped_labels_disambiguate_duplicates(sql_server_scoped_database):
    db = sql_server_scoped_database
    items, total = fetch_labels(db_connection=db, allowed_organization_ids=[1, 3])
    assert items == [{"id": 1, "name": "prod (Alpha)"}, {"id": 2, "name": "prod (Gamma)"}]
    assert total == 2

    # A single-org scope cannot see the other 'prod', so no suffix is added.
    items, total = fetch_labels(db_connection=db, allowed_organization_ids=[1])
    assert items == [{"id": 1, "name": "prod"}]

    # Fail closed on an empty scope without querying.
    assert fetch_labels(db_connection=db, allowed_organization_ids=[]) == ([], 0)


@pytest.mark.unit
def test_sql_server_org_scoped_pagination(sql_server_scoped_database):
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
            with sql_server_scoped_database.cursor() as cursor:
                yield Cursor(cursor)

    db = Database()
    items, total = fetch_templates(db_connection=db, allowed_organization_ids=[1, 3], limit=1, offset=1)
    assert items == [{"id": 12, "name": "Gamma deploy"}]
    assert total == 2
    assert fetch_templates(db_connection=db, allowed_organization_ids=[1, 3], limit=0) == ([], 2)
