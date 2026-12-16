"""Integration tests for read scope enforcement in the report read pipeline.

All read routes are exercised through real (unpatched) permission enforcement.
"""

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import DABPermission, RoleDefinition
from ansible_base.resource_registry.models import Resource
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from rest_framework.test import APIClient

from apps.core.models import Organization
from apps.dashboard_reports.models import JobData, JobStatusChoices, SubscriptionCost, TemplateMetadata
from apps.dashboard_reports.read_scope import ReadScope, ReadScopeKind, resolve_read_scope

User = get_user_model()

BASE_JOB_KWARGS = {
    "template_id": 1,
    "template_name": "Scope Template",
    "job_type": "job",
    "launch_type": "manual",
    "status": JobStatusChoices.SUCCESSFUL,
}


@pytest.fixture(autouse=True)
def managed_roles(db):
    permission_registry.create_managed_roles(apps)


@pytest.fixture
def org_a(db):
    return Organization.objects.create(name="ReadScope Report Org A")


@pytest.fixture
def org_b(db):
    return Organization.objects.create(name="ReadScope Report Org B")


@pytest.fixture
def template_metadata(db):
    return TemplateMetadata.objects.create(
        template_id=1,
        template_name="Scope Template",
        time_taken_manually_execute_minutes=30,
        time_taken_create_automation_minutes=10,
    )


def org_resource(org):
    return Resource.objects.get(content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk))


def make_job(job_id, organization_id, organization_ansible_id, elapsed, hosts, template_metadata):
    now = datetime.now(UTC)
    return JobData.objects.create(
        job_id=job_id,
        template_metadata=template_metadata,
        organization_id=organization_id,
        organization_ansible_id=organization_ansible_id,
        started=now - timedelta(hours=2),
        finished=now - timedelta(hours=1),
        elapsed=Decimal(elapsed),
        num_hosts=hosts,
        **BASE_JOB_KWARGS,
    )


@pytest.fixture
def seed_jobs(org_a, org_b, template_metadata):
    org_a_uuid = org_resource(org_a).ansible_id
    org_b_uuid = org_resource(org_b).ansible_id
    make_job(101, org_a.id, org_a_uuid, 100, 3, template_metadata)
    make_job(102, org_b.id, org_b_uuid, 400, 7, template_metadata)
    make_job(103, None, None, 500, 11, template_metadata)


@pytest.fixture
def org_user(org_a):
    user = User.objects.create_user(
        username="readscope-report-org-user",
        email="readscope-report-org-user@example.com",
        password="pw",  # noqa: S106
    )
    RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org_a)
    return user


@pytest.fixture
def unassigned_user(db):
    return User.objects.create_user(
        username="readscope-report-unassigned",
        email="readscope-report-unassigned@example.com",
        password="pw",  # noqa: S106
    )


def make_custom_role(codenames):
    ct = permission_registry.content_type_model.objects.get_for_model(Organization)
    name = f"ReadScope Report Custom {uuid.uuid4().hex[:8]}"
    rd = RoleDefinition.objects.create(name=name, content_type=ct, managed=False)
    rd.permissions.add(*DABPermission.objects.filter(content_type=ct, codename__in=codenames))
    return rd


@pytest.fixture
def org_viewer_user(org_a):
    user = User.objects.create_user(
        username="readscope-report-org-viewer",
        email="readscope-report-org-viewer@example.com",
        password="pw",  # noqa: S106
    )
    make_custom_role(["view_automation_dashboard"]).give_permission(user, org_a)
    return user


@pytest.fixture
def org_editor_user(org_a):
    user = User.objects.create_user(
        username="readscope-report-org-editor",
        email="readscope-report-org-editor@example.com",
        password="pw",  # noqa: S106
    )
    make_custom_role(["change_automation_dashboard"]).give_permission(user, org_a)
    return user


@pytest.fixture
def auditor_user(db):
    user = User.objects.create_user(
        username="readscope-report-auditor",
        email="readscope-report-auditor@example.com",
        password="pw",  # noqa: S106
    )
    RoleDefinition.objects.get(name="Platform Auditor").give_global_permission(user)
    return user


