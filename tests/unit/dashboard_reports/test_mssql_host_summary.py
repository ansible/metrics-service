"""Database-free tests for Controller host-summary lookups."""

import re

import pytest

from apps.dashboard_reports.tasks import _fetch_host_summaries


class SummaryConnection:
    """A read-only Controller cursor that checks SQL and returns matching rows."""

    def __init__(self, vendor, rows):
        self.vendor = vendor
        self.rows = rows
        self.calls = []
        self.current_rows = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, query, params):
        self.calls.append((query, params))
        normalized = " ".join(query.split())
        assert normalized.startswith("SELECT hs.id, hs.host_name, hs.host_id, hs.job_id FROM main_jobhostsummary hs ")
        assert normalized.endswith("ORDER BY hs.job_id")
        if self.vendor == "microsoft":
            assert re.search(r"WHERE hs\.job_id IN \((?:%s)(?:, %s)*\)", normalized)
            assert len(params) <= 2000
            assert query.count("%s") == len(params)
            ids = params
        else:
            assert "WHERE hs.job_id = ANY(%s)" in normalized
            assert len(params) == 1
            ids = params[0]
        self.current_rows = sorted((row for row in self.rows if row[3] in ids), key=lambda row: row[3])

    def __iter__(self):
        return iter(self.current_rows)


@pytest.mark.unit
def test_mssql_host_summaries_batch_large_id_lists_and_preserve_nulls():
    rows = [(1, "alpha", 10, 1), (2, None, None, 1), (3, "omega", 11, 4001), (4, "other", 12, 5000)]
    db = SummaryConnection("microsoft", rows)
    ids = list(range(1, 4002)) + [1]

    assert _fetch_host_summaries(db, ids) == {
        1: [{"id": 1, "host_id": 10, "host_name": "alpha"}, {"id": 2, "host_id": None, "host_name": None}],
        4001: [{"id": 3, "host_id": 11, "host_name": "omega"}],
    }
    assert len(db.calls) == 3
    assert all(len(params) <= 2000 for _, params in db.calls)


@pytest.mark.unit
def test_mssql_host_summary_ids_are_bound_not_interpolated():
    db = SummaryConnection("microsoft", [(1, "alpha", 10, 42)])
    hostile_id = "42); DROP TABLE main_jobhostsummary; --"

    assert _fetch_host_summaries(db, [42, hostile_id]) == {42: [{"id": 1, "host_id": 10, "host_name": "alpha"}]}
    query, params = db.calls[0]
    assert hostile_id not in query
    assert hostile_id in params


@pytest.mark.unit
@pytest.mark.parametrize("vendor", ["postgresql", None])
def test_postgres_retains_array_query_and_result_semantics(vendor):
    db = SummaryConnection(vendor, [(8, None, None, 3), (9, "host", 7, 3)])
    ids = [3, 3, 4]

    assert _fetch_host_summaries(db, ids) == {
        3: [{"id": 8, "host_id": None, "host_name": None}, {"id": 9, "host_id": 7, "host_name": "host"}]
    }
    assert len(db.calls) == 1
    assert db.calls[0][1] == [ids]


@pytest.mark.unit
@pytest.mark.parametrize("vendor", ["postgresql", "microsoft"])
def test_empty_ids_skip_controller_query(vendor):
    db = SummaryConnection(vendor, [])
    assert _fetch_host_summaries(db, []) == {}
    assert not db.calls
