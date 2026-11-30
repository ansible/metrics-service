"""Read-only, opt-in generation reads for BI under the existing analytics permission."""

import json
from uuid import UUID

from ansible_base.rbac.api.permissions import IsSystemAdminOrAuditor
from django.conf import settings
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.analytics.exclusions import apply_exclusions
from apps.analytics.registry import get_entry
from apps.core.json_utils import to_jsonable


class ParquetGenerationsView(APIView):
    permission_classes = [IsSystemAdminOrAuditor]

    def get(self, request):
        if not getattr(settings, "POC_ANALYTICS_STORE", ""):
            raise NotFound()
        from apps.analytics.parquet_generation import load_manifest, store_root

        results = []
        for file in store_root().glob("*/manifest.json"):
            try:
                UUID(file.parent.name)
            except ValueError:
                continue  # Ignore staging and private outboxes.
            data = load_manifest(file.parent)
            results.append({k: data[k] for k in ("generation", "source", "since", "until", "observed_at")})
        return Response({"results": sorted(results, key=lambda x: x["until"], reverse=True)[:100]})


class ParquetRowsView(APIView):
    permission_classes = [IsSystemAdminOrAuditor]

    def get(self, request, collector, generation):
        entry = get_entry(collector)
        if (
            not getattr(settings, "POC_ANALYTICS_STORE", "")
            or not entry
            or not entry.enabled
            or entry.group != "controller"
        ):
            raise NotFound()
        from apps.analytics.parquet_generation import generation_path, load_manifest, open_dataset

        path = generation_path(generation)
        if not (path / "manifest.json").is_file():
            raise NotFound()
        manifest = load_manifest(path)
        meta = manifest["datasets"].get(collector)
        if not meta:
            raise NotFound()
        try:
            offset = int(request.query_params.get("offset", 0))
            limit = int(request.query_params.get("limit", 100))
            if offset < 0 or not 1 <= limit <= 1000:
                raise ValueError
        except ValueError as exc:
            raise ValidationError("Use offset >= 0 and limit between 1 and 1000") from exc
        file = open_dataset(path, manifest, collector)
        results = []
        skip = offset
        for batch in file.iter_batches(batch_size=1024):
            if skip >= len(batch):
                skip -= len(batch)
                continue
            page = batch.slice(skip, limit - len(results)).to_pylist()
            skip = 0
            if meta["shape"] == "document":
                results.extend(
                    apply_exclusions(json.loads(r["document"]), entry.exclude_columns, entry.key_field) for r in page
                )
            else:
                results.extend(apply_exclusions(page, entry.exclude_columns, entry.key_field))
            if len(results) == limit:
                break
        return Response(
            {
                "generation": str(generation),
                "collector": collector,
                "source": manifest["source"],
                "since": manifest["since"] if meta["windowed"] else None,
                "until": manifest["until"] if meta["windowed"] else None,
                "observed_at": manifest["observed_at"],
                "count": meta["rows"],
                "next_offset": offset + limit if offset + limit < meta["rows"] else None,
                "results": to_jsonable(results),
            }
        )
