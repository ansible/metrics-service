"""Unit tests for the DashboardCollectionStatusViewSet."""

import json
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import psycopg
import pytest
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import DABPermission, RoleDefinition
from ansible_base.resource_registry.models import Resource
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import OperationalError as DjangoOperationalError
from django.urls import reverse
from rest_framework.test import APIRequestFactory

from apps.core.models import Organization
from apps.dashboard_reports.read_scope import ReadScope, ReadScopeKind
from apps.dashboard_reports.urls import router
from apps.dashboard_reports.viewsets.collection_status import DashboardCollectionStatusViewSet
from apps.tasks.models import TaskExecution

User = get_user_model()

PATCH_FLAG = "apps.dashboard_reports.viewsets.collection_status.get_feature_enabled_from_db"
PATCH_TASK = "apps.dashboard_reports.viewsets.collection_status.Task"
PATCH_TASK_EXECUTION = "apps.dashboard_reports.viewsets.collection_status.TaskExecution"
PATCH_LATEST_SYNC = (
    "apps.dashboard_reports.viewsets.collection_status.DashboardCollectionStatusViewSet."
    "_get_latest_completed_hourly_sync"
)
PATCH_PERM = "ansible_base.rbac.api.permissions.IsSystemAdminOrAuditor.has_permission"
PATCH_MIN_TS = "apps.dashboard_reports.viewsets.collection_status.JobData.min_timestamp"
PATCH_SETTING = "apps.dashboard_reports.viewsets.collection_status.Setting"
PATCH_SCOPE = "apps.dashboard_reports.viewsets.collection_status.request_read_scope"
PATCH_GET_DB_CONNECTION = "apps.dashboard_reports.viewsets.collection_status.get_db_connection"
PATCH_AWX_FETCH = "apps.dashboard_reports.viewsets.collection_status.fetch_organization_details_for_uuids"
PATCH_CHANGE_GRANT = "apps.dashboard_reports.viewsets.collection_status._change_grant_ansible_ids"
INITIAL_COMPLETED_AT = datetime(2026, 9, 29, 10, 0, 0, tzinfo=UTC)
HOURLY_COMPLETED_AT = datetime(2026, 9, 29, 11, 3, 6, tzinfo=UTC)


@pytest.fixture(autouse=True)
def mock_read_scope():
    """Default every list() call to GLOBAL scope; tests override return_value as needed."""
    with patch(PATCH_SCOPE, return_value=ReadScope(ReadScopeKind.GLOBAL)) as mock:
        yield mock


factory = APIRequestFactory()
view = DashboardCollectionStatusViewSet.as_view({"get": "list"})
create_view = DashboardCollectionStatusViewSet.as_view({"post": "create"})


