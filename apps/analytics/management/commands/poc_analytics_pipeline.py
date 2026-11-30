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
        collect = subs.add_parser("collect")
        collect.add_argument("--expected-source", required=True, type=UUID)
        for arg in ("since", "until"):
            collect.add_argument("--" + arg, required=True, type=datetime.fromisoformat)
        for kind in ("prepare", "send-hcc", "send-segment"):
            subs.add_parser(kind).add_argument("generation", type=UUID)

    def handle(self, *args, **options):
        from apps.analytics.parquet_delivery import deliver
        from apps.analytics.parquet_exports import prepare
        from apps.analytics.parquet_generation import collect, generation_path

        action = options["action"]
        try:
            if action == "collect":
                manifest = collect(connections["awx"], options["expected_source"], options["since"], options["until"])
                result = {"generation": manifest["generation"], "datasets": len(manifest["datasets"])}
            elif action == "prepare":
                path = generation_path(options["generation"])
                result = {dest: str(prepare(path, dest)) for dest in ("hcc", "segment")}
            else:
                result = deliver(generation_path(options["generation"]), action.removeprefix("send-"))
        except (OSError, ValueError, KeyError) as exc:
            raise CommandError(str(exc)) from exc
        return json.dumps(result)
