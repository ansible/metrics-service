"""
Unit tests for apps/tasks/cleanup/ modules.
Covers cleanup_old_tasks, cleanup_metrics_data, cleanup_activitystream.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone


# ---------------------------------------------------------------------------
# cleanup_old_tasks
# ---------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_old_tasks_dry_run_does_not_delete(user):
    from apps.tasks.cleanup.cleanup_old_tasks import cleanup_old_tasks
    from apps.tasks.models import Task

    now = timezone.now()
    for i in range(3):
        t = Task.objects.create(
            name=f"old_{i}", function_name="hello_world", task_data={}, created_by=user, status="completed"
        )
        Task.objects.filter(pk=t.pk).update(completed_at=now - timedelta(days=10))

    initial_count = Task.objects.filter(status="completed").count()
    result = cleanup_old_tasks(days_old=5, dry_run=True)

    assert result["status"] == "success"
    assert result["tasks_deleted"] == 0
    assert result["tasks_found"] >= 3
    assert Task.objects.filter(status="completed").count() == initial_count


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_old_tasks_deletes_qualifying(user):
    from apps.tasks.cleanup.cleanup_old_tasks import cleanup_old_tasks
    from apps.tasks.models import Task

    now = timezone.now()
    for i in range(2):
        t = Task.objects.create(
            name=f"old_del_{i}", function_name="hello_world", task_data={}, created_by=user, status="completed"
        )
        Task.objects.filter(pk=t.pk).update(completed_at=now - timedelta(days=10))

    # A recent task that should NOT be deleted
    recent = Task.objects.create(
        name="recent", function_name="hello_world", task_data={}, created_by=user, status="completed"
    )
    Task.objects.filter(pk=recent.pk).update(completed_at=now - timedelta(days=1))

    result = cleanup_old_tasks(days_old=5)

    assert result["status"] == "success"
    assert result["tasks_deleted"] >= 2
    assert Task.objects.filter(pk=recent.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_old_tasks_preserves_recurring(user):
    from apps.tasks.cleanup.cleanup_old_tasks import cleanup_old_tasks
    from apps.tasks.models import Task

    now = timezone.now()
    rec = Task.objects.create(
        name="recurring_old",
        function_name="hello_world",
        task_data={},
        created_by=user,
        status="completed",
        cron_expression="0 * * * *",
    )
    Task.objects.filter(pk=rec.pk).update(completed_at=now - timedelta(days=10))

    result = cleanup_old_tasks(days_old=5, preserve_recurring=True)

    assert result["status"] == "success"
    assert Task.objects.filter(pk=rec.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_old_tasks_keeps_recent(user):
    from apps.tasks.cleanup.cleanup_old_tasks import cleanup_old_tasks
    from apps.tasks.models import Task

    now = timezone.now()
    recent = Task.objects.create(
        name="fresh_task", function_name="hello_world", task_data={}, created_by=user, status="completed"
    )
    Task.objects.filter(pk=recent.pk).update(completed_at=now - timedelta(days=1))

    result = cleanup_old_tasks(days_old=5)
    assert Task.objects.filter(pk=recent.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_old_tasks_include_executions_deletes_them(user):
    from apps.tasks.cleanup.cleanup_old_tasks import cleanup_old_tasks
    from apps.tasks.models import Task, TaskExecution

    now = timezone.now()
    t = Task.objects.create(
        name="exec_cleanup", function_name="hello_world", task_data={}, created_by=user, status="completed"
    )
    Task.objects.filter(pk=t.pk).update(completed_at=now - timedelta(days=10))
    exec_ = TaskExecution.objects.create(task=t, status="completed")

    result = cleanup_old_tasks(days_old=5, include_executions=True)
    assert result["status"] == "success"
    assert not TaskExecution.objects.filter(pk=exec_.pk).exists()


# ---------------------------------------------------------------------------
# cleanup_metrics_data
# ---------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_dry_run():
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data
    from apps.tasks.models import HourlyMetricsCollection

    old_ts = timezone.now() - timedelta(days=10)
    coll = HourlyMetricsCollection.objects.create(
        collector_type="unified_jobs",
        collection_timestamp=old_ts.replace(minute=0, second=0, microsecond=0),
        raw_data={},
        status="collected",
    )

    result = cleanup_metrics_data(hourly_retention_days=7, dry_run=True)
    assert result["status"] == "success"
    assert result["results"]["hourly_collections"]["deleted"] == 0
    assert HourlyMetricsCollection.objects.filter(pk=coll.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_deletes_old_hourly():
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data
    from apps.tasks.models import HourlyMetricsCollection

    old_ts = timezone.now() - timedelta(days=10)
    HourlyMetricsCollection.objects.create(
        collector_type="unified_jobs",
        collection_timestamp=old_ts.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1),
        raw_data={},
        status="collected",
    )

    result = cleanup_metrics_data(hourly_retention_days=7)
    assert result["status"] == "success"
    assert result["results"]["hourly_collections"]["deleted"] >= 1


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_keeps_recent_hourly():
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data
    from apps.tasks.models import HourlyMetricsCollection

    recent_ts = timezone.now() - timedelta(hours=1)
    coll = HourlyMetricsCollection.objects.create(
        collector_type="unified_jobs",
        collection_timestamp=recent_ts.replace(minute=0, second=0, microsecond=0),
        raw_data={},
        status="collected",
    )

    result = cleanup_metrics_data(hourly_retention_days=7)
    assert HourlyMetricsCollection.objects.filter(pk=coll.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_deletes_old_daily_summary():
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data
    from apps.tasks.models import DailyMetricsSummary

    old_date = timezone.now().date() - timedelta(days=35)
    summary = DailyMetricsSummary.objects.create(summary_date=old_date)

    result = cleanup_metrics_data(daily_retention_days=30)
    assert result["status"] == "success"
    assert not DailyMetricsSummary.objects.filter(pk=summary.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_deletes_old_sent_payload():
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data
    from apps.tasks.models import AnonymizedMetricsPayload

    old_date = timezone.now().date() - timedelta(days=10)
    payload = AnonymizedMetricsPayload.objects.create(
        summary_date=old_date,
        anonymized_data={"data": "x"},
        status="sent",
    )
    AnonymizedMetricsPayload.objects.filter(pk=payload.pk).update(sent_at=timezone.now() - timedelta(days=10))

    result = cleanup_metrics_data(payload_retention_days=7)
    assert result["status"] == "success"
    assert not AnonymizedMetricsPayload.objects.filter(pk=payload.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_deletes_old_analytics_payload():
    from apps.analytics.models import AnalyticsPayload
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    now = timezone.now()
    row = AnalyticsPayload.objects.create(collector="controller.config", started_at=now, finished_at=now, payload={})
    AnalyticsPayload.objects.filter(pk=row.pk).update(created=timezone.now() - timedelta(days=400))

    result = cleanup_metrics_data(analytics_retention_days=90)
    assert result["status"] == "success"
    assert result["results"]["analytics_payloads"]["deleted"] >= 1
    assert not AnalyticsPayload.objects.filter(pk=row.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_keeps_recent_analytics_payload():
    from apps.analytics.models import AnalyticsPayload
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    now = timezone.now()
    row = AnalyticsPayload.objects.create(collector="controller.config", started_at=now, finished_at=now, payload={})

    result = cleanup_metrics_data(analytics_retention_days=90)
    assert result["status"] == "success"
    assert result["results"]["analytics_payloads"]["deleted"] == 0
    assert AnalyticsPayload.objects.filter(pk=row.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_dry_run_keeps_old_analytics_payload():
    from apps.analytics.models import AnalyticsPayload
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    now = timezone.now()
    row = AnalyticsPayload.objects.create(collector="controller.config", started_at=now, finished_at=now, payload={})
    AnalyticsPayload.objects.filter(pk=row.pk).update(created=timezone.now() - timedelta(days=400))

    result = cleanup_metrics_data(analytics_retention_days=90, dry_run=True)
    assert result["status"] == "success"
    assert result["results"]["analytics_payloads"]["found"] >= 1
    assert result["results"]["analytics_payloads"]["deleted"] == 0
    assert AnalyticsPayload.objects.filter(pk=row.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_deletes_old_api_usage_counters():
    from apps.analytics.models import APIUsageCounter
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    row = APIUsageCounter.objects.create(
        usage_date=timezone.now().date() - timedelta(days=400),
        endpoint_name="analytics:v1:root",
        status_class=2,
        request_count=5,
    )

    result = cleanup_metrics_data(analytics_retention_days=90)
    assert result["status"] == "success"
    assert result["results"]["api_usage_counters"]["deleted"] >= 1
    assert not APIUsageCounter.objects.filter(pk=row.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_keeps_recent_api_usage_counters():
    from apps.analytics.models import APIUsageCounter
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    row = APIUsageCounter.objects.create(
        usage_date=timezone.now().date() - timedelta(days=1),
        endpoint_name="analytics:v1:root",
        status_class=2,
        request_count=5,
    )

    result = cleanup_metrics_data(analytics_retention_days=90)
    assert result["status"] == "success"
    assert result["results"]["api_usage_counters"]["deleted"] == 0
    assert APIUsageCounter.objects.filter(pk=row.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_dry_run_keeps_old_api_usage_counters():
    from apps.analytics.models import APIUsageCounter
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    row = APIUsageCounter.objects.create(
        usage_date=timezone.now().date() - timedelta(days=400),
        endpoint_name="analytics:v1:root",
        status_class=2,
        request_count=5,
    )

    result = cleanup_metrics_data(analytics_retention_days=90, dry_run=True)
    assert result["status"] == "success"
    assert result["results"]["api_usage_counters"]["found"] >= 1
    assert result["results"]["api_usage_counters"]["deleted"] == 0
    assert APIUsageCounter.objects.filter(pk=row.pk).exists()


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_uses_controller_retention_when_not_overridden():
    from apps.analytics.models import AnalyticsPayload
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    now = timezone.now()
    row = AnalyticsPayload.objects.create(collector="controller.config", started_at=now, finished_at=now, payload={})
    AnalyticsPayload.objects.filter(pk=row.pk).update(created=now - timedelta(days=60))

    with patch(
        "apps.tasks.cleanup.cleanup_metrics_data.get_controller_retention_days", return_value=30
    ) as mock_retention:
        result = cleanup_metrics_data(awx_database="custom_db")

    mock_retention.assert_called_once_with()
    assert result["status"] == "success"
    assert result["retention_policies"]["analytics_days"] == 30
    assert not AnalyticsPayload.objects.filter(pk=row.pk).exists()


@pytest.mark.unit
def test_cleanup_metrics_data_rejects_non_positive_analytics_override():
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    result = cleanup_metrics_data(analytics_retention_days=0)

    assert result["status"] == "error"
    assert "analytics_retention_days must be > 0" in result["error"]


# ---------------------------------------------------------------------------
# cleanup_activitystream
# ---------------------------------------------------------------------------
@pytest.mark.unit
def test_cleanup_activitystream_invalid_days_negative():
    from apps.tasks.cleanup.cleanup_activitystream import cleanup_activitystream

    result = cleanup_activitystream(days_old=-1)
    assert result["status"] == "error"
    assert "positive integer" in result["error"]


@pytest.mark.unit
def test_cleanup_activitystream_invalid_days_zero():
    from apps.tasks.cleanup.cleanup_activitystream import cleanup_activitystream

    result = cleanup_activitystream(days_old=0)
    assert result["status"] == "error"


@pytest.mark.unit
def test_cleanup_activitystream_invalid_days_string():
    from apps.tasks.cleanup.cleanup_activitystream import cleanup_activitystream

    result = cleanup_activitystream(days_old="seven")
    assert result["status"] == "error"


@pytest.mark.unit
def test_cleanup_activitystream_dry_run_no_delete():
    from apps.tasks.cleanup.cleanup_activitystream import cleanup_activitystream

    mock_qs = MagicMock()
    mock_qs.count.return_value = 5
    mock_entry = MagicMock()
    mock_entry.objects.filter.return_value = mock_qs

    with patch("ansible_base.activitystream.models.Entry", mock_entry):
        result = cleanup_activitystream(days_old=7, dry_run=True)

    assert result["status"] == "success"
    assert result["found"] == 5
    assert result["deleted"] == 0
    mock_qs.delete.assert_not_called()


@pytest.mark.unit
def test_cleanup_activitystream_deletes_old_entries():
    from apps.tasks.cleanup.cleanup_activitystream import cleanup_activitystream

    mock_qs = MagicMock()
    mock_qs.count.return_value = 10
    mock_qs.delete.return_value = (10, {"dab_activitystream.Entry": 10})
    mock_entry = MagicMock()
    mock_entry.objects.filter.return_value = mock_qs

    with patch("ansible_base.activitystream.models.Entry", mock_entry):
        result = cleanup_activitystream(days_old=7)

    assert result["status"] == "success"
    assert result["deleted"] == 10
    mock_qs.delete.assert_called_once()


@pytest.mark.unit
def test_cleanup_activitystream_dry_run_zero_entries():
    from apps.tasks.cleanup.cleanup_activitystream import cleanup_activitystream

    mock_qs = MagicMock()
    mock_qs.count.return_value = 0
    mock_entry = MagicMock()
    mock_entry.objects.filter.return_value = mock_qs

    with patch("ansible_base.activitystream.models.Entry", mock_entry):
        result = cleanup_activitystream(days_old=7, dry_run=True)

    assert result["status"] == "success"
    assert result["found"] == 0


# ---------------------------------------------------------------------------
# cleanup_metrics_data retention validation (regression: no partial deletes)
# ---------------------------------------------------------------------------
RETENTION_SETTINGS = (
    "hourly_retention_days",
    "daily_retention_days",
    "payload_retention_days",
    "analytics_retention_days",
)
_RETENTION_POLICY_KEYS = {
    "hourly_retention_days": "hourly_days",
    "daily_retention_days": "daily_days",
    "payload_retention_days": "payload_days",
    "analytics_retention_days": "analytics_days",
}


def _create_old_rows():
    """Create one old (deletable) row per table cleanup touches; return [(model, pk)]."""
    from apps.analytics.models import AnalyticsPayload, APIUsageCounter
    from apps.tasks.models import AnonymizedMetricsPayload, DailyMetricsSummary, HourlyMetricsCollection

    now = timezone.now()
    rows = [
        HourlyMetricsCollection.objects.create(
            collector_type="unified_jobs",
            collection_timestamp=now.replace(minute=0, second=0, microsecond=0) - timedelta(days=30),
            raw_data={},
            status="collected",
        ),
        DailyMetricsSummary.objects.create(summary_date=now.date() - timedelta(days=35)),
        AnonymizedMetricsPayload.objects.create(
            summary_date=now.date() - timedelta(days=10),
            anonymized_data={"data": "old"},
            status="sent",
            sent_at=now - timedelta(days=10),
        ),
    ]
    old_unsent = AnonymizedMetricsPayload.objects.create(
        summary_date=now.date() - timedelta(days=40),
        anonymized_data={"data": "old-unsent"},
        status="failed",
    )
    AnonymizedMetricsPayload.objects.filter(pk=old_unsent.pk).update(created=now - timedelta(days=40))
    rows.append(old_unsent)
    old_analytics = AnalyticsPayload.objects.create(
        collector="controller.config", started_at=now, finished_at=now, payload={}
    )
    AnalyticsPayload.objects.filter(pk=old_analytics.pk).update(created=now - timedelta(days=400))
    rows.append(old_analytics)
    rows.append(
        APIUsageCounter.objects.create(
            usage_date=now.date() - timedelta(days=400),
            endpoint_name="analytics:v1:root",
            status_class=2,
            request_count=5,
        )
    )
    return [(type(row), row.pk) for row in rows]


def _assert_all_present(rows):
    for model, pk in rows:
        assert model.objects.filter(pk=pk).exists(), f"{model.__name__} pk={pk} was deleted"


def _valid_kwargs(overrides):
    kwargs = {"analytics_retention_days": 90}
    kwargs.update(overrides)
    return kwargs


def _run_without_deletes(kwargs):
    """Run cleanup_metrics_data with _delete_old_rows wrapped in a spy."""
    import importlib

    # The package re-exports the cleanup_metrics_data function, so import the module explicitly.
    cleanup_module = importlib.import_module("apps.tasks.cleanup.cleanup_metrics_data")

    with patch.object(cleanup_module, "_delete_old_rows", wraps=cleanup_module._delete_old_rows) as mock_delete:
        result = cleanup_module.cleanup_metrics_data(**kwargs)
    return result, mock_delete


@pytest.mark.unit
@pytest.mark.parametrize("retention_kwarg", RETENTION_SETTINGS)
@pytest.mark.parametrize("bad_value", [True, False, 1.5, float("nan"), float("inf"), "seven", "7.5", 0, -1])
def test_cleanup_metrics_data_rejects_bad_retention_values(retention_kwarg, bad_value):
    """Bools, non-integer floats, non-numeric strings and non-positive ints are rejected, never truncated."""
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    result = cleanup_metrics_data(**_valid_kwargs({retention_kwarg: bad_value}))

    assert result["status"] == "error"
    assert retention_kwarg in result["error"]


@pytest.mark.unit
@pytest.mark.parametrize("retention_kwarg", ["hourly_retention_days", "daily_retention_days", "payload_retention_days"])
def test_cleanup_metrics_data_explicit_none_rejected(retention_kwarg):
    """None is malformed for every setting except analytics_retention_days (documented Controller override)."""
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    result = cleanup_metrics_data(**_valid_kwargs({retention_kwarg: None}))

    assert result["status"] == "error"
    assert retention_kwarg in result["error"]


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("retention_kwarg", RETENTION_SETTINGS)
def test_cleanup_metrics_data_invalid_retention_deletes_nothing(retention_kwarg):
    old_rows = _create_old_rows()

    result, mock_delete = _run_without_deletes(_valid_kwargs({retention_kwarg: "seven"}))

    assert result["status"] == "error"
    assert retention_kwarg in result["error"]
    mock_delete.assert_not_called()
    _assert_all_present(old_rows)


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize(
    "retention_kwarg,giant_value",
    [
        *((setting, 10**18) for setting in RETENTION_SETTINGS),
        ("daily_retention_days", 800_000),
        # Digit strings past sys.get_int_max_str_digits(): int() raises ValueError.
        *((setting, "9" * 5000) for setting in RETENTION_SETTINGS),
        # Under the digit limit but too large for any date/timedelta.
        ("daily_retention_days", "8" * 4000),
    ],
)
def test_cleanup_metrics_data_giant_retention_deletes_nothing(retention_kwarg, giant_value):
    """Values too large for int() or date arithmetic must error before any table is touched.

    10**18 overflows the timedelta constructor; 800_000 fits in a timedelta but underflows the date
    ordinal; long digit strings exceed the int() digit limit (or the datetime range).
    """
    old_rows = _create_old_rows()

    result, mock_delete = _run_without_deletes(_valid_kwargs({retention_kwarg: giant_value}))

    assert result["status"] == "error"
    assert retention_kwarg in result["error"]
    mock_delete.assert_not_called()
    _assert_all_present(old_rows)


@pytest.mark.unit
@pytest.mark.parametrize("retention_kwarg", RETENTION_SETTINGS)
def test_cleanup_metrics_data_huge_digit_string_error_does_not_echo_input(retention_kwarg):
    """The named error for an enormous digit string must not echo the input back."""
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    huge = "9" * 5000
    result = cleanup_metrics_data(**_valid_kwargs({retention_kwarg: huge}))

    assert result["status"] == "error"
    assert retention_kwarg in result["error"]
    assert huge not in result["error"]
    assert len(result["error"]) < 200


@pytest.mark.unit
def test_cleanup_metrics_data_under_limit_digit_string_error_does_not_echo_input():
    """Convertible-but-astronomical digit strings error without echoing the input either."""
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    huge = "8" * 4000
    result = cleanup_metrics_data(**_valid_kwargs({"daily_retention_days": huge}))

    assert result["status"] == "error"
    assert "daily_retention_days" in result["error"]
    assert huge not in result["error"]
    assert len(result["error"]) < 200


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("retention_kwarg", RETENTION_SETTINGS)
@pytest.mark.parametrize("good_value", ["7", 7.0, 7])
def test_cleanup_metrics_data_accepts_positive_integer_values(retention_kwarg, good_value):
    """Positive integer strings and integral floats are retained, not truncated or rejected."""
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    result = cleanup_metrics_data(dry_run=True, **_valid_kwargs({retention_kwarg: good_value}))

    assert result["status"] == "success"
    assert result["retention_policies"][_RETENTION_POLICY_KEYS[retention_kwarg]] == 7


@pytest.mark.unit
@pytest.mark.django_db
def test_cleanup_metrics_data_analytics_none_uses_controller_retention():
    """Documented override: analytics_retention_days=None defers to the Controller schedule."""
    from apps.tasks.cleanup.cleanup_metrics_data import cleanup_metrics_data

    with patch("apps.tasks.cleanup.cleanup_metrics_data.get_controller_retention_days", return_value=30):
        result = cleanup_metrics_data(analytics_retention_days=None, dry_run=True)

    assert result["status"] == "success"
    assert result["retention_policies"]["analytics_days"] == 30
