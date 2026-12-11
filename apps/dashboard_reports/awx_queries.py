"""
AWX database query helpers for dashboard reports filter dropdowns.

Provides low-level SQL helpers and higher-level fetch functions for retrieving
organizations, job templates, projects, and labels directly from the AWX database.

``allowed_organization_ids``: ``None`` = global (unscoped); empty = fail closed (no query).
"""

import enum
import logging
import uuid
from collections.abc import Sequence
from typing import Any

from apps.tasks.retention import MSSQL_RETENTION_SETTINGS_QUERY, RETENTION_SETTINGS_QUERY

logger = logging.getLogger(__name__)

# The PostgreSQL and SQL Server job-types queries differ only in the WHERE tail:
# PostgreSQL binds the id list as one = ANY(%s) parameter, while SQL Server needs
# individual %s placeholders (batches stay under its 2,100-parameter limit).
# The shared skeleton keeps structural edits flowing to both vendor queries.
_JOB_TYPES_SKELETON = (
    "SELECT uj.id, dct.model FROM main_unifiedjob uj JOIN django_content_type dct ON dct.id = uj.polymorphic_ctype_id"
)


class AWXQuery(enum.Enum):
    """Enumeration of allowed AWX read-only SELECT queries."""

    ORGANIZATIONS = "SELECT id, name FROM main_organization"
    TEMPLATES = (
        "SELECT ujt.id, ujt.name "
        "FROM main_unifiedjobtemplate ujt "
        "JOIN main_jobtemplate jt on jt.unifiedjobtemplate_ptr_id = ujt.id"
    )
    JOB_TYPES_FOR_IDS = _JOB_TYPES_SKELETON + " WHERE uj.id = ANY(%s)"
    JOB_TYPES_FOR_IDS_MSSQL = _JOB_TYPES_SKELETON + " WHERE uj.id IN ({placeholders})"
    PROJECTS = (
        "SELECT ujt.id, ujt.name "
        "FROM main_unifiedjobtemplate ujt "
        "JOIN main_project pj on pj.unifiedjobtemplate_ptr_id = ujt.id"
    )
    # Labels are organization-scoped in AWX: unique_together = (name, organization), so the same
    # name can exist as distinct labels (different ids) across organizations. Join organization so
    # duplicate names can be disambiguated in Python (see format_label_rows / AAP-85133).
    LABELS = (
        "SELECT l.id, l.name, o.name AS organization_name "
        "FROM main_label l "
        "JOIN main_organization o ON o.id = l.organization_id"
    )

    RETENTION_SETTINGS = RETENTION_SETTINGS_QUERY
    # dab_resource_registry_resource.object_id is text, so compare against o.id::text.
    ORGANIZATIONS_FOR_UUIDS = (
        "SELECT o.id "
        "FROM main_organization o "
        "JOIN django_content_type dct ON dct.app_label = 'main' AND dct.model = 'organization' "
        "JOIN dab_resource_registry_resource r ON r.content_type_id = dct.id AND r.object_id = o.id::text "
        "WHERE r.ansible_id = ANY(%s)"
    )
    # Like ORGANIZATIONS_FOR_UUIDS, but returns all registry rows for matched orgs (to catch extra ansible_ids).
    ORGANIZATION_DETAILS_FOR_UUIDS = (
        "SELECT o.id, o.name, r.ansible_id "
        "FROM main_organization o "
        "JOIN django_content_type dct ON dct.app_label = 'main' AND dct.model = 'organization' "
        "JOIN dab_resource_registry_resource r ON r.content_type_id = dct.id AND r.object_id = o.id::text "
        "WHERE o.id IN ("
        "SELECT o2.id "
        "FROM main_organization o2 "
        "JOIN django_content_type dct2 ON dct2.app_label = 'main' AND dct2.model = 'organization' "
        "JOIN dab_resource_registry_resource r2 ON r2.content_type_id = dct2.id AND r2.object_id = o2.id::text "
        "WHERE r2.ansible_id = ANY(%s)"
        ") "
        "ORDER BY o.id, r.ansible_id"
    )


# Owning-organization column per filter-option query; NULL-owner rows never match (fail closed).
_ORG_SCOPE_COLUMNS: dict[AWXQuery, str] = {
    AWXQuery.ORGANIZATIONS: "id",
    AWXQuery.TEMPLATES: "ujt.organization_id",
    AWXQuery.PROJECTS: "ujt.organization_id",
    AWXQuery.LABELS: "l.organization_id",
}

