"""Queue routing used by the scheduler."""

import pytest


@pytest.mark.unit
class TestQueueRouting:
    def test_get_queue_for_function_known_functions(self):
        """Test queue mapping for known functions."""
        from apps.tasks.tasks import get_queue_for_function

        # Test specific queue mappings
        assert get_queue_for_function("cleanup_old_tasks") == "maintenance"
        assert get_queue_for_function("daily_metrics_rollup") == "metrics"

    def test_get_queue_for_function_unknown_function(self):
        """Test queue mapping for unknown function."""
        from apps.tasks.tasks import get_queue_for_function

        assert get_queue_for_function("unknown_function") == "maintenance"


@pytest.mark.parametrize(
    "function_name,expected_queue",
    [
        # Maintenance tasks
        ("hello_world", "maintenance"),
        ("cleanup_old_tasks", "maintenance"),
        ("cleanup_activitystream", "maintenance"),
        # Metrics tasks
        ("collect_hourly_metrics", "metrics"),
        ("collect_snapshot_metrics", "metrics"),
        ("collect_daily_metrics", "metrics"),
        ("daily_metrics_rollup", "metrics"),
        ("daily_anonymize_and_prepare", "metrics"),
        ("send_anonymized_to_segment", "metrics"),
        ("cleanup_metrics_data", "metrics"),
        # Dashboard tasks
        ("collect_dashboard_reports_initial_data", "dashboard"),
        ("collect_dashboard_reports_data", "dashboard"),
        ("cleanup_dashboard_reports_old_data", "dashboard"),
        # Unknown function (default)
        ("unknown_function", "maintenance"),
    ],
)
def test_queue_mapping_parametrized(function_name, expected_queue):
    """Test queue mapping for all known functions."""
    from apps.tasks.tasks import get_queue_for_function

    assert get_queue_for_function(function_name) == expected_queue
