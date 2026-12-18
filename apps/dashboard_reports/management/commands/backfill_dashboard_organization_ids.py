"""
Backfill JobData.organization_ansible_id from the Controller's DAB resource registry.

metrics-utility#633 collects organization_ansible_id for newly collected dashboard jobs, but JobData rows stored
before that collection existed have no organization ansible_id. This command maps the stored AWX integer
organization IDs to the Controller's DAB Resource ansible_id (UUID) and backfills the rows.

Authority: main_organization.id joins dab_resource_registry_resource.object_id (text) through the content type of
the main.organization model (app_label='main', model='organization'); dab_resource_registry_resource.ansible_id is
the organization ansible_id. The join is done in SQL with bound parameters only; no organization names or
metrics-service-local IDs are sent to the Controller.

Rows are matched against the authoritative Controller main_unifiedjob (id + organization_id) before updating:
a job whose stored organization no longer matches the Controller's is stale and is always skipped. Rows whose
source job was purged from the Controller cannot be verified and are always skipped. Updates are grouped by
organization and guarded (pk in the scanned snapshot, original organization_id, and a still-NULL
organization_ansible_id) so concurrent ingest is never overwritten.
"""

import logging
import uuid
from dataclasses import dataclass

import psycopg
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.dashboard_reports.models import JobData
from apps.tasks.utils import get_db_connection

logger = logging.getLogger(__name__)

REQUIRED_TABLES = (
    "main_organization",
    "main_unifiedjob",
    "django_content_type",
    "dab_resource_registry_resource",
)

ORGANIZATION_ANSIBLE_IDS_QUERY = """
SELECT o.id, dab_resource.ansible_id
FROM main_organization o
LEFT JOIN django_content_type organization_content_type
    ON organization_content_type.app_label = 'main'
    AND organization_content_type.model = 'organization'
LEFT JOIN dab_resource_registry_resource dab_resource
    ON dab_resource.content_type_id = organization_content_type.id
    AND dab_resource.object_id = o.id::text
WHERE o.id = ANY(%s)
"""

UNIFIED_JOBS_QUERY = """
SELECT uj.id, uj.organization_id
FROM main_unifiedjob uj
WHERE uj.id = ANY(%s)
"""

CONTENT_TYPE_QUERY = "SELECT id FROM django_content_type WHERE app_label = 'main' AND model = 'organization'"

TABLE_HINT = (
    "Apply the Controller's django-ansible-base resource registry migrations (the dab_resource_registry_* tables) "
    "or point the 'awx' database alias at a migrated Controller database. See metrics-utility#633 for the "
    "organization ansible_id collection contract."
)


class _Missing:
    """Sentinel type for 'job_id absent from the Controller snapshot'."""


_MISSING = _Missing()


@dataclass
class BackfillStats:
    """Running tallies of the backfill."""

    scanned: int = 0
    updated: int = 0
    would_update: int = 0
    no_mapping: int = 0
    stale: int = 0
    unverified: int = 0
    ambiguous: int = 0
    raced: int = 0


def _execute(db_connection, query: str, params: list) -> list[tuple]:
    try:
        with db_connection.cursor() as cursor:
            cursor.execute(query, params)
            rows: list[tuple] = cursor.fetchall()
            return rows
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn) as exc:
        raise CommandError(
            f"The Controller database is missing a table or column required by this backfill: {exc}. {TABLE_HINT}"
        ) from exc


def _preflight(db_connection) -> None:
    row = _execute(
        db_connection,
        "SELECT " + ", ".join(f"to_regclass('public.{table}')" for table in REQUIRED_TABLES),  # noqa: S608 table names are hardcoded literals
        [],
    )[0]
    missing = [table for table, regclass in zip(REQUIRED_TABLES, row, strict=True) if regclass is None]
    if missing:
        raise CommandError(f"The Controller database is missing required table(s): {', '.join(missing)}. {TABLE_HINT}")

    content_types = _execute(db_connection, CONTENT_TYPE_QUERY, [])
    if len(content_types) != 1:
        raise CommandError(
            f"Expected exactly one django_content_type row for app_label='main' model='organization', "
            f"found {len(content_types)}. The Controller's content types are inconsistent or missing; "
            f"rerun the Controller's migrations (contenttypes) and retry. {TABLE_HINT}"
        )


