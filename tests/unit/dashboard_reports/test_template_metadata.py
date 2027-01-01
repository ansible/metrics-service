"""
Unit tests for TemplateMetadata viewset, serializer, and URL routing.
DB interaction is mostly mocked; TestTemplateMetadataBulkUpdate uses the test DB.
"""

import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import DABPermission, RoleDefinition
from ansible_base.resource_registry.models import Resource
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import resolve
from rest_framework import status
from rest_framework.test import APIRequestFactory

from apps.core.models import Organization
from apps.dashboard_reports.models import (
    DEFAULT_TIME_TAKEN_TO_CREATE_AUTOMATION_MINUTES,
    DEFAULT_TIME_TAKEN_TO_MANUALLY_EXECUTE_MINUTES,
    JobData,
    TemplateMetadata,
    TemplateMetadataOverride,
)
from apps.dashboard_reports.serializers import TemplateMetadataDefaultsSerializer, TemplateMetadataSerializer
from apps.dashboard_reports.viewsets.template_metadata import TemplateMetadataViewSet

User = get_user_model()

# =============================================================================
# Helpers
# =============================================================================


def _make_mock_instance(
    pk: int = 1,
    template_id: int = 42,
    time_taken_manually_execute_minutes: int | None = 30,
    time_taken_create_automation_minutes: int | None = 60,
) -> MagicMock:
    instance = MagicMock(spec=TemplateMetadata)
    instance.pk = pk
    instance.template_id = template_id
    instance.time_taken_manually_execute_minutes = time_taken_manually_execute_minutes
    instance.time_taken_create_automation_minutes = time_taken_create_automation_minutes
    return instance


def _make_request_user(is_authenticated: bool = True) -> MagicMock:
    user = MagicMock()
    user.is_authenticated = is_authenticated
    return user


# =============================================================================
# Serializer tests
# =============================================================================


@pytest.mark.unit
class TestTemplateMetadataSerializer(TestCase):
    def _serializer_data(self, **kwargs) -> dict:
        return TemplateMetadataSerializer(_make_mock_instance(**kwargs)).data

    def test_contains_expected_fields(self):
        assert set(self._serializer_data().keys()) == {
            "template_id",
            "time_taken_manually_execute_minutes",
            "time_taken_create_automation_minutes",
        }

    def test_maps_values_correctly(self):
        data = self._serializer_data(
            template_id=99,
            time_taken_manually_execute_minutes=15,
            time_taken_create_automation_minutes=45,
        )
        assert data["template_id"] == 99
        assert data["time_taken_manually_execute_minutes"] == 15
        assert data["time_taken_create_automation_minutes"] == 45

    def test_allows_null_time_fields(self):
        data = self._serializer_data(
            time_taken_manually_execute_minutes=None,
            time_taken_create_automation_minutes=None,
        )
        assert data["time_taken_manually_execute_minutes"] is None
        assert data["time_taken_create_automation_minutes"] is None

    def test_template_id_is_read_only(self):
        assert TemplateMetadataSerializer().fields["template_id"].read_only is True

    def test_put_payload_cannot_change_template_id(self):
        payload = {
            "template_id": 999,
            "time_taken_manually_execute_minutes": 20,
            "time_taken_create_automation_minutes": 40,
        }
        serializer = TemplateMetadataSerializer(data=payload)
        assert serializer.is_valid(), serializer.errors
        assert "template_id" not in serializer.validated_data

    def test_valid_with_complete_payload(self):
        serializer = TemplateMetadataSerializer(
            data={
                "time_taken_manually_execute_minutes": 30,
                "time_taken_create_automation_minutes": 60,
            }
        )
        assert serializer.is_valid(), serializer.errors

    def test_valid_with_null_time_fields(self):
        serializer = TemplateMetadataSerializer(
            data={
                "time_taken_manually_execute_minutes": None,
                "time_taken_create_automation_minutes": None,
            }
        )
        assert serializer.is_valid(), serializer.errors

    def test_meta_model(self):
        assert TemplateMetadataSerializer.Meta.model is TemplateMetadata

    def test_meta_fields(self):
        assert set(TemplateMetadataSerializer.Meta.fields) == {
            "template_id",
            "time_taken_manually_execute_minutes",
            "time_taken_create_automation_minutes",
        }


