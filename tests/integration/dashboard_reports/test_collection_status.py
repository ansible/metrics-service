"""Integration tests for the dashboard collection status endpoint
GET/POST /api/v1/dashboard_reports/collection_status/."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import DABPermission, RoleDefinition
from ansible_base.resource_registry.models import Resource
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.models import Organization
from apps.dashboard_reports.models import JobData
from apps.dynamic_settings.models import Setting
from apps.tasks.cleanup.cleanup_old_tasks import cleanup_old_tasks
from apps.tasks.models import Task, TaskExecution
from apps.tasks.tasks_system import create_system_tasks, execute_db_task
from tests.test_utils import get_test_password

User = get_user_model()

COLLECTION_STATUS_ENDPOINT = "/api/v1/dashboard_reports/collection_status/"


@pytest.mark.integration
class TestCollectionStatusEndpoint(TestCase):
    """Integration tests for the /collection_status/ endpoint (GET + POST)."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.admin = User.objects.create_superuser(
            username="collection_status_admin",
            email="collection_status_admin@example.com",
            password=get_test_password(),
        )
        self.regular_user = User.objects.create_user(
            username="collection_status_user",
            email="collection_status_user@example.com",
            password=get_test_password(),
        )

    def tearDown(self):
        Setting.objects.filter(setting_key="SHOW_LEADERBOARD").delete()
        super().tearDown()

    def test_endpoint_resolves(self):
        """The URL /api/v1/dashboard_reports/collection_status/ resolves correctly."""
        match = resolve(COLLECTION_STATUS_ENDPOINT)
        assert match is not None

    def test_get_returns_200(self):
        """Authenticated request returns HTTP 200."""
        self.client.force_authenticate(user=self.admin)
        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.status_code == 200

    def test_get_unauthenticated_returns_403(self):
        """Unauthenticated GET requests are rejected."""
        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.status_code == 403

    def test_get_default_show_leaderboard_true(self):
        """With no Setting row present, show_leaderboard defaults to True."""
        self.client.force_authenticate(user=self.admin)
        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.json()["show_leaderboard"] is True

    def test_post_as_admin_sets_flag_true(self):
        """Admin POST with show_leaderboard=True persists a Setting row and is reflected in GET."""
        self.client.force_authenticate(user=self.admin)

        post_response = self.client.post(COLLECTION_STATUS_ENDPOINT, {"show_leaderboard": True}, format="json")
        assert post_response.status_code == 200
        assert post_response.json() == {"show_leaderboard": True}

        setting = Setting.objects.get(setting_key="SHOW_LEADERBOARD")
        assert json.loads(setting.current_value) is True
        assert setting.last_modified_by == self.admin

        get_response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert get_response.json()["show_leaderboard"] is True

    def test_post_as_admin_sets_flag_false(self):
        """Admin POST with show_leaderboard=False persists a Setting row and is reflected in GET."""
        self.client.force_authenticate(user=self.admin)
        Setting.objects.create(
            setting_key="SHOW_LEADERBOARD", current_value=json.dumps(True), last_modified_by=self.admin
        )

        post_response = self.client.post(COLLECTION_STATUS_ENDPOINT, {"show_leaderboard": False}, format="json")
        assert post_response.status_code == 200
        assert post_response.json() == {"show_leaderboard": False}

        setting = Setting.objects.get(setting_key="SHOW_LEADERBOARD")
        assert json.loads(setting.current_value) is False

        get_response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert get_response.json()["show_leaderboard"] is False

    def test_post_updates_existing_row_not_duplicated(self):
        """A second POST updates the same Setting row instead of creating a new one."""
        self.client.force_authenticate(user=self.admin)

        self.client.post(COLLECTION_STATUS_ENDPOINT, {"show_leaderboard": True}, format="json")
        self.client.post(COLLECTION_STATUS_ENDPOINT, {"show_leaderboard": False}, format="json")

        assert Setting.objects.filter(setting_key="SHOW_LEADERBOARD").count() == 1
        setting = Setting.objects.get(setting_key="SHOW_LEADERBOARD")
        assert json.loads(setting.current_value) is False

    def test_post_as_regular_user_forbidden(self):
        """Non-admin/auditor users cannot toggle show_leaderboard."""
        self.client.force_authenticate(user=self.regular_user)
        response = self.client.post(COLLECTION_STATUS_ENDPOINT, {"show_leaderboard": True}, format="json")
        assert response.status_code == 403
        assert not Setting.objects.filter(setting_key="SHOW_LEADERBOARD").exists()

    def test_post_unauthenticated_forbidden(self):
        """Unauthenticated POST requests are rejected."""
        response = self.client.post(COLLECTION_STATUS_ENDPOINT, {"show_leaderboard": True}, format="json")
        assert response.status_code == 403
        assert not Setting.objects.filter(setting_key="SHOW_LEADERBOARD").exists()

    def test_post_non_boolean_value_returns_400(self):
        """A non-boolean show_leaderboard value is rejected with 400."""
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(COLLECTION_STATUS_ENDPOINT, {"show_leaderboard": "yes"}, format="json")
        assert response.status_code == 400
        assert not Setting.objects.filter(setting_key="SHOW_LEADERBOARD").exists()


