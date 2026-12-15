"""Integration tests for read scope enforcement in the report read pipeline.

Existing classes patch permission_classes out; TestExportRealPermissions exercises the real permission classes.
"""

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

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
from apps.dashboard_reports.viewsets.dashboard_report import DashboardReportViewSet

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
def org_admin_client(org_user):
    return standalone_client(org_user)


@pytest.fixture
def auditor_client(auditor_user):
    return standalone_client(auditor_user)


@pytest.fixture
def no_roles_client(unassigned_user):
    return standalone_client(unassigned_user)


@pytest.fixture
def org_client(org_user):
    """Org user client, permission_classes patched out; private client to avoid fixture ordering."""
    client = APIClient()
    client.force_authenticate(user=org_user)
    with patch.object(DashboardReportViewSet, "permission_classes", []):
        yield client


@pytest.fixture
def unassigned_client(unassigned_user):
    """Authenticated user with no roles: reaches the view, scope denies everything."""
    client = APIClient()
    client.force_authenticate(user=unassigned_user)
    with patch.object(DashboardReportViewSet, "permission_classes", []):
        yield client


def list_rows(response):
    assert response.status_code == 200
    return response.json()


def report_params(**extra):
    params = {"period": "last_30_days", "tz": "UTC"}
    params.update(extra)
    return params


@pytest.mark.integration
@pytest.mark.django_db
class TestReportListScope:
    url = reverse("v1:report-list")

    def test_global_unchanged(self, admin_client, seed_jobs):
        data = list_rows(admin_client.get(self.url, report_params()))
        assert data["count"] == 1
        row = data["results"][0]
        assert row["runs"] == 3
        assert Decimal(row["elapsed"]) == Decimal("1000.00")
        assert row["successful_runs"] == 3

    def test_org_scope_limits_to_org_rows(self, org_client, seed_jobs):
        data = list_rows(org_client.get(self.url, report_params()))
        assert data["count"] == 1
        row = data["results"][0]
        assert row["runs"] == 1
        assert Decimal(row["elapsed"]) == Decimal("100.00")

    def test_org_scope_ignores_other_org_filter_target(self, org_client, org_b, seed_jobs):
        # Filters may narrow scope, never widen it: org A user asking for org B gets nothing.
        data = list_rows(org_client.get(self.url, report_params(organization=org_b.id)))
        assert data["count"] == 0
        data = list_rows(org_client.get(self.url, report_params(or__organization=org_b.id)))
        assert data["count"] == 0

    def test_org_scope_intersection_with_matching_filter(self, org_client, org_a, seed_jobs):
        data = list_rows(org_client.get(self.url, report_params(organization=org_a.id)))
        assert data["count"] == 1
        assert data["results"][0]["runs"] == 1

    def test_unassigned_user_gets_no_rows(self, unassigned_client, seed_jobs):
        data = list_rows(unassigned_client.get(self.url, report_params()))
        assert data["count"] == 0
        assert data["results"] == []


@pytest.mark.integration
@pytest.mark.django_db
class TestReportDetailsScope:
    url = reverse("v1:report-details")

    def test_global_unchanged(self, admin_client, seed_jobs):
        data = list_rows(admin_client.get(self.url, report_params()))
        assert data["total_number_of_job_runs"] == 3
        assert data["total_number_of_successful_jobs"] == 3
        assert data["total_number_of_host_job_runs"] == 21
        assert data["total_hours_of_automation"] == pytest.approx(round(1000 / 3600, 2), abs=0.01)

    def test_org_scope_totals(self, org_client, seed_jobs):
        data = list_rows(org_client.get(self.url, report_params()))
        assert data["total_number_of_job_runs"] == 1
        assert data["total_number_of_successful_jobs"] == 1
        assert data["total_number_of_host_job_runs"] == 3
        assert data["total_hours_of_automation"] == pytest.approx(round(100 / 3600, 2), abs=0.01)

    def test_org_scope_automation_cost_excludes_other_orgs_from_denominator(self, org_client, admin_client, seed_jobs):
        # Scoped denominator (org A only) ≈ global cost; global denominator would dilute 10x.
        scoped = list_rows(org_client.get(self.url, report_params()))
        global_data = list_rows(admin_client.get(self.url, report_params()))
        assert scoped["cost_of_automated_execution"] == pytest.approx(
            global_data["cost_of_automated_execution"], abs=0.01
        )

    def test_unassigned_user_details_are_zero(self, unassigned_client, seed_jobs):
        data = list_rows(unassigned_client.get(self.url, report_params()))
        assert data["total_number_of_job_runs"] == 0
        assert data["total_number_of_host_job_runs"] == 0
        assert data["cost_of_automated_execution"] == 0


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
