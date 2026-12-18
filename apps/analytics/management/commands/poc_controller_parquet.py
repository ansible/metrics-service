"""Collect or verify the opt-in ANSTRAT-2255 local Parquet pilot."""

import json
from pathlib import Path
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import connections


class Command(BaseCommand):
    help = "Publish the current Controller monthly host summary snapshot, or verify an existing snapshot offline."
    requires_system_checks = []

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--store", type=Path, help="Root directory on a local POSIX filesystem")
        mode.add_argument("--verify", type=Path, help="Committed snapshot directory to verify without Controller")
        parser.add_argument(
            "--expected-source", type=UUID, help="Expected Controller INSTALL_UUID (required for writes)"
        )
        parser.add_argument("--batch-size", type=int, default=2048)

    def handle(self, *args, **options):
        try:
            from apps.analytics.parquet_pilot import collect_snapshot, verify_snapshot
        except ImportError as exc:
            raise CommandError("Install the parquet-poc extra and matching metrics-utility POC branch.") from exc
        try:
            if options["verify"]:
                path = options["verify"].resolve()
                manifest, status = verify_snapshot(path), "verified"
            else:
                if not options["expected_source"] or options["batch_size"] < 1:
                    raise CommandError("Publication requires --expected-source and a positive --batch-size")
                path, manifest, status = collect_snapshot(
                    connections["awx"], options["store"].resolve(), options["expected_source"], options["batch_size"]
                )
        except (OSError, KeyError, ValueError) as exc:
            raise CommandError(str(exc)) from exc
        return json.dumps({"status": status, "directory": str(path), **manifest})
