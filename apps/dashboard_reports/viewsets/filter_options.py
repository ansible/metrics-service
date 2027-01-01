"""Base ViewSet for AWX filter dropdown endpoints used by the dashboard reports UI."""

import logging
from collections.abc import Callable
from typing import Any, cast

from ansible_base.rest_pagination import DefaultPaginator
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from apps.dashboard_reports.models import JobData
from apps.dashboard_reports.read_scope import ReadScopeKind, allowed_organization_ids_for_request, request_read_scope
from apps.dashboard_reports.serializers import (
    FilterOptionWithIdSerializer,
)
from apps.tasks.api_utils import build_error_response
from apps.tasks.utils import get_db_connection

logger = logging.getLogger(__name__)

# Postgres OFFSET/LIMIT are bigints; anything beyond this overflows the SQL parameter.
_SQL_BIGINT_MAX = 2**63 - 1


class HasDashboardReadScope(BasePermission):
    """Require dashboard read access to at least one organization or globally."""

    message = "You do not have permission to view dashboard filter options."

    def has_permission(self, request: Request, view: Any) -> bool:
        return request_read_scope(request).kind is not ReadScopeKind.NONE


class FilterOptionsViewSet(GenericViewSet):
    """
    Base ViewSet for AWX filter dropdowns (labels, organizations, projects, job templates).
    Handles pagination, search, error handling, and response formatting.
    """

    awx_query_function: Callable[..., tuple[list[dict[str, Any]], int]] | None = None  # To be defined in subclasses
    versioning_class = None  # Disable versioning for this viewset
    pagination_class = DefaultPaginator
    permission_classes = [IsAuthenticated, HasDashboardReadScope]

    list_error_msg = "Failed to fetch records"
    retrieve_error_msg = "Failed to fetch record"

    def not_found_msg(self, pk: int) -> str:
        """Returns a formatted not found message for a missing record."""
        return f"Record with id {pk} not found"

    def get_queryset(self) -> None:
        """Override to disable queryset (not used for filter dropdowns)."""
        return JobData.objects.none()

    @staticmethod
    def search(request: Request) -> str | None:
        """Extracts search query from request parameters."""
        return request.query_params.get("search", "").strip() or None

    @staticmethod
    def retrieve_response(data: list[dict[str, Any]], error_msg: str) -> Response:
        """
        Returns a single filter dropdown item or error if not found.
        """
        if not data:
            error_response = build_error_response(error_msg, status_code=404)
            return Response(error_response, status=status.HTTP_404_NOT_FOUND)
        serializer = FilterOptionWithIdSerializer(data[0])
        return Response(serializer.data, status=status.HTTP_200_OK)

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """
        Returns paginated filter dropdown data from AWX database.

        Pagination happens at the DB layer: limit and offset are computed from the paginator
        and forwarded to awx_query_function, which applies them via SQL LIMIT/OFFSET and also
        runs a COUNT(*) query.  The page parameter is validated (DRF semantics, including the
        'last' alias) before any SQL OFFSET is computed or executed; invalid, nonpositive, or
        too-large pages (whose OFFSET would exceed Postgres' signed 64-bit bigint range) raise
        DRF's NotFound (404 "Invalid page.") rather than selecting page 1, issuing a negative
        OFFSET, or failing the query.  A page beyond the page range raises NotFound
        from the paginator.  The paginator is then initialised with a range() of the total
        count so that next/previous links are built correctly without slicing an in-memory list.
        """
        try:
            paginator = cast(DefaultPaginator, self.paginator)
            page_size = paginator.get_page_size(request)
            # Validate the page parameter before any SQL OFFSET is computed or executed,
            # mirroring DRF's get_page_number semantics (including the 'last' alias).
            # Syntactically invalid or nonpositive pages raise DRF's NotFound (404 "Invalid page.")
            # instead of silently selecting page 1 or issuing a negative OFFSET.
            raw_page = request.query_params.get(paginator.page_query_param) or 1
            is_last_page_alias = raw_page in paginator.last_page_strings
            page_num: int | None = None
            offset = 0
            if not is_last_page_alias:
                try:
                    page_num = int(raw_page)
                except (TypeError, ValueError):
                    raise NotFound(paginator.invalid_page_message) from None
                if page_num < 1:
                    raise NotFound(paginator.invalid_page_message)
                offset = (page_num - 1) * (page_size or 0)
                if offset > _SQL_BIGINT_MAX:
                    # Postgres OFFSET is a bigint; refuse before any SQL is issued.
                    # Such a page is beyond any possible page range, so this matches
                    # DRF's out-of-range behaviour (404 "Invalid page.").
                    raise NotFound(paginator.invalid_page_message)
            scope = request_read_scope(request)
            if scope.kind is ReadScopeKind.NONE:
                # Denied scope: empty page, no AWX query.
                items: list[dict[str, Any]] = []
                total = 0
            else:
                awx_query_function = self.awx_query_function
                if awx_query_function is None:
                    # Subclasses must set awx_query_function; keep the pre-existing 500-with-log behavior.
                    raise TypeError("awx_query_function is not set on this viewset")
                db_connection = get_db_connection("awx")
                scope_kwargs: dict[str, Any] = {}
                allowed_ids = allowed_organization_ids_for_request(request, db_connection)
                if allowed_ids is not None:
                    scope_kwargs["allowed_organization_ids"] = allowed_ids
                items, total = awx_query_function(
                    db_connection=db_connection,
                    search_str=FilterOptionsViewSet.search(request),
                    limit=page_size,
                    offset=offset,
                    **scope_kwargs,
                )
                if page_num is None:
                    # 'last' alias: resolve the final page now that the total is known and fetch it.
                    num_pages = max(1, -(-total // page_size)) if page_size else 1
                    last_offset = (num_pages - 1) * page_size
                    if last_offset:
                        items, total = awx_query_function(
                            db_connection=db_connection,
                            search_str=FilterOptionsViewSet.search(request),
                            limit=page_size,
                            offset=last_offset,
                            **scope_kwargs,
                        )
            # Initialise paginator state (count, page, request) using a zero-cost range so
            # that get_paginated_response can build correct next/previous links and the count
            # field — without slicing the full result set in Python. Raises NotFound (DRF's
            # invalid page response) when the requested page exceeds the page range.
            self.paginate_queryset(range(total))
            return self.get_paginated_response(items)
        except NotFound:
            # Let DRF's dispatch convert this into the standard 404 invalid page response;
            # it must not be swallowed by the broad 500 handler below.
            raise
        except Exception:
            logger.exception(self.list_error_msg)
            error_response = build_error_response(self.list_error_msg, status_code=500)
            return Response(error_response, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """
        Returns a single filter dropdown item by ID from AWX database.
        """
        try:
            pk = int(kwargs.get("pk"))
        except (TypeError, ValueError):
            pk = None
        if pk is None:
            error_response = build_error_response("Invalid ID", status_code=400)
            return Response(error_response, status=status.HTTP_400_BAD_REQUEST)
        if pk <= 0:
            error_response = build_error_response(self.not_found_msg(pk), status_code=404)
            return Response(error_response, status=status.HTTP_404_NOT_FOUND)

        try:
            if request_read_scope(request).kind is ReadScopeKind.NONE:
                # Denied scope: not found, no AWX query.
                return self.retrieve_response([], error_msg=self.not_found_msg(pk))
            db_connection = get_db_connection("awx")
            scope_kwargs: dict[str, Any] = {}
            allowed_ids = allowed_organization_ids_for_request(request, db_connection)
            if allowed_ids is not None:
                scope_kwargs["allowed_organization_ids"] = allowed_ids
            data, _ = self.awx_query_function(db_connection=db_connection, pk=pk, **scope_kwargs)
            return self.retrieve_response(data, error_msg=self.not_found_msg(pk))
        except Exception:
            logger.exception(self.retrieve_error_msg)
            error_response = build_error_response(self.retrieve_error_msg, status_code=500)
            return Response(error_response, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