# SQL Server shapes of the org-registry queries above, derived from the PostgreSQL literals so the
# two cannot drift: CAST instead of the ::text cast and one placeholder per UUID instead of a
# single = ANY(%s) array bind (like MSSQL_RETENTION_SETTINGS_QUERY in apps/tasks/retention.py).
MSSQL_ORGANIZATIONS_FOR_UUIDS = AWXQuery.ORGANIZATIONS_FOR_UUIDS.value.replace(
    "o.id::text", "CAST(o.id AS NVARCHAR(30))"
).replace("= ANY(%s)", "IN ({placeholders})")
MSSQL_ORGANIZATION_DETAILS_FOR_UUIDS = (
    AWXQuery.ORGANIZATION_DETAILS_FOR_UUIDS.value.replace("o.id::text", "CAST(o.id AS NVARCHAR(30))")
    .replace("o2.id::text", "CAST(o2.id AS NVARCHAR(30))")
    .replace("= ANY(%s)", "IN ({placeholders})")
)


def _normalize_allowed_organization_ids(value: Any) -> list[int] | None:
    """``None`` passes through; non-integer values raise ``ValueError`` (fail closed)."""
    if value is None:
        return None
    try:
        ids = [int(item) for item in value]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"allowed_organization_ids must be a sequence of integers, got {value!r}") from exc
    return list(dict.fromkeys(ids))


def _normalize_allowed_organization_uuids(value: Sequence[Any]) -> list[uuid.UUID]:
    """Accept UUID instances/strings; anything else raises ``ValueError`` (fail closed)."""
    uuids: list[uuid.UUID] = []
    for item in value:
        if isinstance(item, uuid.UUID):
            parsed = item
        else:
            try:
                parsed = uuid.UUID(str(item))
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError(f"allowed_organization_uuids must contain UUID values, got {item!r}") from exc
        uuids.append(parsed)
    return list(dict.fromkeys(uuids))


def _org_scope_column(awx_query: AWXQuery, allowed_organization_ids: list[int] | None) -> str | None:
    """Owner column for ``awx_query``; unscoped returns ``None``, unknown query raises ``ValueError``."""
    if allowed_organization_ids is None:
        return None
    column = _ORG_SCOPE_COLUMNS.get(awx_query)
    if column is None:
        raise ValueError(f"Organization scoping is not supported for {awx_query.name}")
    return column


def _ilike_contains_pattern(search_str: str) -> str:
    """Return an ILIKE pattern matching names that contain search_str, with backslash as the escape character."""
    # Escape backslash first, then ILIKE wildcards, so user-supplied % and _ are treated literally.
    escaped = search_str.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%"


def _sql_server_contains_pattern(search_str: str) -> str:
    """Escape SQL Server's additional bracket wildcard as well as LIKE wildcards."""
    return _ilike_contains_pattern(search_str).replace("[", "\\[")


def _build_where_clause(
    join_alias: str,
    search_str: str | None,
    pk: Any,
    org_column: str | None = None,
    allowed_organization_ids: list[int] | None = None,
    *,
    vendor: str | None = None,
) -> tuple[str, list[Any]]:
    """Build WHERE clause and parameters for SQL query.

    Scoping adds ``<org_column> = ANY(%s)`` (SQL Server: ``IN (...)``); NULL owners never match.
    """
    where_clauses: list[str] = []
    params: list[Any] = []
    if search_str:
        if vendor == "microsoft":
            where_clauses.append(f"LOWER({join_alias}name) LIKE LOWER(%s) ESCAPE '\\'")
            params.append(_sql_server_contains_pattern(search_str))
        else:
            where_clauses.append(f"{join_alias}name ilike %s ESCAPE E'\\\\'")
            params.append(_ilike_contains_pattern(search_str))
    if pk is not None:
        where_clauses.append(f"{join_alias}id = %s")
        params.append(pk)
    if allowed_organization_ids is not None:
        if not org_column:
            raise ValueError("org_column is required when allowed_organization_ids is set")
        if vendor == "microsoft":
            if allowed_organization_ids:
                # SQL Server has no array binds; one placeholder per ID (scope lists stay small).
                placeholders = ", ".join(["%s"] * len(allowed_organization_ids))
                where_clauses.append(f"{org_column} IN ({placeholders})")
                params.extend(allowed_organization_ids)
            else:
                # Call sites fail closed before an empty scope; keep that true here too.
                where_clauses.append("1 = 0")
        else:
            where_clauses.append(f"{org_column} = ANY(%s)")
            params.append(list(allowed_organization_ids))
    clause = " WHERE " + " AND ".join(where_clauses) if where_clauses else ""
    return clause, params


