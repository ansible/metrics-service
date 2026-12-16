"""Integration tests for org-scoped write enforcement on saved filter sets (real DAB grants, temp AWX PG tables)."""

import json
import uuid
from unittest.mock import patch

import pytest
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import DABPermission, RoleDefinition
from ansible_base.resource_registry.models import Resource
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.urls import reverse
from rest_framework.test import APIClient

from apps.core.models import Organization
from apps.dashboard_reports.models import FilterSet

User = get_user_model()

# AWX organization ids used in the temporary AWX tables.
AWX_ORG_A, AWX_ORG_B = 1, 2

# The UI stores filters as a JSON string of an object mapping parameters to arrays of strings.
FILTERS_A = {"organization": ["1"], "period": ["last_30_days"], "tz": ["UTC"]}
FILTERS_B = {"organization": ["2"], "period": ["last_30_days"], "tz": ["UTC"]}
FILTERS_B_ALT = {"organization": ["2"], "period": ["last_7_days"], "tz": ["UTC"]}
FILTERS_A_AND_B = {"organization": ["1", "2"], "period": ["last_30_days"], "tz": ["UTC"]}
FILTERS_ALL = {"select_all_organization": ["true"], "period": ["last_30_days"], "tz": ["UTC"]}

TEMP_TABLES = [
    "CREATE TEMP TABLE IF NOT EXISTS main_organization (id integer PRIMARY KEY, name text NOT NULL)",
]
TEMP_TABLE_NAMES = ["main_organization"]


@pytest.fixture(autouse=True)
def managed_roles(db):
    permission_registry.create_managed_roles(apps)


@pytest.fixture
def org_a(db):
    return Organization.objects.create(name="WriteScope Org A")


@pytest.fixture
def org_b(db):
    return Organization.objects.create(name="WriteScope Org B")


def shared_uuid(org):
    return Resource.objects.get(
        content_type=ContentType.objects.get_for_model(Organization), object_id=str(org.pk)
    ).ansible_id


def make_custom_role(codenames):
    ct = permission_registry.content_type_model.objects.get_for_model(Organization)
    rd = RoleDefinition.objects.create(name=f"WriteScope Custom {uuid.uuid4().hex[:8]}", content_type=ct, managed=False)
    rd.permissions.add(*DABPermission.objects.filter(content_type=ct, codename__in=codenames))
    return rd


@pytest.fixture
def awx_tables(db, org_a, org_b):
    uuid_a, uuid_b = shared_uuid(org_a), shared_uuid(org_b)
    # TEMP copy of the registry (constraints excluded) so both ORM reads and the AWX-side join resolve.
    main_ct, _ = ContentType.objects.get_or_create(app_label="main", model="organization")
    with connection.cursor() as cursor:
        for statement in TEMP_TABLES:
            cursor.execute(statement)
        for table in TEMP_TABLE_NAMES:
            cursor.execute(f"DELETE FROM {table}")  # noqa: S608 table names from the hardcoded list above
        cursor.execute(
            "SELECT table_schema FROM information_schema.tables "
            "WHERE table_name = 'dab_resource_registry_resource' "
            "AND table_schema NOT IN ('pg_catalog', 'information_schema') ORDER BY 1 LIMIT 1"
        )
        schema = cursor.fetchone()[0]
        cursor.execute(
            f"CREATE TEMP TABLE dab_resource_registry_resource "
            f'(LIKE "{schema}".dab_resource_registry_resource INCLUDING IDENTITY INCLUDING DEFAULTS EXCLUDING CONSTRAINTS)'
        )
        cursor.execute(
            f'INSERT INTO dab_resource_registry_resource SELECT * FROM "{schema}".dab_resource_registry_resource'  # noqa: S608 schema discovered from information_schema
        )
        cursor.execute(
            "INSERT INTO dab_resource_registry_resource (object_id, service_id, ansible_id, content_type_id, is_partially_migrated) "
            "VALUES (%s, %s, %s, %s, false), (%s, %s, %s, %s, false)",
            [str(AWX_ORG_A), uuid.uuid4(), uuid_a, main_ct.id, str(AWX_ORG_B), uuid.uuid4(), uuid_b, main_ct.id],
        )
        cursor.execute(
            "INSERT INTO main_organization VALUES (%s, 'AWX Org A'), (%s, 'AWX Org B')",
            [AWX_ORG_A, AWX_ORG_B],
        )
    return connection


@pytest.fixture
def awx_connection(awx_tables):
    with patch("apps.dashboard_reports.viewsets.filter_sets.get_db_connection", return_value=awx_tables):
        yield awx_tables


