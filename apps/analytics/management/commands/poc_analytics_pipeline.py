"""Manual Controller analytics collection and delivery from the Metrics Service host."""

import json
from datetime import datetime
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import connections


class Command(BaseCommand):
    help = "Collect an explicit Controller window, prepare its HCC/Segment exports, or send one destination."
    requires_system_checks = []

    def add_arguments(self, parser):
        subs = parser.add_subparsers(dest="action", required=True)
        for action in ("collect", "collect-hours"):
            collect = subs.add_parser(action)
            collect.add_argument("--expected-source", required=True, type=UUID)
            for arg in ("since", "until"):
                collect.add_argument("--" + arg, required=True, type=datetime.fromisoformat)
        for kind in ("verify", "prepare", "send-hcc", "send-segment", "project-dashboard"):
            subs.add_parser(kind).add_argument("generation", type=UUID)

    def handle(self, *args, **options):
        from apps.analytics import parquet_s3
        from apps.analytics.parquet_delivery import deliver
        from apps.analytics.parquet_exports import prepare
        from apps.analytics.parquet_generation import collect, collect_hours, generation_path, verify_generation
        from apps.analytics.tasks import parquet_collection_result
        from apps.dashboard_reports.parquet import project_dashboard

        action = options["action"]
        try:
            if parquet_s3.enabled() and action in {"send-hcc", "send-segment", "prepare"}:
                raise CommandError("The local export outbox and its delivery receipts are not shared in S3 mode")
            if action == "collect":
                manifest = collect(connections["awx"], options["expected_source"], options["since"], options["until"])
                result = parquet_collection_result(manifest)
            elif action == "collect-hours":
                manifests = collect_hours(
                    connections["awx"], options["expected_source"], options["since"], options["until"]
                )
                result = [parquet_collection_result(manifest) for manifest in manifests]
            elif action == "verify":
                result = verify_generation(options["generation"])
            elif action == "project-dashboard":
                result = project_dashboard(options["generation"])
            elif action == "prepare":
                path = generation_path(options["generation"])
                result = {dest: str(prepare(path, dest)) for dest in ("hcc", "segment")}
            else:
                result = deliver(generation_path(options["generation"]), action.removeprefix("send-"))
        except (OSError, ValueError, KeyError) as exc:
            raise CommandError(str(exc)) from exc
        return json.dumps(result)