def _execute_db_query(db_connection, query: str, params: list[Any]) -> tuple[list[str], list[Any]]:
    """Execute SQL query and return columns and data."""
    with db_connection.cursor() as cursor:
        cursor.execute(query, params)
        columns = [col[0] for col in cursor.description]
        data = cursor.fetchall()
    return columns, data


def _execute_count_query(db_connection, count_query: str, params: list[Any]) -> int:
    """Execute a COUNT query and return the integer result."""
    with db_connection.cursor() as cursor:
        cursor.execute(count_query, params)
        return cursor.fetchone()[0]


def _as_uuid(value: Any) -> uuid.UUID:
    """Normalize a database UUID value; anything else raises ``ValueError``."""
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"organization ansible_id from registry is not a UUID, got {value!r}") from exc


def fetch_organization_details_for_uuids(
    db_connection, organization_ansible_ids: Sequence[Any]
) -> list[tuple[int, str, uuid.UUID]]:
    """Bound org ansible_ids → ``(id, name, ansible_id)`` tuples for the matching Controller organizations.

    Returns every registry row for matched organizations, so ambiguity is rejected in both directions
    (``ValueError``). Empty input → no query, ``[]``.
    """
    uuids = _normalize_allowed_organization_uuids(organization_ansible_ids)
    if not uuids:
        return []
    if getattr(db_connection, "vendor", None) == "microsoft":
        placeholders = ", ".join(["%s"] * len(uuids))
        query = MSSQL_ORGANIZATION_DETAILS_FOR_UUIDS.format(placeholders=placeholders)
        # SQL Server has no array binds; UUIDs go one per placeholder, as strings
        # (uniqueidentifier columns convert implicitly; _as_uuid normalizes rows back).
        params: list[Any] = [str(value) for value in uuids]
    else:
        query = AWXQuery.ORGANIZATION_DETAILS_FOR_UUIDS.value
        params = [uuids]
    _, rows = _execute_db_query(db_connection, query, params)
    unique = list(dict.fromkeys((int(row[0]), row[1], _as_uuid(row[2])) for row in rows))
    uuids_by_id: dict[int, set[uuid.UUID]] = {}
    ids_by_uuid: dict[uuid.UUID, set[int]] = {}
    for org_id, _name, ansible_id in unique:
        uuids_by_id.setdefault(org_id, set()).add(ansible_id)
        ids_by_uuid.setdefault(ansible_id, set()).add(org_id)
    for org_id in sorted(uuids_by_id):
        if len(uuids_by_id[org_id]) > 1:
            raise ValueError(
                f"Ambiguous registry mapping: Controller organization {org_id} carries multiple ansible_ids"
            )
    for ansible_id in sorted(ids_by_uuid):
        if len(ids_by_uuid[ansible_id]) > 1:
            raise ValueError(
                f"Ambiguous registry mapping: ansible_id {ansible_id} maps to multiple Controller organizations"
            )
    return sorted(unique, key=lambda row: (row[0], row[2]))


def fetch_allowed_organization_ids(db_connection, allowed_org_uuids: Sequence[Any] | None) -> list[int] | None:
    """Server-derived shared org UUIDs → Controller org IDs; ``None`` = unscoped, empty = ``[]``."""
    if allowed_org_uuids is None:
        return None
    uuids = _normalize_allowed_organization_uuids(allowed_org_uuids)
    if not uuids:
        return []
    if getattr(db_connection, "vendor", None) == "microsoft":
        placeholders = ", ".join(["%s"] * len(uuids))
        query = MSSQL_ORGANIZATIONS_FOR_UUIDS.format(placeholders=placeholders)
        # One placeholder per UUID instead of a single array bind (see above).
        params: list[Any] = [str(value) for value in uuids]
    else:
        query = AWXQuery.ORGANIZATIONS_FOR_UUIDS.value
        params = [uuids]
    _, rows = _execute_db_query(db_connection, query, params)
    return [row[0] for row in rows]