@pytest.mark.integration
class TestCollectionStatusLastSync(TestCase):
    """Integration tests for last_sync: no sync -> trigger sync -> completed execution reflected."""

    def setUp(self):
        """Enable DASHBOARD_COLLECTION and authenticate as a superuser."""
        super().setUp()
        # last_sync is only computed when DASHBOARD_COLLECTION is enabled; set it explicitly
        # rather than relying on the ambient default, which isn't guaranteed across environments.
        Setting.objects.update_or_create(setting_key="DASHBOARD_COLLECTION", defaults={"current_value": "true"})
        self.client = APIClient()
        self.admin = User.objects.create_superuser(
            username="last_sync_admin",
            email="last_sync_admin@example.com",
            password=get_test_password(),
        )
        self.client.force_authenticate(user=self.admin)

    def _create_completed_sync_execution(self, completed_at, function_name="sync_dashboard_job_records"):
        """Create a Task + a completed TaskExecution for the given dashboard sync function."""
        task = Task.objects.create(
            name=f"{function_name}_{completed_at.isoformat()}_0",
            function_name=function_name,
        )
        execution = TaskExecution.objects.create(task=task, status="completed")
        execution.completed_at = completed_at
        execution.save()
        return execution

    def test_no_sync_yet_before_any_completed_execution(self):
        """With no TaskExecution rows at all, last_sync is 'None'."""
        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.status_code == 200
        assert response.json()["last_sync"] is None

    def test_last_sync_reflects_completed_execution_after_it_finishes(self):
        """Simulates: check status (no sync yet) -> a sync_dashboard_job_records task runs and
        completes -> check status again -> last_sync now matches that execution's completed_at."""
        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.json()["last_sync"] is None

        completed_at = datetime(2026, 9, 29, 11, 3, 6, tzinfo=UTC)
        self._create_completed_sync_execution(completed_at)

        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.status_code == 200
        returned = datetime.fromisoformat(response.json()["last_sync"].replace("Z", "+00:00"))
        assert returned == completed_at

    def _create_completed_initial_collection(self, completed_at):
        """Create the initial_dashboard_collection system task as it looks after a successful run."""
        task = Task.objects.create(
            name="initial_dashboard_collection",
            function_name="collect_dashboard_reports_initial_data",
            is_system_task=True,
            cron_expression=None,
            status="completed",
        )
        Task.objects.filter(pk=task.pk).update(completed_at=completed_at)
        return task

    def _get_last_sync(self):
        """GET the collection status and return (body, parsed last_sync)."""
        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.status_code == 200
        body = response.json()
        last_sync = body["last_sync"]
        return body, datetime.fromisoformat(last_sync.replace("Z", "+00:00")) if last_sync else None

    def test_last_sync_reflects_initial_collection_when_no_hourly_sync(self):
        """With only a completed initial collection, last_sync is the initial task's completed_at."""
        completed_at = datetime(2026, 9, 29, 10, 0, 0, tzinfo=UTC)
        self._create_completed_initial_collection(completed_at)

        _, last_sync = self._get_last_sync()
        assert last_sync == completed_at

    def test_last_sync_prefers_later_hourly_sync_over_initial_collection(self):
        """When both have completed and the hourly sync finished after the initial collection,
        last_sync is the sync_dashboard_job_records completed_at."""
        sync_completed_at = datetime(2026, 9, 29, 11, 3, 6, tzinfo=UTC)
        self._create_completed_initial_collection(datetime(2026, 9, 29, 10, 0, 0, tzinfo=UTC))
        self._create_completed_sync_execution(sync_completed_at)

        _, last_sync = self._get_last_sync()
        assert last_sync == sync_completed_at

    def test_last_sync_survives_init_system_tasks_after_zero_job_initial_collection(self):
        """Regression: a successful initial collection that writes zero jobs, followed by init-system-tasks
        (which deletes and recreates system tasks, cascading their executions), still reports its
        completion time as last_sync when hourly collection is disabled."""
        Setting.objects.update_or_create(setting_key="METRICS_COLLECTION", defaults={"current_value": "false"})
        create_system_tasks()
        initial_task = Task.objects.get(name="initial_dashboard_collection", is_system_task=True)

        # run_with_lock closes DB connections, which would break the test transaction; run the function directly.
        with (
            patch(
                "apps.tasks.tasks_system.run_with_lock",
                side_effect=lambda _lock_key, _task_name, func, **kwargs: func(**kwargs),
            ),
            patch(
                "apps.dashboard_reports.tasks._collect_data",
                return_value={"error": False, "data": {"job_count": 0}},
            ),
        ):
            execute_db_task(task_id=initial_task.id)

        initial_task.refresh_from_db()
        assert initial_task.status == "completed"
        assert initial_task.completed_at is not None
        assert not JobData.objects.exists()

        create_system_tasks()

        assert not TaskExecution.objects.filter(task__function_name="collect_dashboard_reports_initial_data").exists()
        body, last_sync = self._get_last_sync()
        assert body["initial_collection_status"] == "completed"
        assert last_sync == initial_task.completed_at

    def test_last_sync_survives_cleanup_old_tasks(self):
        """Regression: the daily cleanup_old_tasks (5 days) must not delete the completed initial collection,
        so last_sync keeps its completion time when hourly collection is disabled."""
        Setting.objects.update_or_create(setting_key="METRICS_COLLECTION", defaults={"current_value": "false"})
        completed_at = timezone.now() - timedelta(days=6)
        initial_task = self._create_completed_initial_collection(completed_at)
        JobData.objects.create(
            job_id=1001,
            template_name="Test Template",
            status="successful",
            started=datetime(2025, 3, 1, 10, 0, 0, tzinfo=UTC),
            finished=datetime(2025, 3, 1, 10, 8, 20, tzinfo=UTC),
            elapsed=500,
        )

        cleanup_old_tasks(days_old=5)

        assert Task.objects.filter(pk=initial_task.pk).exists()
        body, last_sync = self._get_last_sync()
        assert body["initial_collection_status"] == "completed"
        assert last_sync == completed_at

    def test_last_sync_ignores_running_or_pending_executions(self):
        """A running/pending TaskExecution for the same task must not surface as last_sync."""
        task = Task.objects.create(name="sync_dashboard_jobs_pending_0", function_name="sync_dashboard_job_records")
        TaskExecution.objects.create(task=task, status="running")
        TaskExecution.objects.create(task=task, status="pending")

        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.json()["last_sync"] is None

    def test_failed_execution_does_not_overwrite_last_known_good_sync(self):
        """A later failed execution must not overwrite the last successful sync timestamp."""
        success_completed_at = datetime(2026, 9, 29, 11, 3, 6, tzinfo=UTC)
        self._create_completed_sync_execution(success_completed_at)

        failed_task = Task.objects.create(
            name="sync_dashboard_jobs_failed_0", function_name="sync_dashboard_job_records"
        )
        failed = TaskExecution.objects.create(task=failed_task, status="failed")
        failed.completed_at = datetime(2026, 9, 29, 12, 0, 0, tzinfo=UTC)  # later than the successful run
        failed.save()

        response = self.client.get(COLLECTION_STATUS_ENDPOINT)
        assert response.status_code == 200
        returned = datetime.fromisoformat(response.json()["last_sync"].replace("Z", "+00:00"))
        assert returned == success_completed_at

    def test_post_missing_value_returns_400(self):
        """A POST body without show_leaderboard is rejected with 400."""
        self.client.force_authenticate(user=self.admin)
        response = self.client.post(COLLECTION_STATUS_ENDPOINT, {}, format="json")
        assert response.status_code == 400