@pytest.mark.unit
class TestDashboardCollectionStatusViewSet:
    """Tests for DashboardCollectionStatusViewSet.list()."""

    @pytest.fixture(autouse=True)
    def bypass_permissions(self):
        with patch(PATCH_PERM, return_value=True):
            yield

    @pytest.fixture(autouse=True)
    def no_sync_by_default(self):
        """Avoid a real DB hit in tests that don't care about last_sync."""
        with patch(PATCH_LATEST_SYNC, return_value=None):
            yield

    def _get(self):
        request = factory.get("/api/v1/dashboard_reports/collection_status/")
        request.user = MagicMock()
        return view(request)

    @patch(PATCH_FLAG, return_value=False)
    @patch(PATCH_TASK)
    def test_flag_disabled_returns_nulls(self, mock_task_class, mock_flag):
        """When disabled, all fields except enabled are null and DB is not queried."""
        response = self._get()
        assert response.status_code == 200
        assert response.data == {
            "enabled": False,
            "next_run": None,
            "last_sync": None,
            "initial_collection_status": None,
            "min_collection_timestamp": None,
            "show_leaderboard": False,
            "show_dashboard": False,
            "scope": "global",
            "organizations": [],
        }
        mock_task_class.objects.filter.assert_not_called()

    @patch(PATCH_FLAG, return_value=False)
    @patch(PATCH_TASK)
    def test_min_timestamp_not_queried_when_disabled(self, mock_task_class, mock_flag):
        """JobData.min_timestamp() should NOT be called when feature flag is disabled."""
        with patch(PATCH_MIN_TS) as mock_min_ts:
            self._get()
            mock_min_ts.assert_not_called()

    @patch(PATCH_MIN_TS, return_value=datetime(2024, 1, 15, 10, 0, 0, tzinfo=UTC))
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_flag_enabled_tasks_exist(self, mock_task_class, mock_flag, mock_min_ts):
        mock_data_task = MagicMock()
        mock_data_task.get_next_run_time.return_value = "2026-04-15T06:00:00+00:00"
        mock_initial_task = MagicMock()
        mock_initial_task.status = "completed"
        mock_initial_task.completed_at = None
        mock_task_class.objects.filter.return_value.first.side_effect = [
            mock_data_task,
            mock_initial_task,
        ]
        response = self._get()
        assert response.status_code == 200
        assert response.data["enabled"] is True
        assert response.data["next_run"] == "2026-04-15T06:00:00+00:00"
        assert response.data["initial_collection_status"] == "completed"
        assert response.data["min_collection_timestamp"] is not None

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_flag_enabled_tasks_not_found(self, mock_task_class, mock_flag, mock_min_ts):
        mock_task_class.objects.filter.return_value.first.return_value = None
        response = self._get()
        assert response.status_code == 200
        assert response.data == {
            "enabled": True,
            "next_run": None,
            "last_sync": None,
            "initial_collection_status": None,
            "min_collection_timestamp": None,
            "show_leaderboard": True,
            "show_dashboard": True,
            "scope": "global",
            "organizations": [],
        }

    @patch(PATCH_MIN_TS, return_value=datetime(2024, 3, 1, 8, 30, 0, tzinfo=UTC))
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_min_timestamp_queried_when_enabled(self, mock_task_class, mock_flag, mock_min_ts):
        """JobData.min_timestamp() IS called when feature flag is enabled."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        self._get()
        mock_min_ts.assert_called_once()

    @patch(PATCH_MIN_TS, return_value=datetime(2024, 3, 1, 8, 30, 0, tzinfo=UTC))
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_min_timestamp_returned_in_response(self, mock_task_class, mock_flag, mock_min_ts):
        """min_collection_timestamp in response matches JobData.min_timestamp() value."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        expected = datetime(2024, 3, 1, 8, 30, 0, tzinfo=UTC)
        response = self._get()
        assert response.data["min_collection_timestamp"] == expected

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_initial_status_running(self, mock_task_class, mock_flag, mock_min_ts):
        mock_data_task = MagicMock()
        mock_data_task.get_next_run_time.return_value = None
        mock_initial_task = MagicMock()
        mock_initial_task.status = "running"
        mock_task_class.objects.filter.return_value.first.side_effect = [
            mock_data_task,
            mock_initial_task,
        ]
        response = self._get()
        assert response.data["initial_collection_status"] == "running"

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_initial_status_failed(self, mock_task_class, mock_flag, mock_min_ts):
        mock_data_task = MagicMock()
        mock_data_task.get_next_run_time.return_value = None
        mock_initial_task = MagicMock()
        mock_initial_task.status = "failed"
        mock_task_class.objects.filter.return_value.first.side_effect = [
            mock_data_task,
            mock_initial_task,
        ]
        response = self._get()
        assert response.data["initial_collection_status"] == "failed"

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_queries_correct_tasks(self, mock_task_class, mock_flag, mock_min_ts):
        """next_run comes from hourly_unified_jobs (the hook driver), not the removed data task."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        self._get()
        calls = mock_task_class.objects.filter.call_args_list
        assert len(calls) == 2
        assert calls[0].kwargs == {
            "name": "hourly_unified_jobs",
            "is_system_task": True,
        }
        assert calls[1].kwargs == {
            "function_name": "collect_dashboard_reports_initial_data",
            "is_system_task": True,
        }

    def test_permission_class(self):
        """The viewset no longer gates all actions via class-level permission_classes;
        IsSystemAdminOrAuditor is checked manually inside list()/create() instead."""
        from rest_framework.permissions import IsAuthenticated

        assert DashboardCollectionStatusViewSet.permission_classes == [IsAuthenticated]


@pytest.mark.unit
class TestLastSync:
    """Tests for last_sync in DashboardCollectionStatusViewSet.list()."""

    @pytest.fixture(autouse=True)
    def bypass_permissions(self):
        with patch(PATCH_PERM, return_value=True):
            yield

    def _get(self):
        request = factory.get("/api/v1/dashboard_reports/collection_status/")
        request.user = MagicMock()
        return view(request)

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=False)
    @patch(PATCH_TASK)
    def test_not_queried_when_disabled(self, mock_task_class, mock_flag, mock_min_ts):
        """_get_latest_completed_hourly_sync() is NOT called when DASHBOARD_COLLECTION is disabled."""
        with patch(PATCH_LATEST_SYNC) as mock_latest_sync:
            response = self._get()
            mock_latest_sync.assert_not_called()
        assert response.data["last_sync"] is None

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_no_sync_yet_when_none_found(self, mock_task_class, mock_flag, mock_min_ts):
        """last_sync is 'None' when no completed sync execution exists."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        with patch(PATCH_LATEST_SYNC, return_value=None):
            response = self._get()
        assert response.data["last_sync"] is None

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_returns_completed_at_of_latest_sync(self, mock_task_class, mock_flag, mock_min_ts):
        """last_sync reflects the completed_at of the latest completed sync execution."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        completed_at = datetime(2026, 9, 29, 11, 3, 6, tzinfo=UTC)
        mock_execution = MagicMock(completed_at=completed_at)
        with patch(PATCH_LATEST_SYNC, return_value=mock_execution):
            response = self._get()
        assert response.data["last_sync"] == completed_at

    @pytest.mark.parametrize(
        ("hourly_completed_at", "initial_status", "initial_completed_at", "expected"),
        [
            # no hourly sync (e.g. METRICS_COLLECTION disabled) -> initial collection's completed_at
            (None, "completed", INITIAL_COMPLETED_AT, INITIAL_COMPLETED_AT),
            # hourly sync finished after the initial collection -> hourly wins
            (HOURLY_COMPLETED_AT, "completed", INITIAL_COMPLETED_AT, HOURLY_COMPLETED_AT),
            # hourly sync older than the initial collection -> initial wins
            (INITIAL_COMPLETED_AT, "completed", HOURLY_COMPLETED_AT, HOURLY_COMPLETED_AT),
            # initial collection not (yet) completed -> ignored
            (None, "running", INITIAL_COMPLETED_AT, None),
            # completed without completed_at (row from before it was preserved) -> ignored
            (None, "completed", None, None),
        ],
    )
    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_initial_collection_completed_at(  # noqa: PLR0913
        self,
        mock_task_class,
        mock_flag,
        mock_min_ts,
        hourly_completed_at,
        initial_status,
        initial_completed_at,
        expected,
    ):
        """last_sync is the later of the latest hourly sync and the completed initial collection's completed_at."""
        mock_task_class.objects.filter.return_value.first.return_value = MagicMock(
            status=initial_status, completed_at=initial_completed_at
        )
        latest_sync = MagicMock(completed_at=hourly_completed_at) if hourly_completed_at else None
        with patch(PATCH_LATEST_SYNC, return_value=latest_sync):
            response = self._get()
        assert response.data["last_sync"] == expected

    @patch(PATCH_TASK_EXECUTION)
    def test_query_filters_on_completed_status_and_sync_function(self, mock_task_execution_class):
        """The query filters on status=completed and function_name=sync_dashboard_job_records,
        ordered by the most recent completed_at."""
        mock_task_execution_class.DoesNotExist = TaskExecution.DoesNotExist
        mock_qs = mock_task_execution_class.objects.filter.return_value
        DashboardCollectionStatusViewSet._get_latest_completed_hourly_sync()
        mock_task_execution_class.objects.filter.assert_called_once_with(
            status="completed",
            task__function_name="sync_dashboard_job_records",
        )
        mock_qs.latest.assert_called_once_with("completed_at")

    @patch(PATCH_TASK_EXECUTION)
    def test_returns_none_when_no_completed_execution_exists(self, mock_task_execution_class):
        """DoesNotExist is caught and None is returned (no completed sync execution yet)."""
        mock_task_execution_class.DoesNotExist = TaskExecution.DoesNotExist
        mock_task_execution_class.objects.filter.return_value.latest.side_effect = TaskExecution.DoesNotExist
        result = DashboardCollectionStatusViewSet._get_latest_completed_hourly_sync()
        assert result is None


