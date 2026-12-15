"""Default-deny read scope for dashboard report querysets.

GLOBAL: unfiltered. ORGANIZATIONS: rows for the caller's org ansible_ids. NONE: empty (default).
"""

import enum
import uuid
from dataclasses import dataclass
from typing import Any

from ansible_base.rbac.evaluations import has_super_permission
from ansible_base.resource_registry.models import Resource
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet

from apps.core.models import Organization
from apps.dashboard_reports.awx_queries import fetch_allowed_organization_ids

GLOBAL_VIEW_CODENAME = "view"
ORG_VIEW_CODENAME = "view_automation_dashboard"
CHANGE_CODENAME = "change_automation_dashboard"


class ReadScopeKind(enum.StrEnum):
    """Read scope kind; ``NONE`` is the default-deny value."""

    GLOBAL = "global"
    ORGANIZATIONS = "organizations"
    NONE = "none"


@dataclass(frozen=True)
class ReadScope:
    """Resolved read scope. Constructing one without arguments is default-deny."""

    kind: ReadScopeKind = ReadScopeKind.NONE
    organization_ansible_ids: tuple[uuid.UUID, ...] = ()


def _is_authenticated(user) -> bool:
    return user is not None and not isinstance(user, AnonymousUser) and getattr(user, "is_authenticated", False)


def _org_ids(user, *codenames) -> list[int]:
    ids: set[int] = set()
    for codename in codenames:
        ids.update(Organization.access_qs(user, codename).values_list("id", flat=True))
    return sorted(ids)


def _ansible_ids(org_ids) -> tuple[uuid.UUID, ...]:
    if not org_ids:
        return ()
    content_type = ContentType.objects.get_for_model(Organization)
    return tuple(
        Resource.objects.filter(
            content_type=content_type, object_id__in=[str(org_id) for org_id in org_ids]
        ).values_list("ansible_id", flat=True)
    )


def _resolve_org_scope(user, *codenames) -> ReadScope:
    ansible_ids = _ansible_ids(_org_ids(user, *codenames))
    if not ansible_ids:
        # Orgs are visible but have no shared ansible_id yet; rows store the shared id, so deny.
        return ReadScope()
    return ReadScope(ReadScopeKind.ORGANIZATIONS, ansible_ids)


def resolve_read_scope(user) -> ReadScope:
    """Resolve the read scope for ``user``, defaulting to deny."""
    if not _is_authenticated(user):
        return ReadScope()
    # Mirror IsSystemAdminOrAuditor's safe-method check so global reads keep their semantics.
    if has_super_permission(user, GLOBAL_VIEW_CODENAME):
        return ReadScope(ReadScopeKind.GLOBAL)
    # Explicit global change implies global view (Hunter #660).
    if has_super_permission(user, CHANGE_CODENAME):
        return ReadScope(ReadScopeKind.GLOBAL)
    # Change implies view at the org level too.
    return _resolve_org_scope(user, ORG_VIEW_CODENAME, CHANGE_CODENAME)


def resolve_change_scope(user) -> ReadScope:
    """Resolve the change scope for ``user``; change never derives from view."""
    if not _is_authenticated(user):
        return ReadScope()
    if has_super_permission(user, CHANGE_CODENAME):
        return ReadScope(ReadScopeKind.GLOBAL)
    return _resolve_org_scope(user, CHANGE_CODENAME)


_UNSET = object()


def request_read_scope(request: Any) -> ReadScope:
    """Return the caller's read scope, resolving and caching it on the request."""
    cached = getattr(request, "_read_scope", None)
    if isinstance(cached, ReadScope):
        return cached
    scope = resolve_read_scope(getattr(request, "user", None))
    request._read_scope = scope
    return scope


def allowed_organization_ids_for_request(request: Any, db_connection: Any) -> list[int] | None:
    """Controller org IDs for the caller: ``None`` = global, ``[]`` = deny."""
    cached = getattr(request, "_allowed_organization_ids", _UNSET)
    if cached is None or isinstance(cached, list):
        return cached
    scope = request_read_scope(request)
    if scope.kind is ReadScopeKind.GLOBAL:
        ids: list[int] | None = None
    elif scope.kind is ReadScopeKind.NONE:
        ids = []
    else:
        ids = fetch_allowed_organization_ids(db_connection, scope.organization_ansible_ids)
    request._allowed_organization_ids = ids
    return ids


def apply_read_scope[QS: QuerySet](queryset: QS, scope: ReadScope) -> QS:
    """Apply ``scope`` to ``queryset``, returning an empty queryset when access is denied."""
    if scope.kind is ReadScopeKind.GLOBAL:
        return queryset
    if scope.kind is ReadScopeKind.ORGANIZATIONS and scope.organization_ansible_ids:
        return queryset.filter(organization_ansible_id__in=scope.organization_ansible_ids)
    return queryset.none()
