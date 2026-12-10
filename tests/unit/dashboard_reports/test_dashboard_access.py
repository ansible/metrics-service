"""Tests for the dashboard access scope helper.

Covers the scope triple reported by collection_status for each caller class:
Platform Admin, Platform Auditor, org-scoped roles, and unprivileged users.
"""

import pytest
from ansible_base.rbac.models import DABContentType, RoleDefinition
from django.contrib.auth import get_user_model
from django.test.utils import override_settings

from apps.core.models import Organization
from apps.dashboard_reports.access import ALL, NONE, ORGANIZATIONS, get_dashboard_access

User = get_user_model()


def _user(username: str):
    return User.objects.create_user(username=username, email=f"{username}@example.com", password="pw")


def _org(name: str):
    return Organization.objects.create(name=name)


def _org_admin_role() -> RoleDefinition:
    return RoleDefinition.objects.get(name="Organization Admin")


def _view_only_role(name: str = "Dashboard Viewer") -> RoleDefinition:
    with override_settings(ALLOW_SHARED_RESOURCE_CUSTOM_ROLES=True):
        return RoleDefinition.objects.create_from_permissions(
            name=name,
            permissions=["view_automation_dashboard"],
            content_type=DABContentType.objects.get_for_model(Organization),
        )


@pytest.mark.unit
@pytest.mark.django_db
class TestGetDashboardAccess:
    def test_superuser_gets_full_access(self):
        admin = User.objects.create_superuser(
            username="dash-admin", email="dash-admin@example.com", password="pw"
        )
        access = get_dashboard_access(admin, is_system_admin_or_auditor=True)
        assert (access.view_scope, access.change_scope, access.organizations) == (ALL, ALL, ())
        assert access.can_view_dashboard

    def test_platform_auditor_views_everything_changes_nothing(self):
        auditor = _user("dash-auditor")
        RoleDefinition.objects.get(name="Platform Auditor").give_global_permission(auditor)
        # The auditor bypass is conveyed via the is_platform_auditor property;
        # the viewset passes it in as is_system_admin_or_auditor.
        auditor.refresh_from_db()
        assert auditor.is_platform_auditor
        access = get_dashboard_access(auditor, is_system_admin_or_auditor=True)
        assert (access.view_scope, access.change_scope, access.organizations) == (ALL, NONE, ())
        assert access.can_view_dashboard

    def test_organization_admin_gets_view_and_change(self):
        user = _user("dash-org-admin")
        org = _org("Org Admin Org")
        _org_admin_role().give_permission(user, org)
        access = get_dashboard_access(user, is_system_admin_or_auditor=False)
        assert access.view_scope == ORGANIZATIONS
        assert access.change_scope == ORGANIZATIONS
        assert access.organizations == ({"id": org.id, "name": org.name, "can_change": True},)
        assert access.can_view_dashboard

    def test_custom_view_only_role_gets_view_without_change(self):
        user = _user("dash-viewer")
        org = _org("Viewer Org")
        _view_only_role().give_permission(user, org)
        access = get_dashboard_access(user, is_system_admin_or_auditor=False)
        assert access.view_scope == ORGANIZATIONS
        assert access.change_scope == NONE
        assert access.organizations == ({"id": org.id, "name": org.name, "can_change": False},)

    def test_mixed_organization_access(self):
        user = _user("dash-mixed")
        edit_org = _org("Mixed Edit Org")
        view_org = _org("Mixed View Org")
        _org_admin_role().give_permission(user, edit_org)
        _view_only_role("Dashboard Viewer Mixed").give_permission(user, view_org)
        access = get_dashboard_access(user, is_system_admin_or_auditor=False)
        assert access.view_scope == ORGANIZATIONS
        assert access.change_scope == ORGANIZATIONS
        assert access.organizations == (
            {"id": edit_org.id, "name": edit_org.name, "can_change": True},
            {"id": view_org.id, "name": view_org.name, "can_change": False},
        )

    def test_unprivileged_user_gets_nothing(self):
        user = _user("dash-none")
        access = get_dashboard_access(user, is_system_admin_or_auditor=False)
        assert (access.view_scope, access.change_scope, access.organizations) == (NONE, NONE, ())
        assert not access.can_view_dashboard

    def test_auditor_with_org_admin_role_edits_only_that_org(self):
        user = _user("dash-auditor-org-admin")
        org = _org("Auditor Org Admin Org")
        RoleDefinition.objects.get(name="Platform Auditor").give_global_permission(user)
        _org_admin_role().give_permission(user, org)
        access = get_dashboard_access(user, is_system_admin_or_auditor=True)
        assert access.view_scope == ALL
        assert access.change_scope == ORGANIZATIONS
        assert access.organizations == ({"id": org.id, "name": org.name, "can_change": True},)

    def test_as_response_fields_serializes_triple(self):
        user = _user("dash-fields")
        org = _org("Fields Org")
        _org_admin_role().give_permission(user, org)
        fields = get_dashboard_access(user, is_system_admin_or_auditor=False).as_response_fields()
        assert fields == {
            "dashboard_view_scope": "organizations",
            "dashboard_change_scope": "organizations",
            "dashboard_organizations": [{"id": org.id, "name": org.name, "can_change": True}],
        }