@pytest.fixture
def view_only_user(db, org_a):
    user = User.objects.create_user(
        username="writescope-view-only",
        email="writescope-view-only@example.com",
        password="pw",  # noqa: S106
    )
    make_custom_role(["view_automation_dashboard"]).give_permission(user, org_a)
    return user


@pytest.fixture
def mixed_user(db, org_a, org_b):
    # DAB-supported grants: view-only custom role on A (view+change via Organization Admin) on B.
    user = User.objects.create_user(
        username="writescope-mixed",
        email="writescope-mixed@example.com",
        password="pw",  # noqa: S106
    )
    make_custom_role(["view_automation_dashboard"]).give_permission(user, org_a)
    RoleDefinition.objects.get(name="Organization Admin").give_permission(user, org_b)
    return user


@pytest.fixture
def other_user(db):
    return User.objects.create_user(
        username="writescope-other",
        email="writescope-other@example.com",
        password="pw",  # noqa: S106
    )


@pytest.fixture
def view_only_client(view_only_user):
    client = APIClient()
    client.force_authenticate(user=view_only_user)
    return client


@pytest.fixture
def mixed_client(mixed_user):
    client = APIClient()
    client.force_authenticate(user=mixed_user)
    return client


def seed_filter_set(user, name, filters, is_default=False):
    return FilterSet.objects.create(user=user, name=name, filters=json.dumps(filters), is_default=is_default)


def create_payload(name, filters, is_default=False):
    return {"name": name, "filters": json.dumps(filters), "is_default": is_default}


@pytest.mark.integration
@pytest.mark.django_db
class TestViewOnlyWriteScope:
    url = reverse("v1:filter_sets-list")

    def test_post_forbidden_db_unchanged(self, view_only_client, view_only_user, awx_connection):
        response = view_only_client.post(self.url, create_payload("Nope", FILTERS_A, is_default=True), format="json")
        assert response.status_code == 403
        assert FilterSet.objects.filter(user=view_only_user).count() == 0

    def test_put_patch_delete_forbidden_db_and_default_unchanged(
        self, view_only_client, view_only_user, awx_connection
    ):
        fs = seed_filter_set(view_only_user, "Mine", FILTERS_A, is_default=True)

        put = view_only_client.put(
            reverse("v1:filter_sets-detail", kwargs={"pk": fs.pk}),
            create_payload("Renamed", FILTERS_A),
            format="json",
        )
        patch = view_only_client.patch(
            reverse("v1:filter_sets-detail", kwargs={"pk": fs.pk}),
            {"filters": json.dumps(FILTERS_A_AND_B)},
            format="json",
        )
        delete = view_only_client.delete(reverse("v1:filter_sets-detail", kwargs={"pk": fs.pk}))
        post = view_only_client.post(self.url, create_payload("Second", FILTERS_A, is_default=True), format="json")

        assert put.status_code == 403
        assert patch.status_code == 403
        assert delete.status_code == 403
        assert post.status_code == 403
        fs.refresh_from_db()
        assert fs.name == "Mine"
        assert fs.filters == json.dumps(FILTERS_A)
        assert fs.is_default is True
        assert FilterSet.objects.filter(user=view_only_user).count() == 1