AWX_ORG_A, AWX_ORG_B, AWX_ORG_C = 1, 2, 3


@pytest.fixture
def managed_roles_scope(db):
    permission_registry.create_managed_roles(apps)


@pytest.fixture
def scope_orgs(db):
    org_a = Organization.objects.create(name="Collection Scope Org A")
    org_b = Organization.objects.create(name="Collection Scope Org B")
    return org_a, org_b


def _shared_org_uuid(org):
    return Resource.objects.get(
        content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk)
    ).ansible_id


@pytest.fixture
def awx_scope_tables(db, scope_orgs):
    """TEMP copy of main_organization + the registry, binding AWX orgs 1/2 to the DAB orgs' shared UUIDs."""
    org_a, org_b = scope_orgs
    uuid_a, uuid_b = _shared_org_uuid(org_a), _shared_org_uuid(org_b)
    main_ct, _ = ContentType.objects.get_or_create(app_label="main", model="organization")
    with connection.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE IF NOT EXISTS main_organization (id integer PRIMARY KEY, name text NOT NULL)")
        cursor.execute("DELETE FROM main_organization")
        cursor.execute(
            "SELECT table_schema FROM information_schema.tables "
            "WHERE table_name = 'dab_resource_registry_resource' "
            "AND table_schema NOT IN ('pg_catalog', 'information_schema') ORDER BY 1 LIMIT 1"
        )
        schema = cursor.fetchone()[0]
        cursor.execute(
            f"CREATE TEMP TABLE IF NOT EXISTS dab_resource_registry_resource "
            f'(LIKE "{schema}".dab_resource_registry_resource INCLUDING IDENTITY INCLUDING DEFAULTS EXCLUDING CONSTRAINTS)'
        )
        cursor.execute(
            f'INSERT INTO dab_resource_registry_resource SELECT * FROM "{schema}".dab_resource_registry_resource '  # noqa: S608 schema discovered from information_schema
            "ON CONFLICT DO NOTHING"
        )
        cursor.execute(
            "DELETE FROM dab_resource_registry_resource WHERE object_id IN (%s, %s)", [str(AWX_ORG_A), str(AWX_ORG_B)]
        )
        cursor.execute(
            "INSERT INTO dab_resource_registry_resource (object_id, service_id, ansible_id, content_type_id, is_partially_migrated) "
            "VALUES (%s, %s, %s, %s, false), (%s, %s, %s, %s, false)",
            [str(AWX_ORG_A), uuid.uuid4(), uuid_a, main_ct.id, str(AWX_ORG_B), uuid.uuid4(), uuid_b, main_ct.id],
        )
        cursor.execute(
            "INSERT INTO main_organization VALUES (%s, 'AWX Org A'), (%s, 'AWX Org B'), (%s, 'AWX Org C')",
            [AWX_ORG_A, AWX_ORG_B, AWX_ORG_C],
        )
    return connection