def fetch_data_from_db(awx_query: AWXQuery, join_alias: str = "", **kwargs: Any) -> tuple[list[Any], int]:
    """
    Execute a parameterized SQL query against the AWX database with optional search, pk, limit, and offset filters.

    When ``limit`` is provided, runs a COUNT(*) subquery first to obtain the total matching row count,
    then fetches only the requested page via LIMIT/OFFSET — keeping full table scans out of Python memory.
    When ``limit`` is omitted (e.g. single-row retrieve by pk), returns all matching rows and derives
    the total from the result length.

    ``allowed_organization_ids``: ``None`` = global; empty = ``([], 0)`` (no query).

    Returns ``(rows, total_count)``.
    """
    db_connection = kwargs.get("db_connection")
    search_str = kwargs.get("search_str")
    pk = kwargs.get("pk")
    limit = kwargs.get("limit")
    offset = kwargs.get("offset", 0)
    allowed_organization_ids = _normalize_allowed_organization_ids(kwargs.get("allowed_organization_ids"))
    if allowed_organization_ids is not None and not allowed_organization_ids:
        # Fail closed without touching the database.
        return [], 0
    org_column = _org_scope_column(awx_query, allowed_organization_ids)

    vendor = getattr(db_connection, "vendor", None)
    base_query = (
        MSSQL_RETENTION_SETTINGS_QUERY
        if vendor == "microsoft" and awx_query == AWXQuery.RETENTION_SETTINGS
        else awx_query.value
    )
    where_clause, params = _build_where_clause(
        join_alias,
        search_str,
        pk,
        org_column=org_column,
        allowed_organization_ids=allowed_organization_ids,
        vendor=vendor,
    )
    order_clause = f" ORDER BY {join_alias}name"

    if limit is not None:
        count_query = f"SELECT COUNT(*) FROM ({base_query}{where_clause}) AS _count_subq"  # noqa: S608 base_query is an AWXQuery enum value (hardcoded literal); where_clause uses %s placeholders
        total = _execute_count_query(db_connection, count_query, params)
        if vendor == "microsoft":
            if limit == 0:
                return [], total
            query = base_query + where_clause + order_clause + " OFFSET %s ROWS FETCH NEXT %s ROWS ONLY"
            _, data = _execute_db_query(db_connection, query, params + [offset, limit])
        else:
            query = base_query + where_clause + order_clause + " LIMIT %s OFFSET %s"
            _, data = _execute_db_query(db_connection, query, params + [limit, offset])
    else:
        query = base_query + where_clause + order_clause
        _, data = _execute_db_query(db_connection, query, params)
        total = len(data)

    return data, total


def format_id_name_rows(rows: list[Any]) -> list[dict[str, Any]]:
    """Format rows as list of dicts with 'id' and 'name' keys."""
    return [{"id": row[0], "name": row[1]} for row in rows]


def format_label_rows(rows: list[Any], duplicate_names: set[str]) -> list[dict[str, Any]]:
    """
    Format label rows ``(id, name, organization_name)`` as list of dicts with 'id' and 'name' keys.

    Labels are organization-scoped in AWX (unique by name + organization), so the same name can
    legitimately belong to distinct labels in different organizations. Names present in
    ``duplicate_names`` are disambiguated by appending the organization name in parentheses
    (e.g. "production (Org A)", "production (Org B)"). ``duplicate_names`` must be computed from the
    complete matching dataset (not just the current page) so that a name split across pages is
    still disambiguated consistently on every page. Labels with a unique name are left unchanged.
    """
    items = []
    for row_id, name, organization_name in rows:
        display_name = f"{name} ({organization_name})" if name in duplicate_names else name
        items.append({"id": row_id, "name": display_name})
    return items


