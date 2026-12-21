"""ViewSet for dashboard collection status."""

import json
import logging
import uuid

import psycopg
from ansible_base.rbac.api.permissions import IsSystemAdminOrAuditor
from ansible_base.resource_registry.models import Resource
from django.contrib.contenttypes.models import ContentType
from django.db import InterfaceError as DjangoInterfaceError
from django.db import OperationalError as DjangoOperationalError
from django.db.models import Q
from drf_spectacular.utils import extend_schema, extend_schema_view, inline_serializer
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from apps.analytics.source_settings import dashboard_from_parquet
from apps.core.models import Organization
from apps.dashboard_reports.awx_queries import fetch_organization_details_for_uuids
from apps.dashboard_reports.models import JobData
from apps.dashboard_reports.read_scope import ReadScope, ReadScopeKind, request_read_scope
from apps.dynamic_settings.models import Setting
from apps.tasks.models import Task, TaskExecution
from apps.tasks.task_groups import get_feature_enabled_from_db
from apps.tasks.utils import get_db_connection

logger = logging.getLogger(__name__)

CHANGE_ORG_CODENAME = "change_automation_dashboard"

_SCOPE_LABELS = {
    ReadScopeKind.GLOBAL: "global",
    ReadScopeKind.ORGANIZATIONS: "organization",
    ReadScopeKind.NONE: "none",
}


def _change_grant_ansible_ids(user) -> set[uuid.UUID]:
    """Ansible IDs of DAB organizations where ``user`` holds change_automation_dashboard."""
    org_ids = list(Organization.access_qs(user, CHANGE_ORG_CODENAME).values_list("id", flat=True))
    if not org_ids:
        return set()
    content_type = ContentType.objects.get_for_model(Organization)
    return set(
        Resource.objects.filter(content_type=content_type, object_id__in=[str(org_id) for org_id in org_ids])
        .values_list("ansible_id", flat=True)
        .iterator()
    )


# Expected backend failures for org access lookup; anything else is a bug and stays a 500.
_EXPECTED_ACCESS_ERRORS = (
    DjangoOperationalError,
    DjangoInterfaceError,
    psycopg.OperationalError,
    psycopg.InterfaceError,
    ValueError,
)


def _organization_access(request: Request, scope: ReadScope) -> list[dict]:
    """Per-organization view/edit access; [] for GLOBAL/NONE or expected backend/mapping failures."""
    if scope.kind is not ReadScopeKind.ORGANIZATIONS:
        return []
    try:
        db_connection = get_db_connection("awx")
        editable_ids = _change_grant_ansible_ids(request.user)
        return [
            {"id": org_id, "name": name, "can_edit": ansible_id in editable_ids}
            for org_id, name, ansible_id in fetch_organization_details_for_uuids(
                db_connection, scope.organization_ansible_ids
            )
        ]
    except _EXPECTED_ACCESS_ERRORS:
        logger.exception("Failed to resolve organization access for collection status")
        return []


