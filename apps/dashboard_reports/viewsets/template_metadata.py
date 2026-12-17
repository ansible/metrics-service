"""ViewSet for retrieving and updating AWX job template metadata (time estimates)."""

import logging
import re
import uuid

from ansible_base.rbac.api.permissions import IsSystemAdminOrAuditor
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema, extend_schema_view, inline_serializer
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.mixins import RetrieveModelMixin, UpdateModelMixin
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from apps.dashboard_reports.awx_queries import fetch_organization_details_for_uuids
from apps.dashboard_reports.models import (
    DEFAULT_TIME_TAKEN_TO_CREATE_AUTOMATION_MINUTES,
    DEFAULT_TIME_TAKEN_TO_MANUALLY_EXECUTE_MINUTES,
    JobData,
    TemplateMetadata,
    TemplateMetadataOverride,
)
from apps.dashboard_reports.read_scope import (
    ReadScope,
    ReadScopeKind,
    request_read_scope,
    resolve_change_scope,
)
from apps.dashboard_reports.serializers import (
    TemplateMetadataBulkUpdateSerializer,
    TemplateMetadataDefaultsSerializer,
    TemplateMetadataSerializer,
)
from apps.tasks.utils import get_db_connection

logger = logging.getLogger(__name__)

_SCOPED_ORG_PARAM = "organization"
# Detail actions that may run against a user-specific, organization-scoped override.
_SCOPED_ACTIONS = frozenset({"retrieve", "update", "partial_update"})
_ORG_ID_RE = re.compile(r"[0-9]+")


def _scoped_org_id(request: Request) -> int | None:
    """Parse the optional ``?organization=<Controller org id>``; ``None`` when absent, 400 when malformed."""
    raw = request.query_params.get(_SCOPED_ORG_PARAM)
    if raw is None:
        return None
    text = str(raw).strip()
    if not _ORG_ID_RE.fullmatch(text):
        raise ValidationError({_SCOPED_ORG_PARAM: "Must be a positive integer (Controller organization ID)."})
    return int(text)


def _request_scope(request: Request, *, for_change: bool) -> ReadScope:
    """Return the caller's view/change scope, resolving and caching it on the request (mirrors filter sets)."""
    if not for_change:
        return request_read_scope(request)
    cached = getattr(request, "_change_scope", None)
    if isinstance(cached, ReadScope):
        return cached
    scope = resolve_change_scope(getattr(request, "user", None))
    request._change_scope = scope
    return scope


def _resolve_scoped_org_uuid(request: Request, org_id: int, shared: TemplateMetadata, *, for_change: bool) -> uuid.UUID:
    """
    Authorize the org and resolve the single ansible_id that keys this scoped request; fail closed.

    Organization-scoped callers must present an authoritative (Controller org id ↔ ansible_id) pair from
    the AWX resource registry restricted to their DAB grants; the witness job must carry exactly that
    resolved ansible_id — a merely granted UUID of a different org does not witness this org. Global
    callers (unrestricted) resolve the witness ansible_id from the jobs themselves; multiple witnessed
    ansible_ids are ambiguous and rejected rather than guessed.
    """
    scope = _request_scope(request, for_change=for_change)
    if scope.kind is ReadScopeKind.NONE:
        raise PermissionDenied("You do not have permission to access template metadata for this organization.")
    if scope.kind is ReadScopeKind.ORGANIZATIONS:
        try:
            connection = get_db_connection("awx")
            details = fetch_organization_details_for_uuids(connection, scope.organization_ansible_ids)
        except Exception as exc:
            # Fail closed if AWX is unavailable or the registry mapping is invalid/ambiguous.
            logger.exception("Failed to resolve the organization %s scope", "change" if for_change else "view")
            raise PermissionDenied("Organization scope could not be verified; refusing access.") from exc
        authorized = {row[2] for row in details if row[0] == org_id}
        if not authorized:
            raise PermissionDenied("You do not have permission to access template metadata for this organization.")
        if len(authorized) > 1:
            # The registry binds one Controller org to several ansible_ids; refuse to guess the override key.
            raise ValidationError(
                {_SCOPED_ORG_PARAM: f"Organization {org_id} maps to multiple ansible_ids; refusing to scope."}
            )
        org_uuid = next(iter(authorized))
        linked = JobData.objects.filter(
            template_metadata=shared,
            organization_id=org_id,
            organization_ansible_id=org_uuid,
        ).exists()
        if not linked:
            raise NotFound("Template metadata not found for this organization.")
        return org_uuid
    # GLOBAL: unrestricted grant; the witness jobs define the override key, which must be unambiguous.
    linked_ansible_ids = set(
        JobData.objects.filter(template_metadata=shared, organization_id=org_id)
        .exclude(organization_ansible_id__isnull=True)
        .values_list("organization_ansible_id", flat=True)
        .distinct()
    )
    if not linked_ansible_ids:
        raise NotFound("Template metadata not found for this organization.")
    if len(linked_ansible_ids) > 1:
        raise ValidationError(
            {_SCOPED_ORG_PARAM: f"Organization {org_id} witnesses multiple ansible_ids for this template."}
        )
    return next(iter(linked_ansible_ids))