def _fetch_duplicate_label_names(
    db_connection,
    join_alias: str,
    search_str: str | None,
    pk: Any,
    allowed_organization_ids: Any = None,
) -> set[str]:
    """
    Return the set of label names that occur more than once across the *complete* matching dataset.

    Uses the same WHERE filters (search/pk) as the main label query but ignores LIMIT/OFFSET,
    so duplicate detection is correct even when paginated. Scoped with
    ``allowed_organization_ids`` too (empty list → no duplicates, no query).
    """
    ids = _normalize_allowed_organization_ids(allowed_organization_ids)
    if ids is not None and not ids:
        return set()
    org_column = _ORG_SCOPE_COLUMNS[AWXQuery.LABELS] if ids is not None else None
    where_clause, params = _build_where_clause(
        join_alias,
        search_str,
        pk,
        org_column=org_column,
        allowed_organization_ids=ids,
        # The PostgreSQL branch is selected by deliberate vendor absence:
        # get_db_connection returns a raw psycopg connection there (no "vendor"
        # attribute). If a wrapper is ever introduced for PostgreSQL, pass vendor
        # explicitly instead of relying on this getattr.
        vendor=getattr(db_connection, "vendor", None),
    )
    query = (
        f"SELECT name FROM ({AWXQuery.LABELS.value}{where_clause}) AS _dup_subq "  # noqa: S608 AWXQuery enum value is hardcoded; where_clause uses %s placeholders
        "GROUP BY name HAVING COUNT(*) > 1"
    )
    with db_connection.cursor() as cursor:
        cursor.execute(query, params)
        return {row[0] for row in cursor.fetchall()}


def fetch_id_name(
    awx_query: AWXQuery, join_alias: str = "", error_msg: str = "", **kwargs
) -> tuple[list[dict[str, Any]], int]:
    """
    Fetch id/name pairs from the AWX database and return ``(items, total_count)``.

    ``total_count`` is the DB-level COUNT when pagination params (``limit``/``offset``) are supplied,
    or the length of the result set otherwise.  Raises the underlying exception after logging on failure.

    ``allowed_organization_ids``: ``None`` = global; empty = ``([], 0)`` (no query).
    """
    try:
        rows, total = fetch_data_from_db(awx_query, join_alias=join_alias, **kwargs)
    except Exception:
        logger.exception(error_msg)
        raise
    return format_id_name_rows(rows), total


