"""Feature flags are evaluated afresh for every dispatcherd tick."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.tasks.cron_scheduler import UnifiedTaskScheduler
from apps.tasks.models import Task
from apps.tasks.task_groups import ANONYMIZATION_GROUP, METRICS_COLLECTION_GROUP, get_all_enabled_tasks

pytestmark = [pytest.mark.unit, pytest.mark.django_db]


@override_settings(FEATURE={"METRICS_COLLECTION": True, "ANONYMIZED_DATA_COLLECTION": True})
def test_get_all_enabled_tasks_includes_feature_flag():
    tasks = get_all_enabled_tasks()
    for group, flag in [
        (METRICS_COLLECTION_GROUP, "METRICS_COLLECTION"),
        (ANONYMIZATION_GROUP, "ANONYMIZED_DATA_COLLECTION"),
    ]:
        for definition in group.tasks:
            if definition["task_id"] in tasks:
                assert tasks[definition["task_id"]]["feature_flag"] == flag


@pytest.mark.parametrize("cron", [None, "* * * * *"])
def test_disabled_then_enabled_without_restart(cron):
    now = timezone.now()
    task = Task.objects.create(
        name="flagged",
        function_name="hello_world",
        cron_expression=cron,
        next_run_at=now,
        task_data={"_feature_flag": "METRICS_COLLECTION"},
    )
    scheduler = UnifiedTaskScheduler()
    with (
        patch("apps.tasks.tasks_system.submit_task_to_dispatcher") as publish,
        patch("apps.tasks.task_groups.get_feature_enabled_from_db", side_effect=[False, True]),
    ):
        scheduler._dispatch_due_tasks()
        publish.assert_not_called()
        assert not Task.objects.filter(name__startswith="flagged (Execution").exists()
        with patch("apps.tasks.cron_scheduler.timezone.now", return_value=now + timedelta(minutes=1)):
            scheduler._dispatch_due_tasks()
        publish.assert_called_once()
        published = publish.call_args.args[0]
        assert published.cron_expression is None
        assert (published.pk == task.pk) == (cron is None)


def test_flag_lookup_failure_does_not_block_other_work():
    Task.objects.create(name="flagged", function_name="hello_world", task_data={"_feature_flag": "METRICS_COLLECTION"})
    enabled = Task.objects.create(name="unconditional", function_name="hello_world")
    with (
        patch("apps.tasks.tasks_system.submit_task_to_dispatcher") as publish,
        patch("apps.tasks.task_groups.get_feature_enabled_from_db", side_effect=RuntimeError("unavailable")),
    ):
        UnifiedTaskScheduler()._dispatch_due_tasks()
    publish.assert_called_once_with(enabled)