@pytest.mark.unit
class TestDashboardCollectionStatusURL:
    """Tests for URL registration and reversal."""

    def test_url_reverse(self):
        url = reverse("v1:collection_status-list")
        assert "collection_status" in url

    def test_viewset_registered_in_router(self):
        registered = [reg[1] for reg in router.registry]
        assert DashboardCollectionStatusViewSet in registered


@pytest.mark.unit
class TestDashboardCollectionStatusCreate:
    """Tests for DashboardCollectionStatusViewSet.create() (POST show_leaderboard toggle)."""

    def _post(self, data):
        request = factory.post("/api/v1/dashboard_reports/collection_status/", data, format="json")
        request.user = MagicMock()
        return create_view(request)

    @patch(PATCH_PERM, return_value=False)
    def test_non_admin_forbidden(self, mock_perm):
        """Non admin/auditor users get 403 and no Setting write is attempted."""
        with patch(PATCH_SETTING) as mock_setting:
            response = self._post({"show_leaderboard": True})
            mock_setting.objects.update_or_create.assert_not_called()
        assert response.status_code == 403

    @patch(PATCH_PERM, return_value=True)
    def test_non_boolean_value_rejected(self, mock_perm):
        """Non-boolean show_leaderboard value returns 400 and does not touch the DB."""
        with patch(PATCH_SETTING) as mock_setting:
            response = self._post({"show_leaderboard": "true"})
            mock_setting.objects.update_or_create.assert_not_called()
        assert response.status_code == 400
        assert "show_leaderboard" in response.data

    @patch(PATCH_PERM, return_value=True)
    def test_missing_value_rejected(self, mock_perm):
        """Missing show_leaderboard key returns 400."""
        response = self._post({})
        assert response.status_code == 400

    @patch(PATCH_PERM, return_value=True)
    def test_sets_flag_true(self, mock_perm):
        """POST with True persists SHOW_LEADERBOARD=true via update_or_create."""
        with patch(PATCH_SETTING) as mock_setting:
            response = self._post({"show_leaderboard": True})
            mock_setting.objects.update_or_create.assert_called_once()
            _, kwargs = mock_setting.objects.update_or_create.call_args
            assert kwargs["setting_key"] == "SHOW_LEADERBOARD"
            assert kwargs["defaults"]["current_value"] == json.dumps(True)
        assert response.status_code == 200
        assert response.data == {"show_leaderboard": True}

    @patch(PATCH_PERM, return_value=True)
    def test_sets_flag_false(self, mock_perm):
        """POST with False persists SHOW_LEADERBOARD=false via update_or_create."""
        with patch(PATCH_SETTING) as mock_setting:
            response = self._post({"show_leaderboard": False})
            _, kwargs = mock_setting.objects.update_or_create.call_args
            assert kwargs["defaults"]["current_value"] == json.dumps(False)
        assert response.status_code == 200
        assert response.data == {"show_leaderboard": False}

    @patch(PATCH_PERM, return_value=True)
    def test_last_modified_by_set_to_request_user(self, mock_perm):
        """The requesting user is recorded as last_modified_by."""
        request = factory.post(
            "/api/v1/dashboard_reports/collection_status/", {"show_leaderboard": True}, format="json"
        )
        sentinel_user = MagicMock()
        request.user = sentinel_user
        with patch(PATCH_SETTING) as mock_setting:
            create_view(request)
            _, kwargs = mock_setting.objects.update_or_create.call_args
            assert kwargs["defaults"]["last_modified_by"] is sentinel_user