def _effective_metadata(shared: TemplateMetadata, override: TemplateMetadataOverride | None) -> TemplateMetadata:
    """Unsaved snapshot: override fields win, null/absent override fields fall back to the shared row."""

    def _pick(field: str) -> int | None:
        if override is not None:
            value = getattr(override, field)
            if value is not None:
                return value
        return getattr(shared, field)

    return TemplateMetadata(
        template_id=shared.template_id,
        time_taken_manually_execute_minutes=_pick("time_taken_manually_execute_minutes"),
        time_taken_create_automation_minutes=_pick("time_taken_create_automation_minutes"),
    )


_SCOPED_ORG_PARAMETER = OpenApiParameter(
    name=_SCOPED_ORG_PARAM,
    type=OpenApiTypes.INT,
    location=OpenApiParameter.QUERY,
    required=False,
    description=(
        "Scope the request to a Controller organization (numeric ID). Requires view permission for GET and "
        "change permission for updates, granted to the organization via DAB; the template must be linked to "
        "jobs in that organization. Reads and writes apply to a user-specific override; nullable fields fall "
        "back to the shared values. The shared record is never modified by scoped requests."
    ),
)


@extend_schema_view(
    retrieve=extend_schema(
        summary="Get specific template metadata ID.",
        description="Returns a specific template metadata by ID. With ?organization=<ID>, returns the "
        "caller's effective values (user-specific override over the shared values).",
        parameters=[_SCOPED_ORG_PARAMETER],
    ),
    update=extend_schema(
        summary="Update a specific template metadata by ID.",
        description="Update a specific template metadata by ID. With ?organization=<ID>, writes the "
        "caller's user-specific override instead of the shared record.",
        parameters=[_SCOPED_ORG_PARAMETER],
    ),
    partial_update=extend_schema(
        summary="Partially update a specific template metadata by ID.",
        description="Partially update a specific template metadata by ID. With ?organization=<ID>, writes "
        "the caller's user-specific override instead of the shared record.",
        parameters=[_SCOPED_ORG_PARAMETER],
    ),
)
class TemplateMetadataViewSet(RetrieveModelMixin, UpdateModelMixin, GenericViewSet):
    """
    ViewSet for retrieving template metadata from metrics service database.

    Unscoped access is restricted to system admins and platform auditors and operates on the shared
    TemplateMetadata rows. Passing ``?organization=<Controller org numeric id>`` to the detail endpoints
    instead authorizes view (GET) or change (PUT/PATCH) on that organization via DAB, requires the target
    template to be linked to jobs collected for that organization (same Controller org id, via the job's
    ``template_metadata`` FK, carrying the ansible_id of the authoritative org pair for the caller's grant),
    and reads/writes a per-user, per-organization TemplateMetadataOverride. Nullable override
    fields fall back to the shared TemplateMetadata values. Scoped requests never modify the shared record,
    and the organization parameter is rejected on the bulk and defaults endpoints (scoped bulk is not
    supported).

    Endpoints:
        GET    api/v1/dashboard_reports/template_metadata/{id}/ - Get template metadata
        PUT    api/v1/dashboard_reports/template_metadata/{id}/ - Update template metadata
        PATCH  api/v1/dashboard_reports/template_metadata/{id}/ - Partially update template metadata
        PATCH  api/v1/dashboard_reports/template_metadata/ - Partially update ALL template metadata
        GET    api/v1/dashboard_reports/template_metadata/defaults/ - Get default time estimates
    """

    permission_classes = [IsSystemAdminOrAuditor]
    versioning_class = None
    pagination_class = None
    serializer_class = TemplateMetadataSerializer

    def check_permissions(self, request: Request) -> None:
        """Unscoped requests keep IsSystemAdminOrAuditor; scoped requests authenticate then authorize via DAB in the handler."""
        if _scoped_org_id(request) is not None:
            action = getattr(self, "action", None)
            if action not in _SCOPED_ACTIONS:
                raise ValidationError(
                    {_SCOPED_ORG_PARAM: "This endpoint does not support organization-scoped requests."}
                )
            if not (request.user and request.user.is_authenticated):
                self.permission_denied(request, message="Authentication credentials were not provided.")
            return
        return super().check_permissions(request)

    def get_queryset(self) -> QuerySet[TemplateMetadata]:
        """Return all TemplateMetadata records."""
        return TemplateMetadata.objects.all()

    def retrieve(self, request: Request, *args, **kwargs) -> Response:
        """Retrieve effective (override-over-shared) values for the scoped organization, else the shared row."""
        org_id = _scoped_org_id(request)
        if org_id is None:
            return super().retrieve(request, *args, **kwargs)
        shared, org_uuid = self._scoped_shared_for_request(request, org_id, for_change=False)
        override = self._scoped_override(request, org_uuid, shared)
        serializer = TemplateMetadataSerializer(_effective_metadata(shared, override))
        return Response(serializer.data)

    def update(self, request: Request, *args, **kwargs) -> Response:
        """Update the caller's scoped override, never the shared row; falls back to the unscoped update."""
        org_id = _scoped_org_id(request)
        if org_id is None:
            return super().update(request, *args, **kwargs)
        partial = kwargs.get("partial", False)
        shared, org_uuid = self._scoped_shared_for_request(request, org_id, for_change=True)
        # Validate against the shared instance for schema parity, but never persist to it.
        serializer = TemplateMetadataSerializer(shared, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        override = self._scoped_override(request, org_uuid, shared)
        if values:
            override = self._write_scoped_override(request, org_uuid, shared, override, values)
        return Response(TemplateMetadataSerializer(_effective_metadata(shared, override)).data)

    def _scoped_get_object(self, request: Request) -> TemplateMetadata:
        """Fetch the shared row by the DRF lookup field only; then check object permissions.

        Deliberately skips ``filter_queryset`` so query-string parameters (e.g. ``organization``) are never
        interpreted as model filters by filter backends.
        """
        queryset = self.get_queryset()
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        lookup_value = self.kwargs.get(lookup_url_kwarg)
        try:
            obj = queryset.filter(**{self.lookup_field: lookup_value}).first() if lookup_value is not None else None
        except (ValueError, DjangoValidationError):
            obj = None
        if obj is None:
            raise NotFound()
        self.check_object_permissions(request, obj)
        return obj

    def _scoped_shared_for_request(
        self, request: Request, org_id: int, *, for_change: bool
    ) -> tuple[TemplateMetadata, uuid.UUID]:
        """
        Authorize the org, fetch the shared row, and verify template-to-org job linkage; fail closed.

        The scoped request is only honored when a collected job witnesses this template (via the actual
        ``template_metadata`` FK) running in the requested Controller organization; for organization-scoped
        callers the job's ansible_id must be the single authoritative pair resolved for this org. Returns the
        shared row and that ansible_id (the override key).
        """
        shared = self._scoped_get_object(request)
        org_uuid = _resolve_scoped_org_uuid(request, org_id, shared, for_change=for_change)
        return shared, org_uuid

    def _scoped_override(
        self, request: Request, org_uuid: uuid.UUID, shared: TemplateMetadata
    ) -> TemplateMetadataOverride | None:
        """Fetch the caller's override for (user, org, template), if any."""
        return TemplateMetadataOverride.objects.filter(
            user=request.user,
            organization_ansible_id=org_uuid,
            template_metadata=shared,
        ).first()

    def _write_scoped_override(
        self,
        request: Request,
        org_uuid: uuid.UUID,
        shared: TemplateMetadata,
        override: TemplateMetadataOverride | None,
        values: dict,
    ) -> TemplateMetadataOverride:
        """Create or update the caller's override row with only the submitted fields."""
        with transaction.atomic():
            if override is None:
                try:
                    override, _ = TemplateMetadataOverride.objects.get_or_create(
                        user=request.user,
                        organization_ansible_id=org_uuid,
                        template_metadata=shared,
                    )
                except IntegrityError:
                    # Concurrent first write won the unique constraint; update that row.
                    override = TemplateMetadataOverride.objects.get(
                        user=request.user,
                        organization_ansible_id=org_uuid,
                        template_metadata=shared,
                    )
            update_fields = list(values)
            for field, value in values.items():
                setattr(override, field, value)
            override.save(update_fields=[*update_fields, "modified"])
        return override

    @extend_schema(
        operation_id="dashboard_reports_template_metadata_partial_update_all",
        summary="Partially update all template metadata.",
        description=(
            "Applies the given time estimates (minutes) to every template metadata record, overwriting existing "
            "values. Only the provided fields are changed. Null values are not allowed."
        ),
        extensions={"x-ai-description": "Partially update the time estimates of all template metadata records"},
        request=TemplateMetadataBulkUpdateSerializer,
        responses=inline_serializer(
            "TemplateMetadataUpdateAllResponse",
            {"updated": serializers.IntegerField(help_text="Number of template metadata records updated")},
        ),
    )
    def partial_update_all(self, request: Request) -> Response:
        """Apply the given time estimates to all template metadata records."""
        serializer = TemplateMetadataBulkUpdateSerializer(
            data=request.data, partial=True, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        if not values:
            return Response({"detail": "Provide at least one time estimate field."}, status=status.HTTP_400_BAD_REQUEST)
        updated = self.get_queryset().update(**values, modified=timezone.now(), modified_by=request.user)
        return Response({"updated": updated})

    @extend_schema(
        operation_id="dashboard_reports_template_metadata_defaults",
        summary="Get default template time estimates.",
        description=(
            "Returns the default time estimates (minutes) for manual execution and automation creation. "
            "These are suggested values shown when setting time estimates for all templates."
        ),
        extensions={"x-ai-description": "Get the default manual execution and automation creation time estimates"},
        responses=TemplateMetadataDefaultsSerializer,
    )
    @action(detail=False, methods=["get"], url_path="defaults", serializer_class=TemplateMetadataDefaultsSerializer)
    def defaults(self, request: Request) -> Response:
        """Return the default time estimates for template metadata."""
        serializer = self.get_serializer(
            {
                "time_taken_manually_execute_minutes": DEFAULT_TIME_TAKEN_TO_MANUALLY_EXECUTE_MINUTES,
                "time_taken_create_automation_minutes": DEFAULT_TIME_TAKEN_TO_CREATE_AUTOMATION_MINUTES,
            }
        )
        return Response(serializer.data)
