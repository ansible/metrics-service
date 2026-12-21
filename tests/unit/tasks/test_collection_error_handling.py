"""Collection failures preserve good data and do not hide unrelated errors."""

from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Barrier, Event, local
from time import monotonic
from unittest.mock import patch

import pytest
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.db.models import QuerySet
from django.utils import timezone

from apps.tasks.models import HourlyMetricsCollection
from apps.tasks.utils import _persist_collection, generic_collect_metrics

pytestmark = [pytest.mark.unit, pytest.mark.django_db(transaction=True)]


class _Collector:
    def __init__(self, db: object, *, data: object = None, error: Exception | None = None):
        self.data = data
        self.error = error

    def gather(self) -> object:
        if self.error is not None:
            raise self.error
        return self.data


def _collect(collector_type: str, timestamp: object, *, data: object = None, error: Exception | None = None) -> dict:
    registry = {
        collector_type: {
            "collector_func": lambda db: _Collector(db, data=data, error=error),
            "rollup_processor": None,
        }
    }
    return generic_collect_metrics(collector_type, registry, "hourly", timestamp, None)


@pytest.mark.parametrize("existing_status", ["collected", "processed"])
def test_invalid_recollection_preserves_successful_data(existing_status: str) -> None:
    """A failed update of an existing bucket must not replace its good data."""
    timestamp = timezone.now()
    collection = HourlyMetricsCollection.objects.create(
        collector_type="config", collection_timestamp=timestamp, status=existing_status, raw_data={"good": True}
    )
    modified = collection.modified

    # None reaches the non-null HourlyMetricsCollection.raw_data constraint.
    result = _collect("config", timestamp, data=None)

    assert result["status"] == "error"
    collection.refresh_from_db()
    assert collection.status == existing_status
    assert collection.raw_data == {"good": True}
    assert collection.modified == modified


@pytest.mark.parametrize("existing_status", [None, "pending", "failed"])
def test_failed_collection_is_created_or_updated(existing_status: str | None) -> None:
    """Failures remain visible when there is no completed collection to protect."""
    timestamp = timezone.now()
    if existing_status:
        HourlyMetricsCollection.objects.create(
            collector_type="test_collector",
            collection_timestamp=timestamp,
            status=existing_status,
            raw_data={"old": True},
            error_message="old error",
        )

    result = _collect("test_collector", timestamp, error=RuntimeError("new failure"))

    assert result["status"] == "error"
    collection = HourlyMetricsCollection.objects.get(collector_type="test_collector", collection_timestamp=timestamp)
    assert collection.status == "failed"
    assert collection.raw_data == {}
    assert collection.error_message == "new failure"


def test_cross_table_unique_violation_is_not_a_successful_duplicate() -> None:
    """A real 23505 from a different table cannot be mistaken for a collection race."""
    from ansible_base.activitystream.models import Entry
    from django.contrib.contenttypes.models import ContentType
    from django.db.models.signals import post_save

    timestamp = timezone.now()
    collection = HourlyMetricsCollection.objects.create(
        collector_type="test_collector", collection_timestamp=timestamp, status="collected", raw_data={"good": True}
    )
    entry = Entry.objects.create(
        content_type=ContentType.objects.get_for_model(HourlyMetricsCollection),
        object_id=str(collection.pk),
        operation="create",
        changes={},
    )
    violations = []

    def duplicate_activitystream_entry(
        sender: type[HourlyMetricsCollection], instance: HourlyMetricsCollection, created: bool, **kwargs: object
    ) -> None:
        if created or instance.raw_data != {"new": True}:
            return
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    'INSERT INTO "dab_activitystream_entry" SELECT * FROM "dab_activitystream_entry" WHERE id = %s',
                    [entry.pk],
                )
        except IntegrityError as exc:
            violations.append((exc.__cause__.sqlstate, exc.__cause__.diag.constraint_name))
            raise

    post_save.connect(duplicate_activitystream_entry, sender=HourlyMetricsCollection)
    try:
        result = _collect("test_collector", timestamp, data={"new": True})
    finally:
        post_save.disconnect(duplicate_activitystream_entry, sender=HourlyMetricsCollection)

    assert violations == [("23505", "dab_activitystream_entry_pkey")]
    assert result["status"] == "error"
    collection.refresh_from_db()
    assert collection.status == "collected"
    assert collection.raw_data == {"good": True}


def test_concurrent_collection_insert_is_retried_by_django() -> None:
    """A real unique-key race still results in one successfully updated bucket."""
    timestamp = timezone.now()
    barrier = Barrier(2)
    per_thread = local()
    original_get, original_create = QuerySet.get, QuerySet.create
    conflicts = []

    def synchronize_initial_miss(queryset: QuerySet, *args: object, **kwargs: object) -> object:
        is_target = queryset.model is HourlyMetricsCollection and kwargs.get("collector_type") == "test_collector"
        if is_target and not getattr(per_thread, "missed", False):
            try:
                return original_get(queryset, *args, **kwargs)
            except HourlyMetricsCollection.DoesNotExist:
                per_thread.missed = True
                barrier.wait(timeout=5)
                raise
        return original_get(queryset, *args, **kwargs)

    def count_conflict(queryset: QuerySet, **kwargs: object) -> object:
        try:
            return original_create(queryset, **kwargs)
        except IntegrityError as exc:
            if queryset.model is HourlyMetricsCollection:
                conflicts.append(exc.__cause__.sqlstate)
            raise

    def collect(value: int) -> dict:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '5s'")
                cursor.execute("SET statement_timeout = '10s'")
            return _persist_collection(
                HourlyMetricsCollection, "test_collector", "hourly", timestamp, {"value": value}, {}, None
            )
        finally:
            connections.close_all()

    with (
        patch.object(QuerySet, "get", synchronize_initial_miss),
        patch.object(QuerySet, "create", count_conflict),
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        futures = [executor.submit(collect, value) for value in (1, 2)]
        results = [future.result(timeout=15) for future in futures]

    assert [result["status"] for result in results] == ["success", "success"]
    assert conflicts == ["23505"]
    assert (
        HourlyMetricsCollection.objects.filter(collector_type="test_collector", collection_timestamp=timestamp).count()
        == 1
    )


@pytest.mark.parametrize("winning_status", ["collected", "processed"])
def test_collection_failure_waiting_for_success_preserves_the_winner(winning_status: str) -> None:
    """The failure writer checks the bucket again after waiting for its row lock."""
    timestamp = timezone.now()
    collection = HourlyMetricsCollection.objects.create(
        collector_type="test_collector", collection_timestamp=timestamp, status="failed", raw_data={}
    )
    backend: Queue[int] = Queue()

    def collect() -> dict:
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '5s'")
                cursor.execute("SET statement_timeout = '10s'")
                cursor.execute("SELECT pg_backend_pid()")
                backend.put(cursor.fetchone()[0])
            return _collect("test_collector", timestamp, error=RuntimeError("collector failed"))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            winner = HourlyMetricsCollection.objects.select_for_update().get(pk=collection.pk)
            future = executor.submit(collect)
            deadline = monotonic() + 5
            backend_pid = backend.get(timeout=5)
            while monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [backend_pid])
                    if cursor.fetchone()[0]:
                        break
                Event().wait(0.01)
            else:
                pytest.fail("The failure writer never reached the held database lock")
            winner.status = winning_status
            winner.raw_data = {"saved": True}
            winner.save(update_fields=["status", "raw_data", "modified"])
        assert future.result(timeout=10)["status"] == "error"

    collection.refresh_from_db()
    assert collection.status == winning_status
    assert collection.raw_data == {"saved": True}