def fetch_organizations(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """Fetch organizations from DB, returning ``(items, total_count)``."""
    return fetch_id_name(AWXQuery.ORGANIZATIONS, error_msg="Error fetching organizations from AWX database", **kwargs)


def fetch_templates(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """Fetch job templates from DB, returning ``(items, total_count)``."""
    return fetch_id_name(
        AWXQuery.TEMPLATES, join_alias="ujt.", error_msg="Error fetching job templates from AWX database", **kwargs
    )


def fetch_job_types_for_ids(db_connection, job_ids: list[int]) -> dict[int, str]:
    """Return the Controller model name for each requested unified-job ID."""
    if not job_ids:
        return {}
    try:
        with db_connection.cursor() as cursor:
            if getattr(db_connection, "vendor", None) != "microsoft":
                cursor.execute(AWXQuery.JOB_TYPES_FOR_IDS.value, [job_ids])
                return {job_id: model for job_id, model in cursor.fetchall() if model}
            result = {}
            # SQL Server limits one statement to 2,100 parameters.
            for start in range(0, len(job_ids), 2000):
                batch = job_ids[start : start + 2000]
                placeholders = ", ".join(["%s"] * len(batch))
                query = AWXQuery.JOB_TYPES_FOR_IDS_MSSQL.value.format(placeholders=placeholders)
                cursor.execute(query, batch)
                result.update({job_id: model for job_id, model in cursor.fetchall() if model})
            return result
    except Exception:
        logger.exception("Error fetching job types from AWX database")
        raise


def fetch_projects(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """Fetch projects from DB, returning ``(items, total_count)``."""
    return fetch_id_name(
        AWXQuery.PROJECTS, join_alias="ujt.", error_msg="Error fetching projects from AWX database", **kwargs
    )


def fetch_labels(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """
    Fetch labels from DB, returning ``(items, total_count)``.

    Labels are organization-scoped in AWX (unique by name + organization), so the same name can
    appear as distinct labels across organizations. Duplicate names are disambiguated by appending
    the organization name, e.g. "production (Org A)", "production (Org B)". Duplicate detection is
    computed against the full matching dataset (ignoring limit/offset) so a name split across pages
    is still disambiguated consistently.

    ``allowed_organization_ids``: ``None`` = global; empty = ``([], 0)`` (no query).
    """
    join_alias = "l."
    try:
        rows, total = fetch_data_from_db(AWXQuery.LABELS, join_alias=join_alias, **kwargs)
        duplicate_names = _fetch_duplicate_label_names(
            kwargs.get("db_connection"),
            join_alias,
            kwargs.get("search_str"),
            kwargs.get("pk"),
            allowed_organization_ids=kwargs.get("allowed_organization_ids"),
        )
    except Exception:
        logger.exception("Error fetching labels from AWX database")
        raise
    return format_label_rows(rows, duplicate_names), total


def fetch_retention_settings(**kwargs) -> tuple[list[dict[str, Any]], int]:
    """Fetch retention settings from DB, returning ``(items, total_count)``."""
    rows, total = fetch_data_from_db(
        AWXQuery.RETENTION_SETTINGS,
        join_alias="s.",
        db_connection=kwargs.get("db_connection"),
    )
    items = sorted(
        [
            {
                "job_type": row[0],
                "template_name": row[1],
                "schedule_name": row[2],
                "schedule_enabled": row[3],
                "rrule": row[4],
                "next_run": row[5],
                "retention_days": row[6],
            }
            for row in rows
        ],
        key=lambda r: (r["job_type"] or "", r["schedule_name"] or ""),
    )
    return items, total


# Report filter field -> the query that lists its filter options (id and name columns first).
FILTER_FIELD_OPTION_QUERIES: dict[str, AWXQuery] = {
    "organization": AWXQuery.ORGANIZATIONS,
    "template": AWXQuery.TEMPLATES,
    "project": AWXQuery.PROJECTS,
    "label": AWXQuery.LABELS,
}


def fetch_ids_matching_search(
    field: str,
    search_terms: list[str],
    db_connection: Any,
    allowed_organization_ids: Sequence[int] | None = None,
) -> set[int]:
    """
    Return the AWX IDs of every ``field`` option whose name matches any of the search terms.

    Uses the filter option query of the field and the same name matching as the option endpoints
    (name ILIKE '%term%', with backslash, % and _ escaped), so a search term selects exactly the
    options the user saw in the filter dropdown. All terms are resolved in one query.

    ``allowed_organization_ids``: ``None`` = global; empty = empty set (no query).
    """
    if not search_terms:
        return set()
    allowed = _normalize_allowed_organization_ids(allowed_organization_ids)
    if allowed is not None and not allowed:
        # Fail closed without querying.
        return set()
    awx_query = FILTER_FIELD_OPTION_QUERIES[field]
    if getattr(db_connection, "vendor", None) == "microsoft":
        # Scope the option query like the PostgreSQL branch below, but with SQL Server's
        # one-placeholder-per-ID form (scope lists stay small; search terms are batched).
        scope_clause = ""
        scope_params: list[Any] = []
        if allowed is not None:
            placeholders = ", ".join(["%s"] * len(allowed))
            scope_clause = f" WHERE {_ORG_SCOPE_COLUMNS[awx_query]} IN ({placeholders})"
            scope_params.extend(allowed)
        result = set()
        for start in range(0, len(search_terms), 500):
            batch = search_terms[start : start + 500]
            clauses = " OR ".join(["LOWER(_options.name) LIKE LOWER(%s) ESCAPE '\\'"] * len(batch))
            query = f"SELECT _options.id FROM ({awx_query.value}{scope_clause}) AS _options WHERE {clauses}"  # noqa: S608 hardcoded query and placeholders
            patterns = [_sql_server_contains_pattern(term) for term in batch]
            _, rows = _execute_db_query(db_connection, query, [*scope_params, *patterns])
            result.update(row[0] for row in rows)
        return result
    # ILIKE ANY takes no ESCAPE clause; Postgres' default LIKE escape character is the backslash, the
    # same one the option endpoints set explicitly (ESCAPE E'\\'), so each pattern matches identically.
    patterns = [_ilike_contains_pattern(term) for term in search_terms]
    base_query = awx_query.value
    scope_params: list[Any] = []
    if allowed is not None:
        base_query += f" WHERE {_ORG_SCOPE_COLUMNS[awx_query]} = ANY(%s)"
        scope_params.append(list(allowed))
    query = f"SELECT _options.id FROM ({base_query}) AS _options WHERE _options.name ILIKE ANY(%s)"  # noqa: S608 awx_query is an AWXQuery enum value (hardcoded literal); the patterns are a bound parameter
    _, rows = _execute_db_query(db_connection, query, [*scope_params, patterns])
    return {row[0] for row in rows}
