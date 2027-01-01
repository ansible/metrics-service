"""
Tests for the backfill_dashboard_organization_ids management command.

The metrics test database is real (django_db); the Controller (AWX) database is an
in-memory fake that answers the command's SQL queries so matching, staleness,
purged and unmapped rows, guards and tallies can be exercised without a Controller.
"""

import io
import itertools
import re
import uuid
from collections import namedtuple
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.dashboard_reports.management.commands import backfill_dashboard_organization_ids as backfill
from apps.dashboard_reports.models import JobData

MODULE = "apps.dashboard_reports.management.commands.backfill_dashboard_organization_ids"

CONTENT_TYPE_ID = 17
COMMAND = "backfill_dashboard_organization_ids"

RegistryEntry = namedtuple("RegistryEntry", ["object_id", "ansible_id", "content_type_id"])


class FakeController:
    """In-memory stand-in for the Controller database answering the backfill's queries."""

    def __init__(self):
        self.tables = set(backfill.REQUIRED_TABLES)
        self.content_types = [CONTENT_TYPE_ID]
        self.organizations: set[int] = set()
        self.registry: list[RegistryEntry] = []
        self.jobs: dict[int, int | None] = {}
        self.queries: list[str] = []
        self.query_hook = None

    def add_organization(self, org_id: int, *ansible_ids: uuid.UUID, content_type_id: int | None = None):
        """Register an organization and (optionally) its DAB resource registry entries."""
        self.organizations.add(org_id)
        if content_type_id is not None:
            ct_id = content_type_id
        elif self.content_types:
            ct_id = self.content_types[0]
        else:
            ct_id = CONTENT_TYPE_ID
        for ansible_id in ansible_ids:
            self.registry.append(RegistryEntry(str(org_id), ansible_id, ct_id))

    def add_job(self, job_id: int, organization_id: int | None):
        """Register a main_unifiedjob row (organization_id=None simulates a NULL Controller value)."""
        self.jobs[job_id] = organization_id

    def registry_rows(self, org_ids):
        """Emulate the main_organization LEFT JOIN dab_resource_registry_resource query."""
        ct_id = self.content_types[0] if self.content_types else None
        rows: list[tuple] = []
        for raw in org_ids:
            org_id = int(raw)
            if org_id not in self.organizations:
                continue
            matches = [r for r in self.registry if r.object_id == str(org_id) and r.content_type_id == ct_id]
            if matches:
                rows.extend((org_id, entry.ansible_id) for entry in matches)
            else:
                rows.append((org_id, None))
        return rows

    def execute(self, sql, params):
        self.queries.append(sql)
        if self.query_hook is not None:
            self.query_hook(sql, list(params or []))
        if "to_regclass" in sql:
            tables = re.findall(r"to_regclass\('public\.([a-z_]+)'\)", sql)
            return [tuple(f"public.{table}" if table in self.tables else None for table in tables)]
        if sql.strip() == backfill.CONTENT_TYPE_QUERY:
            return [(ct_id,) for ct_id in self.content_types]
        if "FROM main_organization" in sql:
            return self.registry_rows(params[0])
        if "FROM main_unifiedjob" in sql:
            return [(job_id, self.jobs[job_id]) for job_id in params[0] if job_id in self.jobs]
        raise AssertionError(f"Unexpected SQL: {sql}")


class FakeCursor:
    def __init__(self, controller):
        self.controller = controller
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def execute(self, sql, params=None):
        self._rows = self.controller.execute(sql, params or [])

    def fetchall(self):
        return self._rows


class FakeConnection:
    def __init__(self, controller):
        self.controller = controller

    def cursor(self):
        return FakeCursor(self.controller)


@pytest.fixture
def controller():
    return FakeController()


@pytest.fixture
def awx_db(controller):
    with patch(f"{MODULE}.get_db_connection", return_value=FakeConnection(controller)):
        yield controller


_job_ids = itertools.count(10_000)


def make_job_data(*, organization_id=1, organization_ansible_id=None, job_id=None):
    return JobData.objects.create(
        job_id=job_id if job_id is not None else next(_job_ids),
        template_name="Template",
        elapsed=10,
        organization_id=organization_id,
        organization_ansible_id=organization_ansible_id,
    )


def run_backfill(*args, **kwargs):
    out = io.StringIO()
    call_command(COMMAND, *args, stdout=out, **kwargs)
    return out.getvalue()