def standalone_client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.fixture
def org_viewer_client(org_viewer_user):
    return standalone_client(org_viewer_user)


@pytest.fixture
def org_editor_client(org_editor_user):
    return standalone_client(org_editor_user)


@pytest.fixture
def org_admin_client(org_user):
    return standalone_client(org_user)


@pytest.fixture
def auditor_client(auditor_user):
    return standalone_client(auditor_user)


@pytest.fixture
def no_roles_client(unassigned_user):
    return standalone_client(unassigned_user)


def list_rows(response):
    assert response.status_code == 200
    return response.json()


def report_params(**extra):
    params = {"period": "last_30_days", "tz": "UTC"}
    params.update(extra)
    return params


def call_read(route, client, get_url, post_url, **extra):
    params = report_params(**extra)
    if route == "get":
        return client.get(get_url, params)
    return client.post(post_url, params, format="json")


@pytest.mark.integration
@pytest.mark.django_db
class TestReportListScope:
    get_url = reverse("v1:report-list")
    post_url = reverse("v1:report-query")

    def call(self, route, client, **extra):
        return call_read(route, client, self.get_url, self.post_url, **extra)

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("global_client_fixture", ["admin_client", "auditor_client"])
    def test_global_unchanged(self, request, global_client_fixture, seed_jobs, route):
        client = request.getfixturevalue(global_client_fixture)
        data = list_rows(self.call(route, client))
        assert data["count"] == 1
        row = data["results"][0]
        assert row["runs"] == 3
        assert Decimal(row["elapsed"]) == Decimal("1000.00")
        assert row["successful_runs"] == 3

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_viewer_client", "org_editor_client"])
    def test_org_scope_limits_to_org_rows(self, request, client_fixture, route, seed_jobs):
        # Scoped users see only org A rows; the NULL-org job (103) is excluded.
        client = request.getfixturevalue(client_fixture)
        data = list_rows(self.call(route, client))
        assert data["count"] == 1
        row = data["results"][0]
        assert row["runs"] == 1
        assert Decimal(row["elapsed"]) == Decimal("100.00")

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_viewer_client", "org_editor_client"])
    def test_org_scope_ignores_other_org_filter_target(self, request, client_fixture, route, org_b, seed_jobs):
        # Filters may narrow scope, never widen it: org A user asking for org B gets nothing.
        client = request.getfixturevalue(client_fixture)
        data = list_rows(self.call(route, client, organization=[org_b.id]))
        assert data["count"] == 0
        data = list_rows(self.call(route, client, or__organization=[org_b.id]))
        assert data["count"] == 0

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_viewer_client", "org_editor_client"])
    def test_org_scope_intersection_with_matching_filter(self, request, client_fixture, route, org_a, seed_jobs):
        client = request.getfixturevalue(client_fixture)
        data = list_rows(self.call(route, client, organization=[org_a.id]))
        assert data["count"] == 1
        assert data["results"][0]["runs"] == 1

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_viewer_client", "org_editor_client"])
    def test_org_scope_mixed_filter_keeps_only_allowed_org(
        self, request, client_fixture, route, org_a, org_b, seed_jobs
    ):
        client = request.getfixturevalue(client_fixture)
        data = list_rows(self.call(route, client, organization=[org_a.id, org_b.id]))
        assert data["count"] == 1
        assert data["results"][0]["runs"] == 1

    @pytest.mark.parametrize("route", ["get", "post"])
    def test_unassigned_user_forbidden(self, no_roles_client, seed_jobs, route):
        assert self.call(route, no_roles_client).status_code == 403


