"""Equivalence checks for the consolidated PostgreSQL chart query.

The production code under test lives in
``apps.dashboard_reports.viewsets.dashboard_report``.  These tests compare the
single grouped-query implementation against an independent copy of the original
``generate_series`` implementation, including exact result equality and the
query count each path issues.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.db import connection, models
from django.db.models import Subquery, Value
from django.db.models.functions import Coalesce
from django.test.utils import CaptureQueriesContext
from django_generate_series.models import generate_series
from rest_framework.test import APIRequestFactory

from apps.dashboard_reports.models import JobData, JobStatusChoices, TemplateMetadata
from apps.dashboard_reports.read_scope import ReadScope, ReadScopeKind
from apps.dashboard_reports.viewsets.dashboard_report import DashboardReportViewSet


def create_templates(count: int = 12) -> list[TemplateMetadata]:
    return TemplateMetadata.objects.bulk_create(
        [
            TemplateMetadata(
                template_id=index + 1,
                template_name=f"Template {index + 1}",
                time_taken_manually_execute_minutes=30 + (index % 5) * 15,
                time_taken_create_automation_minutes=5 + (index % 4) * 5,
            )
            for index in range(count)
        ]
    )


def make_view(
    *,
    start: datetime,
    end: datetime,
    params: dict | None = None,
) -> DashboardReportViewSet:
    view = DashboardReportViewSet()
    request = APIRequestFactory().get("/", params or {})
    request._read_scope = ReadScope(ReadScopeKind.GLOBAL)
    view.request = request
    view.kwargs = {"start_date": start, "end_date": end}
    return view


def original_postgres_chart_data(view: DashboardReportViewSet) -> dict:
    """In-test copy of the pre-optimization PostgreSQL chart implementation."""
    start_date, end_date, kind = view._get_date_range_and_kind()
    if not start_date or not end_date or not kind:
        return {"host_chart": {"kind": "", "items": []}, "job_chart": {"kind": "", "items": []}}

    job_chart_qs, host_chart_qs = view._prepare_chart_querysets(kind)
    date_sequence_queryset = generate_series(
        start=start_date, stop=end_date, step=f"1 {kind}s", span=5, output_field=models.DateTimeField
    ).annotate(
        runs=Coalesce(Subquery(job_chart_qs), Value(0)),
        hosts=Coalesce(Subquery(host_chart_qs), Value(0)),
    )
    result = view._format_chart_result(date_sequence_queryset)
    result["host_chart"]["kind"] = kind
    result["job_chart"]["kind"] = kind
    return result


CHART_CASES = [
    (
        "hour",
        datetime(2025, 3, 9, 1, 20, tzinfo=UTC),
        datetime(2025, 3, 9, 5, 10, tzinfo=UTC),
    ),
    (
        "day",
        datetime(2025, 2, 28, 12, 0, tzinfo=UTC),
        datetime(2025, 3, 2, 12, 0, tzinfo=UTC),
    ),
    (
        "month",
        datetime(2024, 12, 15, 8, 0, tzinfo=UTC),
        datetime(2025, 3, 20, 8, 0, tzinfo=UTC),
    ),
    (
        "year",
        datetime(2023, 12, 15, 8, 0, tzinfo=UTC),
        datetime(2025, 3, 20, 8, 0, tzinfo=UTC),
    ),
]


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("kind,start,end", CHART_CASES, ids=[case[0] for case in CHART_CASES])
def test_postgres_chart_matches_original_exactly(kind, start, end):
    templates = create_templates(4)
    offsets = [timedelta(0), (end - start) / 3, (end - start) / 2, end - start - timedelta(minutes=1), end - start]
    jobs = []
    for index, offset in enumerate(offsets):
        finished = start + offset
        jobs.append(
            JobData(
                job_id=200_000 + index,
                template_name=templates[index % len(templates)].template_name,
                template_id=templates[index % len(templates)].template_id,
                status=JobStatusChoices.SUCCESSFUL if index % 2 == 0 else JobStatusChoices.FAILED,
                started=finished - timedelta(minutes=5),
                finished=finished,
                elapsed=Decimal("12.500"),
                num_hosts=index + 1,
                job_type="job",
                template_metadata=templates[index % len(templates)],
            )
        )
    # A row outside the requested range and a null-finished row must both be ignored.
    jobs.append(
        JobData(
            job_id=200_100,
            template_name=templates[0].template_name,
            template_id=templates[0].template_id,
            status=JobStatusChoices.SUCCESSFUL,
            started=end + timedelta(days=2),
            finished=end + timedelta(days=2),
            elapsed=Decimal("1.000"),
            num_hosts=99,
            job_type="job",
            template_metadata=templates[0],
        )
    )
    jobs.append(
        JobData(
            job_id=200_101,
            template_name=templates[0].template_name,
            template_id=templates[0].template_id,
            status=JobStatusChoices.SUCCESSFUL,
            started=None,
            finished=None,
            elapsed=Decimal("1.000"),
            num_hosts=99,
            job_type="job",
            template_metadata=templates[0],
        )
    )
    JobData.objects.bulk_create(jobs)

    view = make_view(start=start, end=end)
    with CaptureQueriesContext(connection) as expected_queries:
        expected = original_postgres_chart_data(view)
    with CaptureQueriesContext(connection) as actual_queries:
        actual = view.get_chart_data()

    assert actual == expected
    assert len(actual_queries) == len(expected_queries) == 1
    assert actual["job_chart"]["kind"] == kind
    assert actual["host_chart"]["kind"] == kind

    # Every label from start through the inclusive final bucket must be present.
    snapped_start, snapped_end, _ = view._get_date_range_and_kind()
    step = {"hour": timedelta(hours=1), "day": timedelta(days=1)}.get(kind)
    labels = [item["label"] for item in actual["job_chart"]["items"]]
    assert labels[0] == snapped_start
    assert labels[-1] == snapped_end
    assert labels == sorted(labels)
    assert len(labels) == len(set(labels))
    if step:
        assert labels[-1] - labels[-2] == step


@pytest.mark.unit
@pytest.mark.django_db
def test_postgres_chart_empty_result_matches_original_with_one_query():
    start = datetime(2025, 2, 28, 12, 0, tzinfo=UTC)
    end = datetime(2025, 3, 2, 12, 0, tzinfo=UTC)
    view = make_view(start=start, end=end)

    with CaptureQueriesContext(connection) as expected_queries:
        expected = original_postgres_chart_data(view)
    with CaptureQueriesContext(connection) as actual_queries:
        actual = view.get_chart_data()

    assert actual == expected
    assert len(actual_queries) == len(expected_queries) == 1
    assert actual["job_chart"]["kind"] == actual["host_chart"]["kind"] == "day"
    assert {item["value"] for item in actual["job_chart"]["items"]} == {0}
    assert {item["value"] for item in actual["host_chart"]["items"]} == {0}


@pytest.mark.unit
@pytest.mark.django_db
def test_postgres_chart_inverted_range_matches_original_error():
    start = datetime(2025, 3, 10, 12, 0, tzinfo=UTC)
    end = datetime(2025, 3, 1, 12, 0, tzinfo=UTC)
    view = make_view(start=start, end=end)

    with pytest.raises(ValueError) as expected_error:
        original_postgres_chart_data(view)
    with pytest.raises(ValueError) as actual_error:
        view.get_chart_data()

    message = "Start value must be smaller or equal to stop value"
    assert str(expected_error.value) == message
    assert str(actual_error.value) == message