@pytest.mark.integration
@pytest.mark.django_db
class TestMixedViewEditWriteScope:
    url = reverse("v1:filter_sets-list")

    def test_post_patch_delete_b_only_succeeds(self, mixed_client, mixed_user, awx_connection):
        created = mixed_client.post(self.url, create_payload("B Set", FILTERS_B), format="json")
        assert created.status_code == 201
        fs = FilterSet.objects.get(user=mixed_user, name="B Set")

        patched = mixed_client.patch(
            reverse("v1:filter_sets-detail", kwargs={"pk": fs.pk}),
            {"filters": json.dumps(FILTERS_B_ALT)},
            format="json",
        )
        assert patched.status_code == 200

        deleted = mixed_client.delete(reverse("v1:filter_sets-detail", kwargs={"pk": fs.pk}))
        assert deleted.status_code == 204
        assert not FilterSet.objects.filter(pk=fs.pk).exists()

    @pytest.mark.parametrize("filters", [FILTERS_A, FILTERS_A_AND_B, {}, FILTERS_ALL])
    def test_post_viewable_only_unfiltered_or_spanning_rejected(
        self, mixed_client, mixed_user, awx_connection, filters
    ):
        response = mixed_client.post(self.url, create_payload("Bad", filters), format="json")
        assert response.status_code == 403
        assert FilterSet.objects.filter(user=mixed_user).count() == 0

    @pytest.mark.parametrize("method", ["patch", "put"])
    def test_update_a_only_to_b_rejected_and_unchanged(self, mixed_client, mixed_user, awx_connection, method):
        fs = seed_filter_set(mixed_user, "A Set", FILTERS_A)
        url = reverse("v1:filter_sets-detail", kwargs={"pk": fs.pk})
        payload = create_payload("A Set", FILTERS_B) if method == "put" else {"filters": json.dumps(FILTERS_B)}
        response = getattr(mixed_client, method)(url, payload, format="json")
        assert response.status_code == 403
        fs.refresh_from_db()
        assert fs.filters == json.dumps(FILTERS_A)

    def test_raw_object_filters_rejected_and_unchanged(self, mixed_client, mixed_user, awx_connection):
        # Raw objects replay as unfiltered in the UI, so scoped writes must reject them.
        fs = FilterSet.objects.create(user=mixed_user, name="Raw", filters=FILTERS_B, is_default=True)
        url = reverse("v1:filter_sets-detail", kwargs={"pk": fs.pk})
        patched = mixed_client.patch(url, {"filters": json.dumps(FILTERS_B_ALT)}, format="json")
        posted = mixed_client.post(
            self.url, {"name": "Raw Post", "filters": FILTERS_B, "is_default": False}, format="json"
        )
        assert patched.status_code == 403
        assert posted.status_code == 403
        fs.refresh_from_db()
        assert fs.name == "Raw"
        assert fs.filters == FILTERS_B
        assert fs.is_default is True
        assert FilterSet.objects.filter(user=mixed_user).count() == 1

    def test_set_default_denied_when_old_default_non_editable_no_side_effects(
        self, mixed_client, mixed_user, awx_connection
    ):
        old_default = seed_filter_set(mixed_user, "A Default", FILTERS_A, is_default=True)
        fs_b = seed_filter_set(mixed_user, "B Set", FILTERS_B, is_default=False)

        patched = mixed_client.patch(
            reverse("v1:filter_sets-detail", kwargs={"pk": fs_b.pk}),
            {"is_default": True},
            format="json",
        )
        created = mixed_client.post(self.url, create_payload("B Default", FILTERS_B, is_default=True), format="json")

        assert patched.status_code == 403
        assert created.status_code == 403
        old_default.refresh_from_db()
        fs_b.refresh_from_db()
        assert old_default.is_default is True
        assert fs_b.is_default is False
        assert old_default.filters == json.dumps(FILTERS_A)
        assert fs_b.filters == json.dumps(FILTERS_B)
        assert FilterSet.objects.filter(user=mixed_user).count() == 2

    def test_other_users_filter_set_inaccessible_and_unchanged(self, mixed_client, other_user, awx_connection):
        fs = seed_filter_set(other_user, "Theirs", FILTERS_B)
        url = reverse("v1:filter_sets-detail", kwargs={"pk": fs.pk})

        patched = mixed_client.patch(url, {"filters": json.dumps(FILTERS_B_ALT)}, format="json")
        put = mixed_client.put(url, create_payload("Renamed", FILTERS_B), format="json")
        deleted = mixed_client.delete(url)

        assert patched.status_code == 404
        assert put.status_code == 404
        assert deleted.status_code == 404
        fs.refresh_from_db()
        assert fs.name == "Theirs"
        assert fs.filters == json.dumps(FILTERS_B)

    def test_revocation_of_change_grant_denies_writes(self, mixed_client, mixed_user, org_b, awx_connection):
        before = mixed_client.post(self.url, create_payload("B Set", FILTERS_B), format="json")
        assert before.status_code == 201

        RoleDefinition.objects.get(name="Organization Admin").remove_permission(mixed_user, org_b)

        after = mixed_client.post(self.url, create_payload("B Set 2", FILTERS_B), format="json")
        assert after.status_code == 403
        assert FilterSet.objects.filter(user=mixed_user).count() == 1


@pytest.mark.integration
@pytest.mark.django_db
class TestListReadScope:
    url = reverse("v1:filter_sets-list")

    def test_view_only_lists_exactly_own_filter_set(self, view_only_client, view_only_user, other_user):
        own = seed_filter_set(view_only_user, "Mine", FILTERS_A)
        seed_filter_set(other_user, "Theirs", FILTERS_A)

        response = view_only_client.get(self.url)

        assert response.status_code == 200
        assert response.data["count"] == 1
        assert [entry["id"] for entry in response.data["results"]] == [own.pk]

    def test_authenticated_user_without_dashboard_permission_denied(self, other_user):
        seed_filter_set(other_user, "Theirs", FILTERS_A)
        client = APIClient()
        client.force_authenticate(user=other_user)

        response = client.get(self.url)

        assert response.status_code == 403