def _organization_ansible_ids(db_connection, org_ids: list[int]) -> tuple[dict[int, uuid.UUID], set[int]]:
    """Return ``{org_id: ansible_id}`` for orgs with exactly one registry UUID, plus the ambiguous org IDs."""
    uuids: dict[int, set[uuid.UUID]] = {}
    for org_id, ansible_id in _execute(db_connection, ORGANIZATION_ANSIBLE_IDS_QUERY, [org_ids]):
        if ansible_id is not None:
            uuids.setdefault(int(org_id), set()).add(ansible_id)
    ambiguous = {org_id for org_id, values in uuids.items() if len(values) > 1}
    return {org_id: next(iter(values)) for org_id, values in uuids.items() if len(values) == 1}, ambiguous


def _unified_job_organizations(db_connection, job_ids: list[int]) -> dict[int, int | None]:
    return {int(job_id): org_id for job_id, org_id in _execute(db_connection, UNIFIED_JOBS_QUERY, [job_ids])}


def _plan_batch(
    rows: list[tuple[int, int, int]],
    org_ansible_ids: dict[int, uuid.UUID],
    ambiguous_orgs: set[int],
    unified_jobs: dict[int, int | None],
    stats: BackfillStats,
) -> dict[int, list[int]]:
    """Split a scanned batch into ``{org_id: [pk]}`` update groups and tally the skipped rows."""
    groups: dict[int, list[int]] = {}
    for pk, job_id, org_id in rows:
        stats.scanned += 1
        if org_id in ambiguous_orgs:
            stats.ambiguous += 1
            continue
        if org_id not in org_ansible_ids:
            stats.no_mapping += 1
            continue
        controller_org_id = unified_jobs.get(job_id, _MISSING)
        if isinstance(controller_org_id, _Missing):
            stats.unverified += 1
            continue
        if controller_org_id is None or int(controller_org_id) != org_id:
            stats.stale += 1
            continue
        groups.setdefault(org_id, []).append(pk)
    return groups


class Command(BaseCommand):
    """Backfill dashboard organization ansible IDs from the Controller's DAB resource registry."""

    help = "Backfill organization_ansible_id on dashboard JobData rows from the Controller (AWX) database"

    def add_arguments(self, parser):
        """Add command line arguments."""
        parser.add_argument(
            "--batch-size",
            type=int,
            default=1000,
            help="Number of JobData rows to scan per batch (default: 1000)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be updated without writing any changes",
        )

    def handle(self, *args, **options):
        """Handle the command execution."""
        batch_size = options["batch_size"]
        if batch_size < 1:
            raise CommandError("--batch-size must be a positive integer")

        dry_run = options["dry_run"]

        db_connection = get_db_connection("awx")
        _preflight(db_connection)

        stats = BackfillStats()
        last_pk = 0
        while True:
            rows = list(
                JobData.objects.filter(
                    pk__gt=last_pk, organization_ansible_id__isnull=True, organization_id__isnull=False
                )
                .order_by("pk")
                .values_list("pk", "job_id", "organization_id")[:batch_size]
            )
            if not rows:
                break
            last_pk = rows[-1][0]

            org_ids = sorted({row[2] for row in rows})
            job_ids = [row[1] for row in rows]
            org_ansible_ids, ambiguous_orgs = _organization_ansible_ids(db_connection, org_ids)
            unified_jobs = _unified_job_organizations(db_connection, job_ids)
            groups = _plan_batch(rows, org_ansible_ids, ambiguous_orgs, unified_jobs, stats)

            if dry_run:
                stats.would_update += sum(len(pks) for pks in groups.values())
                continue
            with transaction.atomic():
                for org_id, pks in groups.items():
                    updated = JobData.objects.filter(
                        pk__in=pks,
                        organization_id=org_id,
                        organization_ansible_id__isnull=True,
                    ).update(organization_ansible_id=org_ansible_ids[org_id])
                    stats.updated += updated
                    stats.raced += len(pks) - updated
            logger.info(
                "backfill_dashboard_organization_ids: processed batch up to pk=%d (%d scanned)", last_pk, len(rows)
            )

        changed = stats.would_update if dry_run else stats.updated
        mode = "Dry run complete" if dry_run else "Backfill complete"
        verb = "would update" if dry_run else "updated"
        summary = (
            f"{mode}: scanned {stats.scanned} JobData row(s), {verb} {changed}. "
            f"Skipped: {stats.no_mapping} without a registry mapping, {stats.stale} stale "
            f"(Controller organization mismatch), {stats.unverified} unverified (source job missing), "
            f"{stats.ambiguous} ambiguous registry rows, {stats.raced} changed concurrently."
        )
        if dry_run:
            summary += " No changes were written."
        logger.info(summary)
        if stats.ambiguous:
            self.stdout.write(self.style.WARNING(summary))
        else:
            self.stdout.write(self.style.SUCCESS(summary))