@pytest.mark.integration
@pytest.mark.django_db
class TestReportDetailsScope:
    get_url = reverse("v1:report-details")
    post_url = reverse("v1:report-details-query")

    def call(self, route, client, **extra):
        return call_read(route, client, self.get_url, self.post_url, **extra)

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("global_client_fixture", ["admin_client", "auditor_client"])
    def test_global_unchanged(self, request, global_client_fixture, seed_jobs, route):
        client = request.getfixturevalue(global_client_fixture)
        data = list_rows(self.call(route, client))
        assert data["total_number_of_job_runs"] == 3
        assert data["total_number_of_successful_jobs"] == 3
        assert data["total_number_of_host_job_runs"] == 21
        assert data["total_hours_of_automation"] == pytest.approx(round(1000 / 3600, 2), abs=0.01)

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_viewer_client", "org_editor_client"])
    def test_org_scope_totals(self, request, client_fixture, route, seed_jobs):
        # Scoped users see only org A (job 101); the NULL-org job (103) is excluded.
        client = request.getfixturevalue(client_fixture)
        data = list_rows(self.call(route, client))
        assert data["total_number_of_job_runs"] == 1
        assert data["total_number_of_successful_jobs"] == 1
        assert data["total_number_of_host_job_runs"] == 3
        assert data["total_hours_of_automation"] == pytest.approx(round(100 / 3600, 2), abs=0.01)

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_viewer_client", "org_editor_client"])
    def test_org_scope_chart_counts(self, request, client_fixture, route, seed_jobs):
        client = request.getfixturevalue(client_fixture)
        data = list_rows(self.call(route, client))
        assert sum(item["value"] for item in data["job_chart"]["items"]) == 1
        assert sum(item["value"] for item in data["host_chart"]["items"]) == 3

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_viewer_client", "org_editor_client"])
    def test_org_scope_unauthorized_filter_yields_zeros(self, request, client_fixture, route, org_b, seed_jobs):
        client = request.getfixturevalue(client_fixture)
        data = list_rows(self.call(route, client, organization=[org_b.id]))
        assert data["total_number_of_job_runs"] == 0
        assert data["total_number_of_successful_jobs"] == 0
        assert data["total_number_of_host_job_runs"] == 0
        assert data["total_hours_of_automation"] == 0
        assert sum(item["value"] for item in data["job_chart"]["items"]) == 0
        assert sum(item["value"] for item in data["host_chart"]["items"]) == 0

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_viewer_client", "org_editor_client"])
    def test_org_scope_mixed_filter_keeps_only_allowed_org(
        self, request, client_fixture, route, org_a, org_b, seed_jobs
    ):
        client = request.getfixturevalue(client_fixture)
        data = list_rows(self.call(route, client, organization=[org_a.id, org_b.id]))
        assert data["total_number_of_job_runs"] == 1
        assert data["total_number_of_host_job_runs"] == 3

    @pytest.mark.parametrize("route", ["get", "post"])
    def test_org_scope_automation_cost_excludes_other_orgs_from_denominator(
        self, org_viewer_client, admin_client, seed_jobs, route
    ):
        # Scoped denominator (org A only) ≈ global cost; global denominator would dilute 10x.
        scoped = list_rows(self.call(route, org_viewer_client))
        global_data = list_rows(self.call(route, admin_client))
        assert scoped["cost_of_automated_execution"] == pytest.approx(
            global_data["cost_of_automated_execution"], abs=0.01
        )

    @pytest.mark.parametrize("route", ["get", "post"])
    def test_org_scope_mixed_filter_cost_and_roi_match_org_a_only(
        self, org_viewer_client, org_a, org_b, seed_jobs, route
    ):
        # A+B replay by an A-only viewer must not let B's elapsed dilute the per-second rate.
        a_only = list_rows(self.call(route, org_viewer_client, organization=[org_a.id]))
        assert a_only["cost_of_automated_execution"] > 0
        assert a_only["cost_of_manual_automation"] > 0
        JobData.objects.filter(job_id=102).update(elapsed=Decimal("4000.00"))
        mixed = list_rows(self.call(route, org_viewer_client, organization=[org_a.id, org_b.id]))
        for field in (
            "cost_of_automated_execution",
            "cost_of_manual_automation",
            "total_saving",
            "total_time_saving",
        ):
            assert mixed[field] == pytest.approx(a_only[field], abs=0.01)

    @pytest.mark.parametrize("route", ["get", "post"])
    def test_unassigned_user_details_forbidden(self, no_roles_client, seed_jobs, route):
        assert self.call(route, no_roles_client).status_code == 403


