"""Large OR selections must fit SQL Server's parameter limit."""

import json
from types import SimpleNamespace

import pytest
from django.db.utils import ConnectionHandler

from apps.dashboard_reports.filters import ReportParams, apply_or_filters
from apps.dashboard_reports.models import JobData


@pytest.mark.unit
def test_large_or_selections_are_bound_in_arrays_for_sql_server():
    ids = list(range(5000))
    request = SimpleNamespace(report_params=ReportParams({"or__organization": ids, "or__project": [9]}))
    queryset = apply_or_filters(request, JobData.objects.all()).values_list("job_id", flat=True)
    connection = ConnectionHandler({"default": {"ENGINE": "ansible_base.backends.mssql"}})["default"]
    connection.__dict__["sql_server_version"] = 2022

    sql, params = queryset.query.get_compiler(connection=connection).as_sql()

    assert sql.count("OPENJSON(%s)") == 2
    assert len(params) == 2
    assert sorted(map(json.loads, params), key=len) == [[9], ids]