# =============================================================================
# ViewSet configuration tests
# =============================================================================


@pytest.mark.unit
class TestTemplateMetadataViewSetConfig(TestCase):
    def test_uses_correct_serializer_class(self):
        assert TemplateMetadataViewSet.serializer_class is TemplateMetadataSerializer

    def test_versioning_class_is_none(self):
        assert TemplateMetadataViewSet.versioning_class is None

    def test_pagination_class_is_none(self):
        assert TemplateMetadataViewSet.pagination_class is None

    def test_has_is_system_admin_or_auditor_permission(self):
        from ansible_base.rbac.api.permissions import IsSystemAdminOrAuditor

        assert IsSystemAdminOrAuditor in TemplateMetadataViewSet.permission_classes

    def test_has_retrieve_mixin(self):
        from rest_framework.mixins import RetrieveModelMixin

        assert issubclass(TemplateMetadataViewSet, RetrieveModelMixin)

    def test_has_update_mixin(self):
        from rest_framework.mixins import UpdateModelMixin

        assert issubclass(TemplateMetadataViewSet, UpdateModelMixin)

    def test_does_not_have_list_mixin(self):
        from rest_framework.mixins import ListModelMixin

        assert not issubclass(TemplateMetadataViewSet, ListModelMixin)

    def test_does_not_have_create_mixin(self):
        from rest_framework.mixins import CreateModelMixin

        assert not issubclass(TemplateMetadataViewSet, CreateModelMixin)

    @patch("apps.dashboard_reports.viewsets.template_metadata.TemplateMetadata")
    def test_get_queryset_calls_objects_all(self, mock_model):
        mock_qs = MagicMock()
        mock_model.objects.all.return_value = mock_qs
        viewset = TemplateMetadataViewSet()
        viewset.request = MagicMock()
        viewset.kwargs = {}
        viewset.format_kwarg = None
        assert viewset.get_queryset() is mock_qs
        mock_model.objects.all.assert_called_once()


# =============================================================================
# ViewSet action tests  (get_object + perform_* mocked — no DB)
# =============================================================================