@pytest.mark.integration
@pytest.mark.django_db
class TestReportGetNoWrite:
    """GET report routes must not create the default SubscriptionCost row (empty table stays empty)."""

    @pytest.mark.parametrize("get_url", [reverse("v1:report-list"), reverse("v1:report-details")])
    def test_org_viewer_get_does_not_create_subscription_cost(self, org_viewer_client, seed_jobs, get_url):
        SubscriptionCost.objects.all().delete()
        assert SubscriptionCost.objects.count() == 0
        response = org_viewer_client.get(get_url, report_params())
        assert response.status_code == 200
        assert SubscriptionCost.objects.count() == 0


@pytest.mark.integration
@pytest.mark.django_db
class TestPerSecondSubscriptionCostScope:
    def test_global_denominator_unchanged_with_explicit_global_scope(self, db, seed_jobs):
        cost = SubscriptionCost.get()
        start = datetime.now(UTC) - timedelta(days=30)
        end = datetime.now(UTC)
        assert cost.per_second_subscription_cost(start, end) == cost.per_second_subscription_cost(
            start, end, scope=ReadScope(ReadScopeKind.GLOBAL)
        )

    def test_org_denominator_uses_only_org_elapsed(self, db, org_a, org_b, org_user, seed_jobs):
        cost = SubscriptionCost.get()
        start = datetime.now(UTC) - timedelta(days=30)
        end = datetime.now(UTC)
        scope = resolve_read_scope(org_user)
        org_a_uuid = org_resource(org_a).ansible_id
        assert scope.kind is ReadScopeKind.ORGANIZATIONS
        assert scope.organization_ansible_ids == (org_a_uuid,)
        org_rate = cost.per_second_subscription_cost(start, end, scope=scope)
        global_rate = cost.per_second_subscription_cost(start, end)
        other_org_scope = ReadScope(ReadScopeKind.ORGANIZATIONS, (org_resource(org_b).ansible_id,))
        org_b_rate = cost.per_second_subscription_cost(start, end, scope=other_org_scope)
        deny_rate = cost.per_second_subscription_cost(start, end, scope=ReadScope())
        assert abs(org_rate - global_rate * 10) <= Decimal("1e-9")
        assert abs(org_b_rate - global_rate * Decimal("2.5")) <= Decimal("1e-9")
        assert deny_rate == Decimal("0")


def parse_csv(response):
    assert response.status_code == 200
    assert "text/csv" in response["Content-Type"]
    return list(csv.DictReader(io.StringIO(response.content.decode("utf-8"))))


GET_EXPORT_URL = reverse("v1:report-export")
POST_EXPORT_QUERY_URL = reverse("v1:report-export-query")


def call_export(route, client, report_type, **extra):
    params = report_params(report_type=report_type, export_format="csv", **extra)
    if route == "get":
        return client.get(GET_EXPORT_URL, params)
    return client.post(POST_EXPORT_QUERY_URL, params, format="json")


