import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ansible_base.rest_pagination import DefaultPaginator
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.mixins import CreateModelMixin, DestroyModelMixin, ListModelMixin, UpdateModelMixin
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from apps.dashboard_reports.awx_queries import fetch_organization_details_for_uuids
from apps.dashboard_reports.models import FilterSet
from apps.dashboard_reports.read_scope import ReadScope, ReadScopeKind, request_read_scope, resolve_change_scope
from apps.dashboard_reports.saved_report_scope import OrgCoverageKind, is_ui_replayable_filters, resolve_edit_coverage
from apps.dashboard_reports.serializers import FilterSetSerializer
from apps.tasks.utils import get_db_connection

logger = logging.getLogger(__name__)
_FILTER_SET_GONE = "Filter set no longer exists."

# AAP-103634 legacy behavior (flagged for product review): mutation now requires change
# permission; an auditor's global view alone is not a change grant.


@dataclass(frozen=True)
class _ChangeEditGate:
    """Request-scoped, verified organization edit scope for saved reports."""

    scope: ReadScope
    viewable_ids: frozenset[int] | None = None  # verified readable Controller org ids; None = unrestricted
    editable_ids: frozenset[int] | None = None  # verified editable Controller org ids
    reason: str | None = None  # set when the scope could not be verified (fail closed)


def _request_change_scope(request: Any) -> ReadScope:
    """Return the caller's change scope, resolving and caching it on the request."""
    cached = getattr(request, "_change_scope", None)
    if isinstance(cached, ReadScope):
        return cached
    scope = resolve_change_scope(getattr(request, "user", None))
    request._change_scope = scope
    return scope


def _verified_controller_ids(db_connection: Any, granted_ansible_ids: Sequence[Any]) -> frozenset[int]:
    """Map granted shared UUIDs to Controller org ids; rejects ambiguity and incomplete mappings."""
    details = fetch_organization_details_for_uuids(db_connection, granted_ansible_ids)
    missing = set(granted_ansible_ids) - {row[2] for row in details}
    if missing:
        raise ValueError(
            f"incomplete registry mapping for ansible_ids: {', '.join(str(u) for u in sorted(missing, key=str))}"
        )
    return frozenset(row[0] for row in details)


def _build_change_edit_gate(request: Any) -> _ChangeEditGate:
    scope = _request_change_scope(request)
    if scope.kind is ReadScopeKind.GLOBAL:
        # Global change bypasses the scoped checks entirely (no AWX lookup).
        return _ChangeEditGate(scope)
    if scope.kind is ReadScopeKind.NONE:
        return _ChangeEditGate(scope, frozenset(), frozenset(), "no change permission")
    try:
        connection = get_db_connection("awx")
        read_scope = request_read_scope(request)
        if read_scope.kind is ReadScopeKind.GLOBAL:
            viewable = None  # unrestricted reads; only explicitly bounded filters can pass
        elif read_scope.kind is ReadScopeKind.NONE:
            viewable = frozenset()
        else:
            viewable = _verified_controller_ids(connection, read_scope.organization_ansible_ids)
        editable = _verified_controller_ids(connection, scope.organization_ansible_ids)
        return _ChangeEditGate(scope, viewable, editable)
    except Exception as exc:
        # Fail closed if AWX is unavailable or the registry mapping is invalid.
        logger.exception("Failed to resolve the organization change scope")
        return _ChangeEditGate(scope, frozenset(), frozenset(), f"organization scope unavailable: {exc}")


def _change_edit_gate(request: Any) -> _ChangeEditGate:
    """Return the request's verified edit scope, resolving and caching it on the request (one lookup per request)."""
    cached = getattr(request, "_dashboard_change_edit_gate", None)
    if isinstance(cached, _ChangeEditGate):
        return cached
    gate = _build_change_edit_gate(request)
    request._dashboard_change_edit_gate = gate
    return gate


