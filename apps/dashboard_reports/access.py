"""Dashboard access scope helpers.

Computes what the calling user may do with the automation dashboard so the
API can report it (collection_status). Report data endpoints do not enforce
this yet; org scoping there lands separately.
"""

from dataclasses import dataclass

from ansible_base.rbac.evaluations import has_super_permission

from apps.core.models import Organization

VIEW_PERMISSION = "view_automation_dashboard"
CHANGE_PERMISSION = "change_automation_dashboard"

ALL = "all"
ORGANIZATIONS = "organizations"
NONE = "none"
SCOPE_CHOICES = (ALL, ORGANIZATIONS, NONE)


@dataclass(frozen=True)
class DashboardAccess:
    """The caller's dashboard scope, as reported by collection_status.

    ``organizations`` enumerates the limited side: when viewing is unrestricted
    (``view_scope`` is ``all``) it lists only the organizations the caller can
    change individually (every entry has ``can_change: true``); an empty list
    does not limit view access (a view-only Platform Auditor can view every
    organization and gets ``[]``). When viewing is org-scoped it lists every
    viewable organization with per-organization ``can_change``. It is empty
    when both scopes are unrestricted, or nothing is held anywhere.
    """

    view_scope: str
    change_scope: str
    organizations: tuple[dict[str, object], ...]

    @property
    def can_view_dashboard(self) -> bool:
        """True when the caller may see the dashboard at all."""
        return self.view_scope != NONE

    def as_response_fields(self) -> dict[str, object]:
        """Serialize the access triple for API responses."""
        return {
            "dashboard_view_scope": self.view_scope,
            "dashboard_change_scope": self.change_scope,
            "dashboard_organizations": list(self.organizations),
        }


def get_dashboard_access(user, *, is_system_admin_or_auditor: bool) -> DashboardAccess:
    """Return the caller's dashboard scope.

    Platform Admin (superuser) and Platform Auditor keep their current access:
    admin views and edits everything, auditor views everything but edits
    nothing. Everyone else is scoped by the org permissions
    ``view_automation_dashboard`` / ``change_automation_dashboard`` (the
    Organization Admin managed role includes both; custom roles may grant
    view only). Change implies view for listing: an org the caller may edit
    but not view still belongs to their dashboard.
    """
    if user.is_superuser:
        return DashboardAccess(ALL, ALL, ())

    # DAB's auditor bypass matches the literal 'view' action only, not the
    # custom dashboard permission, so auditors are preserved explicitly here.
    view_all = is_system_admin_or_auditor or has_super_permission(user, VIEW_PERMISSION)
    change_all = has_super_permission(user, CHANGE_PERMISSION)
    # Change implies view also at the global level: dashboard editors must be
    # able to open the dashboard they edit.
    view_all = view_all or change_all

    view_ids = set() if view_all else set(Organization.access_qs(user, VIEW_PERMISSION).values_list("id", flat=True))
    change_ids = (
        set() if change_all else set(Organization.access_qs(user, CHANGE_PERMISSION).values_list("id", flat=True))
    )
    view_ids |= change_ids

    view_scope = ALL if view_all else (ORGANIZATIONS if view_ids else NONE)
    change_scope = ALL if change_all else (ORGANIZATIONS if change_ids else NONE)

    # Nothing to enumerate: full view with no org-specific edits (e.g. auditor).
    if view_scope == ALL and change_scope in (ALL, NONE):
        return DashboardAccess(view_scope, change_scope, ())

    # List the limited side; an unlimited change side needs no enumeration.
    listed = view_ids if change_all else (change_ids if view_all else view_ids)
    organizations = tuple(
        {"id": org_id, "name": name, "can_change": change_all or org_id in change_ids}
        for org_id, name in Organization.objects.filter(pk__in=listed).order_by("name", "id").values_list("id", "name")
    )
    return DashboardAccess(view_scope, change_scope, organizations)