@pytest.mark.unit
class TestTemplateMetadataViewSetActions(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.instance = _make_mock_instance()
        self.none_qs = TemplateMetadata.objects.none()

    def _view(self, method_map: dict):
        return TemplateMetadataViewSet.as_view(method_map)

    def _call(self, view, request, pk: int = 1):
        with patch.object(TemplateMetadataViewSet, "get_queryset", return_value=self.none_qs):
            return view(request, pk=pk)

    # ---- GET (retrieve) ----

    @patch("ansible_base.rbac.api.permissions.has_super_permission", return_value=True)
    @patch.object(TemplateMetadataViewSet, "get_object")
    def test_retrieve_returns_200(self, mock_get_object, mock_super_perm):
        mock_get_object.return_value = self.instance
        request = self.factory.get("/fake/")
        request.user = _make_request_user()
        response = self._call(self._view({"get": "retrieve"}), request)
        assert response.status_code == status.HTTP_200_OK

    @patch("ansible_base.rbac.api.permissions.has_super_permission", return_value=True)
    @patch.object(TemplateMetadataViewSet, "get_object")
    def test_retrieve_calls_get_object_once(self, mock_get_object, mock_super_perm):
        mock_get_object.return_value = self.instance
        request = self.factory.get("/fake/")
        request.user = _make_request_user()
        self._call(self._view({"get": "retrieve"}), request)
        mock_get_object.assert_called_once()

    # ---- PUT (update) ----

    @patch("ansible_base.rbac.api.permissions.has_super_permission", return_value=True)
    @patch.object(TemplateMetadataViewSet, "get_object")
    @patch.object(TemplateMetadataViewSet, "perform_update")
    def test_update_returns_200(self, mock_perform_update, mock_get_object, mock_super_perm):
        mock_get_object.return_value = self.instance
        self.instance.template_id = 42
        request = self.factory.put(
            "/fake/",
            data={
                "time_taken_manually_execute_minutes": 20,
                "time_taken_create_automation_minutes": 50,
            },
            format="json",
        )
        request.user = _make_request_user()
        response = self._call(self._view({"put": "update"}), request)
        assert response.status_code == status.HTTP_200_OK

    @patch("ansible_base.rbac.api.permissions.has_super_permission", return_value=True)
    @patch.object(TemplateMetadataViewSet, "get_object")
    @patch.object(TemplateMetadataViewSet, "perform_update")
    def test_update_calls_perform_update_once(self, mock_perform_update, mock_get_object, mock_super_perm):
        mock_get_object.return_value = self.instance
        self.instance.template_id = 42
        request = self.factory.put(
            "/fake/",
            data={
                "time_taken_manually_execute_minutes": 20,
                "time_taken_create_automation_minutes": 50,
            },
            format="json",
        )
        request.user = _make_request_user()
        self._call(self._view({"put": "update"}), request)
        mock_perform_update.assert_called_once()

    @patch("ansible_base.rbac.api.permissions.has_super_permission", return_value=True)
    @patch.object(TemplateMetadataViewSet, "get_object")
    @patch.object(TemplateMetadataViewSet, "perform_update")
    def test_update_with_null_time_fields(self, mock_perform_update, mock_get_object, mock_super_perm):
        mock_get_object.return_value = self.instance
        self.instance.template_id = 42
        request = self.factory.put(
            "/fake/",
            data={
                "time_taken_manually_execute_minutes": None,
                "time_taken_create_automation_minutes": None,
            },
            format="json",
        )
        request.user = _make_request_user()
        response = self._call(self._view({"put": "update"}), request)
        assert response.status_code == status.HTTP_200_OK

    def test_patch_mapped_to_partial_update(self):
        match = resolve("/api/v1/dashboard_reports/template_metadata/1/")
        assert match.func.actions.get("patch") == "partial_update"

    # ---- permission gate ----

    def test_all_methods_return_403_for_unauthenticated_user(self):
        """Unauthenticated requests must be denied with 403 (IsSystemAdminOrAuditor)."""
        unauthenticated_user = _make_request_user(is_authenticated=False)
        for method, factory_fn, map_ in [
            ("GET", self.factory.get, {"get": "retrieve"}),
            ("PUT", lambda u, **k: self.factory.put(u, data={}, format="json", **k), {"put": "update"}),
        ]:
            with self.subTest(method=method):
                request = factory_fn("/fake/")
                request.user = unauthenticated_user
                response = self._call(self._view(map_), request)
                assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_non_admin_authenticated_user_receives_403_on_update(self):
        """Authenticated non-admin users must receive 403 when attempting to update template metadata."""
        request = self.factory.put(
            "/fake/",
            data={
                "time_taken_manually_execute_minutes": 20,
                "time_taken_create_automation_minutes": 50,
            },
            format="json",
        )
        request.user = _make_request_user(is_authenticated=True)
        with patch("ansible_base.rbac.api.permissions.has_super_permission", return_value=False):
            response = self._call(self._view({"put": "update"}), request)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_non_admin_authenticated_user_receives_403_on_partial_update(self):
        """Authenticated non-admin users must receive 403 when attempting to partially update template metadata."""
        request = self.factory.patch(
            "/fake/",
            data={"time_taken_manually_execute_minutes": None},
            format="json",
        )
        request.user = _make_request_user(is_authenticated=True)
        with patch("ansible_base.rbac.api.permissions.has_super_permission", return_value=False):
            response = self._call(self._view({"patch": "partial_update"}), request)
        assert response.status_code == status.HTTP_403_FORBIDDEN


# =============================================================================
# URL routing tests
# =============================================================================


@pytest.mark.unit
class TestTemplateMetadataUrls(TestCase):
    def test_url_resolves_to_metadata_viewset(self):
        match = resolve("/api/v1/dashboard_reports/template_metadata/1/")
        assert match.func.cls is TemplateMetadataViewSet

    def test_get_mapped_to_retrieve(self):
        match = resolve("/api/v1/dashboard_reports/template_metadata/1/")
        assert match.func.actions.get("get") == "retrieve"

    def test_put_mapped_to_update(self):
        match = resolve("/api/v1/dashboard_reports/template_metadata/1/")
        assert match.func.actions.get("put") == "update"

    def test_delete_not_mapped(self):
        match = resolve("/api/v1/dashboard_reports/template_metadata/1/")
        assert "delete" not in match.func.actions

    def test_post_not_mapped(self):
        match = resolve("/api/v1/dashboard_reports/template_metadata/1/")
        assert "post" not in match.func.actions


@pytest.mark.unit
@pytest.mark.django_db
class TestTemplateMetadataBulkUpdate:
    url = "/api/v1/dashboard_reports/template_metadata/"

    def test_updates_all_partially(self, admin_client):
        for i in (1, 2):
            TemplateMetadata.objects.create(
                template_id=i,
                template_name=f"t{i}",
                time_taken_manually_execute_minutes=1,
                time_taken_create_automation_minutes=2,
            )
        response = admin_client.patch(self.url, {"time_taken_manually_execute_minutes": 30}, format="json")
        assert response.status_code == 200
        assert response.json() == {"updated": 2}
        for row in TemplateMetadata.objects.all():
            assert row.time_taken_manually_execute_minutes == 30
            assert row.time_taken_create_automation_minutes == 2

    def test_updates_modified_and_modified_by(self, admin_client, admin_user):
        row = TemplateMetadata.objects.create(template_id=1, template_name="t1")
        old_modified = row.modified
        response = admin_client.patch(self.url, {"time_taken_manually_execute_minutes": 30}, format="json")
        assert response.status_code == 200
        row.refresh_from_db()
        assert row.modified > old_modified
        assert row.modified_by == admin_user

    def test_empty_body_rejected(self, admin_client):
        assert admin_client.patch(self.url, {}, format="json").status_code == 400

    def test_negative_rejected(self, admin_client):
        response = admin_client.patch(self.url, {"time_taken_create_automation_minutes": -1}, format="json")
        assert response.status_code == 400

    def test_null_rejected(self, admin_client):
        row = TemplateMetadata.objects.create(template_id=1, template_name="t1", time_taken_manually_execute_minutes=5)
        response = admin_client.patch(self.url, {"time_taken_manually_execute_minutes": None}, format="json")
        assert response.status_code == 400
        row.refresh_from_db()
        assert row.time_taken_manually_execute_minutes == 5

    def test_put_not_allowed(self, admin_client):
        assert admin_client.put(self.url, {}, format="json").status_code == 405

    def test_regular_user_forbidden(self, api_client, rando):
        api_client.force_authenticate(rando)
        response = api_client.patch(self.url, {"time_taken_manually_execute_minutes": 30}, format="json")
        assert response.status_code == 403

    def test_platform_auditor_forbidden(self, api_client, platform_auditor):
        api_client.force_authenticate(platform_auditor)
        response = api_client.patch(self.url, {"time_taken_manually_execute_minutes": 30}, format="json")
        assert response.status_code == 403


@pytest.mark.unit
@pytest.mark.django_db
class TestTemplateMetadataDefaults:
    url = "/api/v1/dashboard_reports/template_metadata/defaults/"

    def test_url_resolves_to_defaults_action(self):
        match = resolve(self.url)
        assert match.func.cls is TemplateMetadataViewSet
        assert match.func.actions == {"get": "defaults"}

    def test_returns_default_values_from_model_constants(self, admin_client):
        assert DEFAULT_TIME_TAKEN_TO_MANUALLY_EXECUTE_MINUTES == 30
        assert DEFAULT_TIME_TAKEN_TO_CREATE_AUTOMATION_MINUTES == 60
        response = admin_client.get(self.url)
        assert response.status_code == 200
        assert response.json() == {
            "time_taken_manually_execute_minutes": DEFAULT_TIME_TAKEN_TO_MANUALLY_EXECUTE_MINUTES,
            "time_taken_create_automation_minutes": DEFAULT_TIME_TAKEN_TO_CREATE_AUTOMATION_MINUTES,
        }

    def test_action_uses_defaults_serializer(self):
        assert resolve(self.url).func.initkwargs["serializer_class"] is TemplateMetadataDefaultsSerializer

    def test_platform_auditor_allowed(self, api_client, platform_auditor):
        api_client.force_authenticate(platform_auditor)
        assert api_client.get(self.url).status_code == 200

    def test_regular_user_forbidden(self, api_client, rando):
        api_client.force_authenticate(rando)
        assert api_client.get(self.url).status_code == 403

    def test_unauthenticated_forbidden(self, api_client):
        assert api_client.get(self.url).status_code == 403

    def test_post_not_allowed(self, admin_client):
        assert admin_client.post(self.url, {}, format="json").status_code == 405


# =============================================================================
# Scoped (?organization=<Controller org id>) detail API
# =============================================================================

_CONTROLLER_ORG_ID = 777
_OTHER_CONTROLLER_ORG_ID = 888
PATCH_GET_DB_CONNECTION = "apps.dashboard_reports.viewsets.template_metadata.get_db_connection"
PATCH_DETAILS = "apps.dashboard_reports.viewsets.template_metadata.fetch_organization_details_for_uuids"


def _make_custom_role(codenames: list[str]) -> RoleDefinition:
    content_type = permission_registry.content_type_model.objects.get_for_model(Organization)
    role = RoleDefinition.objects.create(
        name=f"TemplateMetadata Scoped {uuid.uuid4().hex[:12]}", managed=False, content_type=content_type
    )
    role.permissions.add(*DABPermission.objects.filter(content_type=content_type, codename__in=codenames))
    return role


def _org_ansible_id(org: Organization):
    return Resource.objects.get(
        content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk)
    ).ansible_id