@pytest.mark.integration
@pytest.mark.django_db
class TestExportRealPermissions:
    """Real (unpatched) permission enforcement on both export routes (GET export, POST export/query)."""

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize(
        ("client_fixture", "executions", "elapsed"),
        [
            ("org_viewer_client", "1", "100"),
            ("org_admin_client", "1", "100"),
            ("auditor_client", "3", "1000"),
            ("admin_client", "3", "1000"),
        ],
    )
    def test_summary_csv_scope(self, request, seed_jobs, route, client_fixture, executions, elapsed):
        client = request.getfixturevalue(client_fixture)
        rows = parse_csv(call_export(route, client, "summary"))
        assert len(rows) == 1
        assert rows[0]["Number of job executions"] == executions
        assert Decimal(rows[0]["Running time (seconds)"]) == Decimal(elapsed)

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize(
        ("client_fixture", "executions", "hosts"),
        [
            ("org_viewer_client", 1, 3),
            ("org_admin_client", 1, 3),
            ("auditor_client", 3, 21),
            ("admin_client", 3, 21),
        ],
    )
    def test_trends_csv_scope(self, request, seed_jobs, route, client_fixture, executions, hosts):
        client = request.getfixturevalue(client_fixture)
        rows = parse_csv(call_export(route, client, "trends"))
        assert sum(int(row["Number of Job Executions"]) for row in rows) == executions
        assert sum(int(row["Total Hosts"]) for row in rows) == hosts

    @pytest.mark.parametrize("route", ["get", "post"])
    def test_org_viewer_roi_csv_org_scoped_and_no_subscription_cost_write(
        self, org_viewer_client, org_viewer_user, template_metadata, seed_jobs, route
    ):
        # Empty SubscriptionCost table: the export must not create the default row.
        SubscriptionCost.objects.all().delete()
        assert SubscriptionCost.objects.count() == 0
        cost = SubscriptionCost.get_or_default()
        start = datetime.now(UTC) - timedelta(days=30)
        end = datetime.now(UTC)
        rate = cost.per_second_subscription_cost(start, end, scope=resolve_read_scope(org_viewer_user))
        create_cost = Decimal(template_metadata.time_taken_create_automation_minutes) * cost.cost_employee_per_minute
        expected = create_cost + Decimal("100") * rate
        rows = parse_csv(call_export(route, org_viewer_client, "roi"))
        assert len(rows) == 1
        org_cost = Decimal(rows[0]["Automation Cost"].replace("$", "").replace(",", ""))
        assert org_cost == pytest.approx(expected, abs=Decimal("0.01"))
        assert SubscriptionCost.objects.count() == 0

    @pytest.mark.parametrize("route", ["get", "post"])
    def test_org_viewer_roi_csv_mixed_filter_matches_org_a_only(
        self, org_viewer_client, org_a, org_b, seed_jobs, route
    ):
        mixed_rows = parse_csv(call_export(route, org_viewer_client, "roi", organization=[org_a.id, org_b.id]))
        a_only_rows = parse_csv(call_export(route, org_viewer_client, "roi", organization=[org_a.id]))
        assert len(mixed_rows) == len(a_only_rows) == 1
        assert mixed_rows == a_only_rows

    # Summary/trends scope and org-viewer ROI are covered by the dedicated scope tests above;
    # this checks the ROI CSV shape for the non-viewer roles on both routes.
    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("client_fixture", ["org_admin_client", "auditor_client", "admin_client"])
    def test_export_allowed(self, request, seed_jobs, route, client_fixture):
        client = request.getfixturevalue(client_fixture)
        rows = parse_csv(call_export(route, client, "roi"))
        assert len(rows) == 1
        assert "Automation Cost" in rows[0]

    @pytest.mark.parametrize("route", ["get", "post"])
    @pytest.mark.parametrize("report_type", ["summary", "roi", "trends"])
    def test_unassigned_export_forbidden(self, no_roles_client, seed_jobs, route, report_type):
        assert call_export(route, no_roles_client, report_type).status_code == 403

    @pytest.mark.parametrize(("which", "expected_rows"), [("org_a", 1), ("org_b", 0), ("mixed", 1)])
    def test_post_export_query_organization_filter_list(
        self, org_viewer_client, org_a, org_b, seed_jobs, which, expected_rows
    ):
        # POST body carries the org filter as a serializer list; scope still intersects it (mixed = org A + org B).
        org_ids = {"org_a": [org_a.id], "org_b": [org_b.id], "mixed": [org_a.id, org_b.id]}[which]
        rows = parse_csv(call_export("post", org_viewer_client, "summary", organization=org_ids))
        assert len(rows) == expected_rows