def _org_resource_uuid(org):
    return Resource.objects.get(
        content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk)
    ).ansible_id


def _make_view_role(name):
    ct = permission_registry.content_type_model.objects.get_for_model(Organization)
    role = RoleDefinition.objects.create(name=name, content_type=ct, managed=False)
    role.permissions.add(*DABPermission.objects.filter(content_type=ct, codename="view_automation_dashboard"))
    return role


@pytest.mark.unit
@pytest.mark.django_db
class TestDashboardCollectionStatusScope:
    """Tests for the scope and organizations fields of the list response."""

    @pytest.fixture(autouse=True)
    def managed_roles(self):
        permission_registry.create_managed_roles(apps)

    @pytest.fixture(autouse=True)
    def bypass_permissions(self):
        with patch(PATCH_PERM, return_value=True):
            yield

    @pytest.fixture(autouse=True)
    def no_sync_by_default(self):
        with patch(PATCH_LATEST_SYNC, return_value=None):
            yield

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_global_scope_never_connects(self, mock_task_class, mock_flag, mock_min_ts, mock_read_scope):
        """GLOBAL scope reports scope='global', organizations=[] and never opens a Controller connection."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        with patch(PATCH_GET_DB_CONNECTION) as mock_conn:
            request = factory.get("/api/v1/dashboard_reports/collection_status/")
            request.user = MagicMock()
            response = view(request)
        mock_conn.assert_not_called()
        assert response.data["scope"] == "global"
        assert response.data["organizations"] == []

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_none_scope_never_connects(self, mock_task_class, mock_flag, mock_min_ts, mock_read_scope):
        """NONE scope reports scope='none', organizations=[] and never opens a Controller connection."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        mock_read_scope.return_value = ReadScope(ReadScopeKind.NONE)
        with patch(PATCH_GET_DB_CONNECTION) as mock_conn:
            request = factory.get("/api/v1/dashboard_reports/collection_status/")
            request.user = MagicMock()
            response = view(request)
        mock_conn.assert_not_called()
        assert response.data["scope"] == "none"
        assert response.data["organizations"] == []

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_org_scope_returns_organizations_with_can_edit(
        self, mock_task_class, mock_flag, mock_min_ts, mock_read_scope
    ):
        """ORGANIZATIONS scope pairs the AWX rows with the caller's DAB change grants."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        org_a = Organization.objects.create(name="Collection Scope Org A")
        org_b = Organization.objects.create(name="Collection Scope Org B")
        uuid_a, uuid_b = _org_resource_uuid(org_a), _org_resource_uuid(org_b)

        user = User.objects.create_user(username="collection-scope-mixed", password="pw")
        RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org_a)
        view_role = _make_view_role(f"Collection Scope View {uuid.uuid4().hex[:8]}")
        view_role.give_permission(user, org_b)

        mock_read_scope.return_value = ReadScope(ReadScopeKind.ORGANIZATIONS, (uuid_a, uuid_b))
        request = factory.get("/api/v1/dashboard_reports/collection_status/")
        request.user = user
        with (
            patch(PATCH_GET_DB_CONNECTION) as mock_conn,
            patch(
                PATCH_AWX_FETCH,
                return_value=[(1, "AWX Org A", uuid_a), (2, "AWX Org B", uuid_b)],
            ) as mock_fetch,
        ):
            response = view(request)

        mock_fetch.assert_called_once_with(mock_conn.return_value, (uuid_a, uuid_b))
        assert response.data["scope"] == "organization"
        assert response.data["organizations"] == [
            {"id": 1, "name": "AWX Org A", "can_edit": True},
            {"id": 2, "name": "AWX Org B", "can_edit": False},
        ]

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_org_scope_change_grant_without_registry_row_not_editable(
        self, mock_task_class, mock_flag, mock_min_ts, mock_read_scope
    ):
        """A DAB change grant whose Resource row is missing never widens or edits the view set."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        org_c = Organization.objects.create(name="Collection Scope Org C")
        uuid_c = _org_resource_uuid(org_c)

        user = User.objects.create_user(username="collection-scope-missing", password="pw")
        RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org_c)
        Resource.objects.filter(
            content_type=ContentType.objects.get_for_model(Organization), object_id=str(org_c.pk)
        ).delete()

        mock_read_scope.return_value = ReadScope(ReadScopeKind.ORGANIZATIONS, (uuid_c,))
        request = factory.get("/api/v1/dashboard_reports/collection_status/")
        request.user = user
        with (
            patch(PATCH_GET_DB_CONNECTION),
            patch(PATCH_AWX_FETCH, return_value=[(3, "AWX Org C", uuid_c)]),
        ):
            response = view(request)

        assert response.data["organizations"] == [{"id": 3, "name": "AWX Org C", "can_edit": False}]

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_org_scope_connection_error_returns_empty_and_preserves_fields(
        self, mock_task_class, mock_flag, mock_min_ts, mock_read_scope
    ):
        """A Controller connection failure yields organizations=[] but leaves existing fields intact."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        mock_read_scope.return_value = ReadScope(ReadScopeKind.ORGANIZATIONS, (uuid.uuid4(),))
        with patch(PATCH_GET_DB_CONNECTION, side_effect=DjangoOperationalError("Controller unreachable")):
            request = factory.get("/api/v1/dashboard_reports/collection_status/")
            request.user = MagicMock()
            response = view(request)

        assert response.status_code == 200
        assert response.data["organizations"] == []
        assert response.data["scope"] == "organization"
        assert response.data["enabled"] is True
        assert response.data["show_dashboard"] is True

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_org_scope_query_error_returns_empty(self, mock_task_class, mock_flag, mock_min_ts, mock_read_scope):
        """A Controller query failure yields organizations=[] but leaves existing fields intact."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        mock_read_scope.return_value = ReadScope(ReadScopeKind.ORGANIZATIONS, (uuid.uuid4(),))
        with (
            patch(PATCH_GET_DB_CONNECTION),
            patch(PATCH_CHANGE_GRANT, return_value=set()),
            patch(PATCH_AWX_FETCH, side_effect=psycopg.OperationalError("AWX query failed")),
        ):
            request = factory.get("/api/v1/dashboard_reports/collection_status/")
            request.user = MagicMock()
            response = view(request)

        assert response.status_code == 200
        assert response.data["organizations"] == []

    @patch(PATCH_MIN_TS, return_value=None)
    @patch(PATCH_FLAG, return_value=True)
    @patch(PATCH_TASK)
    def test_org_scope_ambiguity_returns_empty(self, mock_task_class, mock_flag, mock_min_ts, mock_read_scope):
        """An ambiguous Controller registry mapping (ValueError) yields organizations=[]."""
        mock_task_class.objects.filter.return_value.first.return_value = None
        mock_read_scope.return_value = ReadScope(ReadScopeKind.ORGANIZATIONS, (uuid.uuid4(),))
        with (
            patch(PATCH_GET_DB_CONNECTION),
            patch(PATCH_CHANGE_GRANT, return_value=set()),
            patch(PATCH_AWX_FETCH, side_effect=ValueError("Ambiguous registry mapping")),
        ):
            request = factory.get("/api/v1/dashboard_reports/collection_status/")
            request.user = MagicMock()
            response = view(request)

        assert response.status_code == 200
        assert response.data["organizations"] == []
        assert response.data["scope"] == "organization"