def _check_filters_allowed(gate: _ChangeEditGate, filters: Any, context: str) -> None:
    """Raise PermissionDenied unless ``filters`` cover only organizations the caller may edit."""
    if gate.scope.kind is ReadScopeKind.GLOBAL:
        return
    if gate.scope.kind is ReadScopeKind.NONE:
        # NONE: denied (pre-gate, auditors and view-only roles could mutate).
        raise PermissionDenied("You do not have permission to modify saved filter sets.")
    if gate.reason is not None or gate.editable_ids is None:
        raise PermissionDenied("Organization change scope could not be verified; refusing to modify saved filter sets.")
    if not is_ui_replayable_filters(filters):
        # Raw objects replay as unfiltered in the UI, so they cannot count as narrowing.
        raise PermissionDenied(
            f"Saved filter sets must store UI-replayable filters ({context}: expected a JSON string of an object"
            " mapping parameters to arrays of strings)."
        )
    coverage = resolve_edit_coverage(filters, gate.viewable_ids, gate.editable_ids)
    if coverage.kind is not OrgCoverageKind.RESOLVED:
        raise PermissionDenied(
            f"Saved filter sets may only cover organizations you can edit ({context}: {coverage.reason})."
        )


@extend_schema_view(
    list=extend_schema(
        summary="Get a list of filter sets from metrics service database (with pagination).",
        description="Returns a list of job templates from metrics service database.",
    ),
    create=extend_schema(
        summary="Create a filter set.",
        description="Create a new filter set object.",
        request=FilterSetSerializer,
    ),
    update=extend_schema(
        summary="Update a specific filter set by ID.",
        description="Update a specific filter set by ID.",
    ),
    partial_update=extend_schema(
        summary="Partially update a specific filter set by ID.",
        description="Partially update a specific filter set by ID.",
    ),
    destroy=extend_schema(
        summary="Delete a specific filter set by ID.",
        description="Delete a specific filter set record by ID.",
    ),
)
class FilterSetsViewSet(ListModelMixin, CreateModelMixin, UpdateModelMixin, DestroyModelMixin, GenericViewSet):
    """
    ViewSet for retrieving and modifying filter sets from metrics service database.

    Provides listing and updating filter sets' entries. This allows users
    (with correct permissions) to view and modify the filter sets as needed.

    Each user can only see and modify their own filter sets.
    Only one filter set per user can be marked as default.

    Mutations additionally require the change scope: GLOBAL bypasses organization checks, NONE is denied,
    and an organization-scoped grant may only persist filters covering verified-editable orgs;
    unresolved coverage is denied. Scoped writes must store UI-replayable filters (a JSON string of an
    object mapping parameters to arrays of strings). The stored (old) and effective new filters are both
    checked on update; deletion checks the stored filters.

    Listing additionally requires a dashboard read scope: a caller with no dashboard permission gets 403;
    authenticated view-only callers and global readers may list their own filter sets.

    Endpoints:
        GET    api/v1/dashboard_reports/filter_sets - list all filter sets (with pagination)
        POST   api/v1/dashboard_reports/filter_sets - create a new filter set entry
        PUT    api/v1/dashboard_reports/filter_sets/{id} - update a filter set entry
        PATCH  api/v1/dashboard_reports/filter_sets/{id} - partially update a filter set entry
        DELETE api/v1/dashboard_reports/filter_sets/{id} - delete a filter set entry

    Query Parameters:
        id (int): ID of the filter set entry to edit
        page (int): Page number for pagination
        page_size (int): Number of items per page for pagination
    """

    versioning_class = None  # Disable versioning for this viewset
    permission_classes = [IsAuthenticated]
    serializer_class = FilterSetSerializer
    pagination_class = DefaultPaginator

    def check_permissions(self, request: Request) -> None:
        """Require a dashboard read scope for list requests; other actions use the default checks."""
        super().check_permissions(request)
        if self.action == "list" and request_read_scope(request).kind is ReadScopeKind.NONE:
            raise PermissionDenied("You do not have permission to view saved filter sets.")

    def get_queryset(self) -> QuerySet[FilterSet]:
        """Return filter sets belonging to the currently authenticated user."""
        return FilterSet.objects.filter(user=self.request.user)

    def _locked_owner_rows(self, user: Any) -> list[FilterSet]:
        """Lock the caller's filter sets in the current transaction (owner-level lock, deterministic order)."""
        return list(FilterSet.objects.filter(user=user).select_for_update().order_by("pk"))

    def _clear_other_defaults(self, locked: list[FilterSet], exclude_pk: int | None = None) -> None:
        """Clear is_default on the approved locked defaults only; never a new unverified query."""
        ids = [fs.pk for fs in locked if fs.is_default and fs.pk != exclude_pk]
        if ids:
            # Rows locked in this transaction; concurrent inserted defaults hit the unique constraint instead.
            FilterSet.objects.filter(pk__in=ids).update(is_default=False)

    def _check_affected_defaults(self, gate: _ChangeEditGate, locked: list[FilterSet], exclude_pk: int | None) -> None:
        """Gate each locked default that would be cleared by the write, before any write happens."""
        for other in locked:
            if other.is_default and other.pk != exclude_pk:
                _check_filters_allowed(gate, other.filters, "affected default filter set")

    def _save_with_default_handling(
        self,
        serializer: FilterSetSerializer,
        gate: _ChangeEditGate,
        locked: list[FilterSet],
        exclude_pk: int | None = None,
    ) -> None:
        """Clear conflicting defaults (when the new one is marked default) and save.

        Callers must hold the owner-level lock and wrap this in a transaction; IntegrityError
        propagates so the caller can roll back and convert it to a ValidationError.
        """
        if serializer.validated_data.get("is_default", False):
            self._check_affected_defaults(gate, locked, exclude_pk=exclude_pk)
            self._clear_other_defaults(locked, exclude_pk=exclude_pk)
        serializer.save(user=self.request.user)

    def perform_create(self, serializer: FilterSetSerializer) -> None:
        """Create a filter set, clearing any existing default if the new one is marked default."""
        user = self.request.user
        gate = _change_edit_gate(self.request)
        new_filters = serializer.validated_data.get("filters")
        try:
            with transaction.atomic():
                # Owner-level lock: serializes the check → clear-default → save sequence per user.
                locked = self._locked_owner_rows(user)
                # Checks before writes.
                _check_filters_allowed(gate, new_filters, "new filters")
                self._save_with_default_handling(serializer, gate, locked, exclude_pk=None)
        except IntegrityError as exc:
            raise ValidationError({"is_default": "Unable to set this filter set as default."}) from exc

    def perform_update(self, serializer: FilterSetSerializer) -> None:
        """Update a filter set, clearing any existing default if the new one is marked default."""
        user = self.request.user
        gate = _change_edit_gate(self.request)
        try:
            with transaction.atomic():
                # Lock read: a stale pre-transaction read of the filters cannot pass the gate.
                locked = self._locked_owner_rows(user)
                instance = serializer.instance
                if not isinstance(instance, FilterSet):
                    raise NotFound(_FILTER_SET_GONE)
                locked_instance = next((fs for fs in locked if fs.pk == instance.pk), None)
                if locked_instance is None:
                    raise NotFound(_FILTER_SET_GONE)
                serializer.instance = locked_instance
                old_filters = locked_instance.filters
                if "filters" in serializer.validated_data:
                    new_filters = serializer.validated_data["filters"]
                else:
                    # PATCH may omit filters; the stored filters remain in effect.
                    new_filters = old_filters
                # Checks before writes: stored (old) filters and the effective new filters.
                _check_filters_allowed(gate, old_filters, "stored filters")
                if new_filters is not old_filters:
                    _check_filters_allowed(gate, new_filters, "new filters")
                self._save_with_default_handling(serializer, gate, locked, exclude_pk=locked_instance.pk)
        except IntegrityError as exc:
            raise ValidationError({"is_default": "Unable to set this filter set as default."}) from exc

    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """
        Deletes the filter set. (DELETE method)
        """
        instance = self.get_object()
        gate = _change_edit_gate(request)
        with transaction.atomic():
            locked = self._locked_owner_rows(request.user)
            locked_instance = next((fs for fs in locked if fs.pk == instance.pk), None)
            if locked_instance is None:
                raise NotFound(_FILTER_SET_GONE)
            # Checks before writes: a delete acts on the stored (old) filters.
            _check_filters_allowed(gate, locked_instance.filters, "stored filters")
            self.perform_destroy(locked_instance)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_destroy(self, instance: FilterSet) -> None:
        """Delete the filter set instance after logging the action."""
        logger.info(f"Deleting filter set with id {instance.id} and name {instance.name}")
        instance.delete()