@pytest.mark.unit
@pytest.mark.django_db
class TestBackfillDashboardOrganizationIds:
    def test_matching_job_is_backfilled(self, awx_db):
        ansible_id = uuid.uuid4()
        awx_db.add_organization(1, ansible_id)
        awx_db.add_job(100, 1)
        job = make_job_data(organization_id=1, job_id=100)

        out = run_backfill()

        job.refresh_from_db()
        assert job.organization_ansible_id == ansible_id
        assert "scanned 1" in out
        assert "updated 1" in out

    def test_mixed_batch_reports_each_skip_reason(self, awx_db):
        id_a, id_b, id_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        awx_db.add_organization(1, id_a)
        awx_db.add_organization(2, id_b)
        awx_db.add_organization(3, id_c)
        awx_db.add_organization(4)  # in the Controller, but no registry mapping
        awx_db.add_job(101, 1)
        awx_db.add_job(102, 3)  # stale: stored org 2, Controller org 3
        awx_db.add_job(103, None)  # job present but organization_id NULL in the Controller -> stale
        # job 104 is purged from the Controller -> unverified
        matched = make_job_data(organization_id=1, job_id=101)
        stale = make_job_data(organization_id=2, job_id=102)
        null_org = make_job_data(organization_id=3, job_id=103)
        purged = make_job_data(organization_id=1, job_id=104)
        unmapped = make_job_data(organization_id=4, job_id=105)
        awx_db.add_job(105, 4)

        out = run_backfill()

        matched.refresh_from_db()
        stale.refresh_from_db()
        null_org.refresh_from_db()
        purged.refresh_from_db()
        unmapped.refresh_from_db()
        assert matched.organization_ansible_id == id_a
        assert stale.organization_ansible_id is None
        assert null_org.organization_ansible_id is None
        assert purged.organization_ansible_id is None
        assert unmapped.organization_ansible_id is None
        assert "scanned 5" in out
        assert "updated 1" in out
        # job 102 (Controller org mismatch) and job 103 (Controller organization_id NULL) are both stale
        assert "2 stale" in out
        assert "1 unverified" in out

    def test_purged_job_is_always_skipped(self, awx_db):
        awx_db.add_organization(1, uuid.uuid4())
        # no add_job: the source main_unifiedjob no longer exists
        job = make_job_data(organization_id=1, job_id=100)

        out = run_backfill()

        job.refresh_from_db()
        assert job.organization_ansible_id is None
        assert "1 unverified" in out
        assert "updated 0" in out

    def test_organization_missing_from_controller_is_unmapped(self, awx_db):
        # org 99 has no main_organization row at all: the LEFT JOIN yields nothing
        job = make_job_data(organization_id=99, job_id=100)
        awx_db.add_job(100, 99)

        out = run_backfill()

        job.refresh_from_db()
        assert job.organization_ansible_id is None
        assert "1 without a registry mapping" in out

    def test_registry_row_for_other_content_type_is_not_matched(self, awx_db):
        awx_db.add_organization(1, uuid.uuid4(), content_type_id=CONTENT_TYPE_ID + 1)
        job = make_job_data(organization_id=1, job_id=100)
        awx_db.add_job(100, 1)

        out = run_backfill()

        job.refresh_from_db()
        assert job.organization_ansible_id is None
        assert "1 without a registry mapping" in out

    def test_ambiguous_registry_rows_are_skipped(self, awx_db):
        awx_db.add_organization(1, uuid.uuid4(), uuid.uuid4())
        awx_db.add_organization(2, uuid.uuid4())
        ambiguous_job = make_job_data(organization_id=1, job_id=100)
        good_job = make_job_data(organization_id=2, job_id=101)
        awx_db.add_job(100, 1)
        awx_db.add_job(101, 2)

        out = run_backfill()

        ambiguous_job.refresh_from_db()
        good_job.refresh_from_db()
        assert ambiguous_job.organization_ansible_id is None
        assert good_job.organization_ansible_id is not None
        assert "1 ambiguous registry rows" in out
        assert "updated 1" in out

    def test_duplicate_registry_uuid_is_not_ambiguous(self, awx_db):
        ansible_id = uuid.uuid4()
        # duplicate registry rows carrying the same UUID collapse to a single mapping
        awx_db.add_organization(1, ansible_id, ansible_id)
        job = make_job_data(organization_id=1, job_id=100)
        awx_db.add_job(100, 1)

        run_backfill()

        job.refresh_from_db()
        assert job.organization_ansible_id == ansible_id

    def test_dry_run_reports_without_writing(self, awx_db):
        ansible_id = uuid.uuid4()
        awx_db.add_organization(1, ansible_id)
        awx_db.add_job(100, 1)
        job = make_job_data(organization_id=1, job_id=100)

        out = run_backfill("--dry-run")

        job.refresh_from_db()
        assert job.organization_ansible_id is None
        assert "would update 1" in out
        assert "No changes were written." in out

    def test_dry_run_is_bounded_across_batches(self, awx_db):
        ansible_id = uuid.uuid4()
        awx_db.add_organization(1, ansible_id)
        jobs = [make_job_data(organization_id=1, job_id=200 + n) for n in range(3)]
        for job in jobs:
            awx_db.add_job(job.job_id, 1)

        out = run_backfill("--dry-run", batch_size=1)

        assert all(JobData.objects.get(pk=job.pk).organization_ansible_id is None for job in jobs)
        assert "scanned 3" in out
        assert "would update 3" in out

    def test_concurrent_ansible_id_fill_is_not_overwritten(self, awx_db):
        ansible_id = uuid.uuid4()
        awx_db.add_organization(1, ansible_id)
        awx_db.add_job(100, 1)
        job = make_job_data(organization_id=1, job_id=100)
        concurrent_id = uuid.uuid4()

        def hook(sql, params):
            if "FROM main_unifiedjob" in sql:
                # concurrent ingest filled the row between the scan and the guarded update
                JobData.objects.filter(pk=job.pk).update(organization_ansible_id=concurrent_id)

        awx_db.query_hook = hook

        out = run_backfill()

        job.refresh_from_db()
        assert job.organization_ansible_id == concurrent_id
        assert "updated 0" in out
        assert "1 changed concurrently" in out

    def test_concurrent_organization_move_is_not_overwritten(self, awx_db):
        ansible_id = uuid.uuid4()
        awx_db.add_organization(1, ansible_id)
        awx_db.add_job(100, 1)
        job = make_job_data(organization_id=1, job_id=100)

        def hook(sql, params):
            if "FROM main_unifiedjob" in sql:
                # concurrent ingest moved the row to another organization
                JobData.objects.filter(pk=job.pk).update(organization_id=999)

        awx_db.query_hook = hook

        out = run_backfill()

        job.refresh_from_db()
        assert job.organization_id == 999
        assert job.organization_ansible_id is None
        assert "1 changed concurrently" in out

    def test_second_run_is_idempotent(self, awx_db):
        ansible_id = uuid.uuid4()
        awx_db.add_organization(1, ansible_id)
        awx_db.add_job(100, 1)
        make_job_data(organization_id=1, job_id=100)

        first = run_backfill()
        queries_after_first = list(awx_db.queries)
        second = run_backfill()

        assert "updated 1" in first
        assert "scanned 0" in second
        assert "updated 0" in second
        # second run does no Controller work beyond the preflight
        new_queries = awx_db.queries[len(queries_after_first) :]
        assert not any("FROM main_organization" in sql or "FROM main_unifiedjob" in sql for sql in new_queries)

    def test_rows_with_ansible_id_or_null_org_are_not_scanned(self, awx_db):
        awx_db.add_organization(1, uuid.uuid4())
        awx_db.add_job(100, 1)
        awx_db.add_job(101, 1)
        make_job_data(organization_id=1, job_id=100, organization_ansible_id=uuid.uuid4())
        make_job_data(organization_id=None, job_id=101)

        out = run_backfill()

        assert "scanned 0" in out
        assert not any("FROM main_organization" in sql for sql in awx_db.queries)

    def test_rows_processed_in_batches(self, awx_db):
        ansible_id = uuid.uuid4()
        awx_db.add_organization(1, ansible_id)
        jobs = [make_job_data(organization_id=1, job_id=300 + n) for n in range(3)]
        for job in jobs:
            awx_db.add_job(job.job_id, 1)

        out = run_backfill(batch_size=1)

        assert all(JobData.objects.get(pk=job.pk).organization_ansible_id == ansible_id for job in jobs)
        assert "scanned 3" in out
        assert "updated 3" in out

    @pytest.mark.parametrize("table", backfill.REQUIRED_TABLES)
    def test_missing_required_table_fails(self, awx_db, table):
        awx_db.tables.discard(table)

        with pytest.raises(CommandError, match=table):
            call_command(COMMAND)

    def test_missing_content_type_fails(self, awx_db):
        awx_db.content_types = []

        with pytest.raises(CommandError, match="content type"):
            call_command(COMMAND)

    def test_duplicate_content_type_fails(self, awx_db):
        awx_db.content_types = [CONTENT_TYPE_ID, CONTENT_TYPE_ID + 1]

        with pytest.raises(CommandError, match="content type"):
            call_command(COMMAND)

    def test_batch_size_must_be_positive(self, awx_db):
        with pytest.raises(CommandError, match="--batch-size"):
            call_command(COMMAND, batch_size=0)

    def test_allow_unverified_option_does_not_exist(self, awx_db):
        with pytest.raises(CommandError):
            call_command(COMMAND, "--allow-unverified")