def _link_job(
    shared: TemplateMetadata,
    org_ansible_id,
    controller_org_id: int = _CONTROLLER_ORG_ID,
    job_id: int = 900001,
    link_fk: bool = True,
) -> JobData:
    return JobData.objects.create(
        job_id=job_id,
        template_name=shared.template_name,
        template_id=shared.template_id,
        template_metadata=shared if link_fk else None,
        elapsed=Decimal("1.0"),
        organization_id=controller_org_id,
        organization_ansible_id=org_ansible_id,
    )


@pytest.mark.unit
@pytest.mark.django_db
class TestTemplateMetadataScoped:
    """Scoped detail endpoints: DAB org authorization + job linkage, per-user overrides, shared row untouched."""

    @pytest.fixture(autouse=True)
    def managed_roles(self, db):
        permission_registry.create_managed_roles(django_apps)

    @pytest.fixture
    def org(self, db):
        return Organization.objects.create(name="Scoped Org")

    @pytest.fixture
    def shared(self, db):
        return TemplateMetadata.objects.create(
            template_id=4242,
            template_name="Scoped Template",
            time_taken_manually_execute_minutes=30,
            time_taken_create_automation_minutes=60,
        )

    def _user_with_role(self, org, codenames, username):
        user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pw")
        role = _make_custom_role(codenames)
        role.give_permission(user, org)
        return user

    def _detail_url(self, shared, org_id: int = _CONTROLLER_ORG_ID):
        return f"/api/v1/dashboard_reports/template_metadata/{shared.pk}/?organization={org_id}"

    def _scoped_patches(self, details):
        return (
            patch(PATCH_GET_DB_CONNECTION),
            patch(PATCH_DETAILS, return_value=details),
        )

    def _details(self, org, controller_org_id: int = _CONTROLLER_ORG_ID):
        return [(controller_org_id, org.name, _org_ansible_id(org))]

    # ---- GET ----

    def test_scoped_get_returns_shared_values_without_override(self, api_client, org, shared):
        user = self._user_with_role(org, ["view_automation_dashboard"], "scoped-viewer-1")
        _link_job(shared, _org_ansible_id(org))
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.get(self._detail_url(shared))
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "template_id": 4242,
            "time_taken_manually_execute_minutes": 30,
            "time_taken_create_automation_minutes": 60,
        }

    def test_scoped_get_applies_override_and_falls_back_for_nulls(self, api_client, org, shared):
        user = self._user_with_role(org, ["view_automation_dashboard"], "scoped-viewer-2")
        _link_job(shared, _org_ansible_id(org))
        TemplateMetadataOverride.objects.create(
            user=user,
            organization_ansible_id=_org_ansible_id(org),
            template_metadata=shared,
            time_taken_manually_execute_minutes=15,
            time_taken_create_automation_minutes=None,
        )
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.get(self._detail_url(shared))
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["time_taken_manually_execute_minutes"] == 15
        # Null override field falls back to the shared value.
        assert response.json()["time_taken_create_automation_minutes"] == 60

    def test_scoped_get_forbidden_without_grant(self, api_client, org, shared):
        user = User.objects.create_user(username="scoped-nobody", email="scoped-nobody@example.com", password="pw")
        _link_job(shared, _org_ansible_id(org))
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches([])
        with p_conn, p_ids:
            response = api_client.get(self._detail_url(shared))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_scoped_get_forbidden_for_other_org(self, api_client, org, shared):
        user = self._user_with_role(org, ["view_automation_dashboard"], "scoped-viewer-3")
        _link_job(shared, _org_ansible_id(org))
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.get(self._detail_url(shared, _OTHER_CONTROLLER_ORG_ID))
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_scoped_get_not_found_when_template_not_linked_to_org(self, api_client, org, shared):
        user = self._user_with_role(org, ["view_automation_dashboard"], "scoped-viewer-4")
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.get(self._detail_url(shared))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_scoped_job_with_numeric_template_id_but_no_fk_does_not_witness(self, api_client, org, shared):
        user = self._user_with_role(org, ["view_automation_dashboard"], "scoped-viewer-fk")
        # Job carries the matching numeric template_id but no template_metadata FK: must not witness linkage.
        _link_job(shared, _org_ansible_id(org), link_fk=False)
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.get(self._detail_url(shared))
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_scoped_witness_must_match_the_resolved_uuid_not_merely_a_granted_one(self, api_client, org, shared):
        other_org = Organization.objects.create(name="Scoped Org Other")
        user = self._user_with_role(org, ["view_automation_dashboard"], "scoped-viewer-pair")
        other_role = _make_custom_role(["view_automation_dashboard"])
        other_role.give_permission(user, other_org)  # user is granted on both orgs
        org_uuid = _org_ansible_id(org)
        other_uuid = _org_ansible_id(other_org)
        # Jobs at the requested Controller org id, but stamped with the *other* granted org's ansible_id:
        # not a witness for this org, and not for the resolved pair either.
        _link_job(shared, other_uuid, controller_org_id=_CONTROLLER_ORG_ID, job_id=900002)
        api_client.force_authenticate(user)
        details = [(_CONTROLLER_ORG_ID, org.name, org_uuid), (_OTHER_CONTROLLER_ORG_ID, other_org.name, other_uuid)]
        p_conn, p_ids = self._scoped_patches(details)
        with p_conn, p_ids:
            response = api_client.get(self._detail_url(shared))
        assert response.status_code == status.HTTP_404_NOT_FOUND
        # A witness job carrying the resolved pair authorizes the request.
        _link_job(shared, org_uuid, controller_org_id=_CONTROLLER_ORG_ID, job_id=900003)
        p_conn, p_ids = self._scoped_patches(details)
        with p_conn, p_ids:
            response = api_client.get(self._detail_url(shared))
        assert response.status_code == status.HTTP_200_OK

    # ---- Write ----

    def test_scoped_put_writes_override_not_shared(self, api_client, org, shared):
        user = self._user_with_role(org, ["change_automation_dashboard"], "scoped-editor-1")
        _link_job(shared, _org_ansible_id(org))
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.put(
                self._detail_url(shared),
                {"time_taken_manually_execute_minutes": 100, "time_taken_create_automation_minutes": 200},
                format="json",
            )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["time_taken_manually_execute_minutes"] == 100
        shared.refresh_from_db()
        assert shared.time_taken_manually_execute_minutes == 30
        assert shared.time_taken_create_automation_minutes == 60
        override = TemplateMetadataOverride.objects.get(user=user, organization_ansible_id=_org_ansible_id(org))
        assert override.template_metadata == shared
        assert override.time_taken_manually_execute_minutes == 100

    def test_scoped_patch_null_clears_override_to_shared_fallback(self, api_client, org, shared):
        user = self._user_with_role(org, ["change_automation_dashboard"], "scoped-editor-2")
        _link_job(shared, _org_ansible_id(org))
        TemplateMetadataOverride.objects.create(
            user=user,
            organization_ansible_id=_org_ansible_id(org),
            template_metadata=shared,
            time_taken_manually_execute_minutes=15,
            time_taken_create_automation_minutes=45,
        )
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.patch(
                self._detail_url(shared), {"time_taken_manually_execute_minutes": None}, format="json"
            )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["time_taken_manually_execute_minutes"] == 30  # shared fallback
        assert response.json()["time_taken_create_automation_minutes"] == 45  # untouched override
        shared.refresh_from_db()
        assert shared.time_taken_manually_execute_minutes == 30

    def test_scoped_patch_requires_change_grant(self, api_client, org, shared):
        user = self._user_with_role(org, ["view_automation_dashboard"], "scoped-viewer-5")
        _link_job(shared, _org_ansible_id(org))
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.patch(
                self._detail_url(shared), {"time_taken_manually_execute_minutes": 100}, format="json"
            )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not TemplateMetadataOverride.objects.filter(user=user).exists()

    def test_scoped_patch_not_found_when_template_not_linked(self, api_client, org, shared):
        user = self._user_with_role(org, ["change_automation_dashboard"], "scoped-editor-3")
        api_client.force_authenticate(user)
        p_conn, p_ids = self._scoped_patches(self._details(org))
        with p_conn, p_ids:
            response = api_client.patch(
                self._detail_url(shared), {"time_taken_manually_execute_minutes": 100}, format="json"
            )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not TemplateMetadataOverride.objects.filter(user=user).exists()

    # ---- Parameter validation / scope rejection ----

    def test_scoped_malformed_organization_param_rejected(self, api_client, admin_user, shared):
        api_client.force_authenticate(admin_user)
        response = api_client.get(f"/api/v1/dashboard_reports/template_metadata/{shared.pk}/?organization=abc")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_scoped_bulk_update_rejected(self, api_client, admin_user):
        api_client.force_authenticate(admin_user)
        response = api_client.patch(
            f"/api/v1/dashboard_reports/template_metadata/?organization={_CONTROLLER_ORG_ID}",
            {"time_taken_manually_execute_minutes": 30},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_scoped_bulk_update_rejected_for_org_user(self, api_client, org, shared):
        user = self._user_with_role(org, ["change_automation_dashboard"], "scoped-editor-4")
        api_client.force_authenticate(user)
        response = api_client.patch(
            f"/api/v1/dashboard_reports/template_metadata/?organization={_CONTROLLER_ORG_ID}",
            {"time_taken_manually_execute_minutes": 30},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_scoped_defaults_rejected(self, api_client, admin_user):
        api_client.force_authenticate(admin_user)
        response = api_client.get(
            f"/api/v1/dashboard_reports/template_metadata/defaults/?organization={_CONTROLLER_ORG_ID}"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