@extend_schema_view(
    create=extend_schema(
        summary="Toggle the show_leaderboard feature flag.",
        description="Sets the runtime-toggleable show_leaderboard setting. Requires system admin or auditor "
        "permissions. Takes effect immediately without a service restart.",
        request=inline_serializer(
            name="DashboardCollectionPostRequest",
            fields={
                "show_leaderboard": serializers.BooleanField(),
            },
        ),
        responses={
            200: inline_serializer(
                name="DashboardCollectionPostResponse",
                fields={
                    "show_leaderboard": serializers.BooleanField(),
                },
            ),
        },
    ),
    list=extend_schema(
        summary="Return dashboard collection feature flag status and task state.",
        description="When enabled is false, next_run, initial_collection_status and min_collection_timestamp are null. initial_collection_status reflects the status of the one-shot initial collection task: 'pending', 'running', 'completed', 'failed' or 'canceled'.",
        responses={
            200: inline_serializer(
                name="DashboardCollectionListResponse",
                fields={
                    "enabled": serializers.BooleanField(),
                    "next_run": serializers.CharField(allow_null=True),
                    "last_sync": serializers.DateTimeField(allow_null=True),
                    "initial_collection_status": serializers.CharField(allow_null=True),
                    "min_collection_timestamp": serializers.DateTimeField(allow_null=True),
                    "show_leaderboard": serializers.BooleanField(),
                    "show_dashboard": serializers.BooleanField(),
                    "scope": serializers.ChoiceField(choices=["global", "organization", "none"]),
                    "organizations": inline_serializer(
                        name="DashboardCollectionOrganizationAccess",
                        many=True,
                        fields={
                            "id": serializers.IntegerField(),
                            "name": serializers.CharField(allow_null=True),
                            "can_edit": serializers.BooleanField(),
                        },
                    ),
                },
            ),
        },
    ),
)
class DashboardCollectionStatusViewSet(ViewSet):
    """Returns the enabled state and task status for the dashboard reports collection pipeline."""

    # User must be authenticated
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _get_latest_completed_hourly_sync() -> TaskExecution | None:
        """Return the last execution that actually projected dashboard jobs."""
        # Tracks sync_dashboard_job_records (JobData), not sync_dashboard_host_summaries:
        # the latter can silently skip records with no retry (see docs/dashboard-sync.md
        # "Ordering constraint"), so a completed run there doesn't guarantee fresh data.
        latest = None
        try:
            writers = Q(task__function_name="sync_dashboard_job_records")
            if dashboard_from_parquet():
                # A successful Parquet export can have dashboard collection disabled.
                writers |= Q(task__function_name="collect_parquet_window", result_data__has_key="dashboard")
            latest = TaskExecution.objects.filter(writers, status="completed").latest("completed_at")
        except TaskExecution.DoesNotExist:
            logger.debug("No sync found")
        return latest

    def create(self, request: Request, *args, **kwargs) -> Response:
        is_system_admin_or_auditor = IsSystemAdminOrAuditor().has_permission(request, self)
        if not is_system_admin_or_auditor:
            raise PermissionDenied

        new_show_leaderboard = request.data.get("show_leaderboard")
        if not isinstance(new_show_leaderboard, bool):
            raise ValidationError({"show_leaderboard": "Value must be a boolean: true/false"})

        Setting.objects.update_or_create(
            setting_key="SHOW_LEADERBOARD",
            defaults={"current_value": json.dumps(new_show_leaderboard), "last_modified_by": request.user},
        )

        return Response(
            {
                "show_leaderboard": new_show_leaderboard,
            }
        )

    def list(self, request: Request, *args, **kwargs) -> Response:
        """Return dashboard collection feature flag status and task state.

        When enabled is false, next_run and initial_collection_status are null.
        initial_collection_status reflects the status of the one-shot initial collection task:
        "pending", "running", "completed", "failed", or "cancelled".
        """
        enabled = get_feature_enabled_from_db("DASHBOARD_COLLECTION", default=True)
        show_leaderboard = get_feature_enabled_from_db("SHOW_LEADERBOARD", default=True)
        scope = request_read_scope(request)
        show_dashboard = get_feature_enabled_from_db("SHOW_DASHBOARD", default=True) and scope.kind in (
            ReadScopeKind.GLOBAL,
            ReadScopeKind.ORGANIZATIONS,
        )
        scope_label = _SCOPE_LABELS.get(scope.kind, "none")
        organizations = _organization_access(request, scope)
        last_sync = None

        next_run = None
        initial_collection_status = None
        min_collection_timestamp = None

        if enabled:
            min_collection_timestamp = JobData.min_timestamp()
            latest_hourly_sync = self._get_latest_completed_hourly_sync()
            if latest_hourly_sync is not None:
                last_sync = latest_hourly_sync.completed_at

            # Report the schedule of the producer which owns the dashboard hook.
            hourly_task = Task.objects.filter(
                name="hourly_parquet_generation" if dashboard_from_parquet() else "hourly_unified_jobs",
                is_system_task=True,
            ).first()
            if hourly_task:
                next_run = hourly_task.get_next_run_time()

            initial_task = Task.objects.filter(
                function_name="collect_dashboard_reports_initial_data",
                is_system_task=True,
            ).first()
            if initial_task:
                initial_collection_status = initial_task.status
                # Task.completed_at (not its TaskExecution) survives init-system-tasks and cleanup_old_tasks,
                # so it still reports the initial collection when no hourly sync has completed since
                # (e.g. METRICS_COLLECTION disabled), including a collection that wrote zero jobs.
                if initial_collection_status == "completed" and initial_task.completed_at:
                    last_sync = max(filter(None, (last_sync, initial_task.completed_at)))

        return Response(
            {
                "enabled": enabled,
                "next_run": next_run,
                "last_sync": last_sync,  # will be None if no sync was done yet
                "initial_collection_status": initial_collection_status,
                "min_collection_timestamp": min_collection_timestamp,
                "show_leaderboard": show_leaderboard,  # toggle-able by admins/system-auditors
                "show_dashboard": show_dashboard,
                "scope": scope_label,
                "organizations": organizations,
            }
        )