@pytest.mark.integration
@pytest.mark.django_db
class TestCollectionStatusScope:
    """Integration tests for the scope/organizations fields, backed by real DAB grants and TEMP AWX tables."""

    def _client_for(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_org_scoped_user_sees_only_authorized_orgs_with_can_edit(
        self, managed_roles_scope, scope_orgs, awx_scope_tables
    ):
        org_a, org_b = scope_orgs
        user = User.objects.create_user(
            username="collection-scope-mixed",
            email="collection-scope-mixed@example.com",
            password=get_test_password(),
        )
        # Organization Admin on org_a (view + change); a custom view-only role on org_b.
        RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org_a)
        org_ct = permission_registry.content_type_model.objects.get_for_model(Organization)
        view_role = RoleDefinition.objects.create(
            name=f"Collection Scope View {uuid.uuid4().hex[:8]}", content_type=org_ct, managed=False
        )
        view_role.permissions.add(
            *DABPermission.objects.filter(content_type=org_ct, codename="view_automation_dashboard")
        )
        view_role.give_permission(user, org_b)

        client = self._client_for(user)
        with patch(
            "apps.dashboard_reports.viewsets.collection_status.get_db_connection",
            return_value=awx_scope_tables,
        ):
            response = client.get(COLLECTION_STATUS_ENDPOINT)

        assert response.status_code == 200
        body = response.json()
        assert body["scope"] == "organization"
        # Org C (no grant) is never listed; can_edit reflects the per-org DAB change grant.
        assert body["organizations"] == [
            {"id": AWX_ORG_A, "name": "AWX Org A", "can_edit": True},
            {"id": AWX_ORG_B, "name": "AWX Org B", "can_edit": False},
        ]

    def test_global_admin_response_reports_global_scope_and_never_connects(self, managed_roles_scope, db):
        admin = User.objects.create_superuser(
            username="collection-scope-admin",
            email="collection-scope-admin@example.com",
            password=get_test_password(),
        )
        client = self._client_for(admin)
        with patch(
            "apps.dashboard_reports.viewsets.collection_status.get_db_connection",
            side_effect=Exception("Controller must not be queried for global scope"),
        ):
            response = client.get(COLLECTION_STATUS_ENDPOINT)

        assert response.status_code == 200
        body = response.json()
        assert body["scope"] == "global"
        assert body["organizations"] == []

    def test_unassigned_user_response_reports_none_scope_and_never_connects(self, managed_roles_scope, db):
        user = User.objects.create_user(
            username="collection-scope-unassigned",
            email="collection-scope-unassigned@example.com",
            password=get_test_password(),
        )
        client = self._client_for(user)
        with patch(
            "apps.dashboard_reports.viewsets.collection_status.get_db_connection",
            side_effect=Exception("Controller must not be queried for none scope"),
        ):
            response = client.get(COLLECTION_STATUS_ENDPOINT)

        assert response.status_code == 200
        body = response.json()
        assert body["scope"] == "none"
        assert body["organizations"] == []
