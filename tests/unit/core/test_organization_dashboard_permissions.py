"""Tests for the organization-scoped automation dashboard RBAC permissions.

The ``view_automation_dashboard`` and ``change_automation_dashboard`` permissions
are declared on ``Organization.Meta.permissions``. These tests lock in three
behaviours that matter for deployments:

- the permissions exist as ``shared.organization`` slugs so Gateway can import them,
- Organization Admin includes both, including after an upgrade refresh,
- customers may add the view permission to custom roles, but not the change one.
"""

import pytest
from ansible_base.rbac import permission_registry
from ansible_base.rbac.models import DABPermission, RoleDefinition
from ansible_base.rbac.validators import validate_permissions_for_model
from django.apps import apps
from rest_framework.exceptions import ValidationError

from apps.core.models import Organization

DASHBOARD_PERMISSIONS = {"view_automation_dashboard", "change_automation_dashboard"}
VIEW_PERMISSION_SLUG = "shared.view_automation_dashboard"


def _organization_content_type():
    return permission_registry.content_type_model.objects.get_for_model(Organization)


def _dashboard_permissions():
    return DABPermission.objects.filter(content_type=_organization_content_type(), codename__in=DASHBOARD_PERMISSIONS)


@pytest.mark.unit
@pytest.mark.django_db
class TestOrganizationDashboardPermissions:
    def test_permissions_are_exposed_as_shared_organization_slugs(self):
        """Gateway imports permissions by api_slug, so they must be shared.organization slugs."""
        slugs = set(_dashboard_permissions().values_list("api_slug", flat=True))
        assert slugs == {f"shared.{codename}" for codename in DASHBOARD_PERMISSIONS}

    def test_org_admin_includes_both_dashboard_permissions(self):
        codenames = set(RoleDefinition.objects.managed.org_admin.permissions.values_list("codename", flat=True))
        assert codenames >= DASHBOARD_PERMISSIONS

    def test_managed_role_refresh_restores_dashboard_permissions(self):
        """An Organization Admin created before the permissions existed gains them on migrate.

        This is the upgrade path: the role already exists, so only an
        ``update_perms=True`` refresh makes it match the current model permissions.
        """
        org_admin = RoleDefinition.objects.managed.org_admin
        removed = list(_dashboard_permissions())

        org_admin.permissions.remove(*removed)
        assert not org_admin.permissions.filter(codename__in=DASHBOARD_PERMISSIONS).exists()

        permission_registry.create_managed_roles(apps, update_perms=True)

        restored = set(
            org_admin.permissions.filter(codename__in=DASHBOARD_PERMISSIONS).values_list("codename", flat=True)
        )
        assert restored == DASHBOARD_PERMISSIONS

    def test_custom_role_may_include_view_permission(self):
        view_permission = DABPermission.objects.get(api_slug=VIEW_PERMISSION_SLUG)

        # Does not raise: shared-model view permissions are allowed in custom roles.
        validate_permissions_for_model([view_permission], _organization_content_type(), managed=False)

    @pytest.mark.parametrize(
        "codenames", [["change_automation_dashboard"], ["view_automation_dashboard", "change_automation_dashboard"]]
    )
    def test_custom_role_may_not_include_change_permission(self, codenames):
        permissions = list(
            DABPermission.objects.filter(content_type=_organization_content_type(), codename__in=codenames)
        )

        with pytest.raises(ValidationError):
            validate_permissions_for_model(permissions, _organization_content_type(), managed=False)
