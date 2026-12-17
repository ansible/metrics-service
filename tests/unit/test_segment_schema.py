"""Tests for the final anonymized Segment payload contract."""

import json
import sys

import pytest
from pydantic import ValidationError

from apps.tasks.segment_types import segment_payload_adapter
from tools.validate_segment_contract import main as validate_payload

pytestmark = pytest.mark.unit
payload_adapter = segment_payload_adapter()


def valid_payload() -> dict:
    """Return a minimal structurally valid final payload."""
    return {
        "statistics": {
            "rollup_period_execution_environments_total": None,
            "rollup_period_EE_default_total": None,
            "rollup_period_EE_custom_total": None,
            "rollup_period_jobs_total": 0,
            "rollup_period_jobs_successful": 0,
            "rollup_period_jobs_failed": 0,
            "rollup_period_jobs_duration_all_statuses_seconds": 0,
            "rollup_period_jobs_successful_duration_total_seconds": 0,
            "rollup_period_jobs_failed_duration_total_seconds": 0,
            "rollup_period_organizations_total": 0,
            "rollup_period_forks_total": 0,
            "rollup_period_templates_total": 0,
            "rollup_period_inventories_total": 0,
            "rollup_period_unique_hosts_total": 0,
            "rollup_period_job_host_pairs_total": None,
            "rollup_period_successful_hosts_total": 0,
            "rollup_period_failed_hosts_total": 0,
            "rollup_period_unreachable_hosts_total": 0,
            "rollup_period_indirect_managed_nodes_all_total": 0,
            "rollup_period_tasks_total": 0,
            "rollup_period_task_ok_total": 0,
            "rollup_period_task_failed_total": 0,
            "rollup_period_task_skipped_total": 0,
            "rollup_period_task_unreachable_total": 0,
            "rollup_period_task_ignored_total": 0,
        },
        "rollup_period_ansible_versions": [],
        "rollup_period_scm_types": [],
        "rollup_period_credential_types": [],
        "jobs_by_job_type": [],
        "jobs_by_launch_type": [],
        "jobs_by_ansible_version": [],
        "jobs_by_controller_version": [],
        "jobs_by_installed_collections_versions": [],
        "table_metadata": {},
        "controller_versions": [],
        "feature_flags": [],
        "observability_by_tasks": [],
        "indirect_nodes_by_collection": [],
        "indirect_nodes_by_module": [],
        "summary_metadata": {
            "summary_date": "2026-09-22",
            "hourly_collections_count": 24,
            "missing_hours": [],
            "aggregation_timestamp": None,
            "install_type": "containerized",
        },
        "leaderboard_telemetry": {"enabled": None, "observed_at": "2026-09-23T00:00:00+00:00"},
        "api_usage_telemetry": {
            "available": True,
            "total_requests": 1,
            "by_endpoint": {"reports": {"1xx": 0, "2xx": 1, "3xx": 0, "4xx": 0, "5xx": 0}},
        },
        "dashboard_telemetry": [
            {
                "task_name": "collect_dashboard_reports_initial_data",
                "success": True,
                "collection_duration_ms": 12.5,
                "number_of_records_processed": 10,
                "database_query_time_ms": None,
                "cache_hit_rate": None,
            }
        ],
    }


def test_valid_final_payload_passes_validation(tmp_path, monkeypatch, capsys):
    """The CLI accepts a JSON capture including all service telemetry."""
    path = tmp_path / "payload.json"
    path.write_text(json.dumps(valid_payload()))
    monkeypatch.setattr(sys, "argv", ["validate_segment_contract", str(path)])
    validate_payload()
    assert "ALL CHECKS PASSED" in capsys.readouterr().out


@pytest.mark.parametrize("contents", [None, "invalid JSON", "{}"])
def test_cli_reports_invalid_payload(tmp_path, monkeypatch, capsys, contents):
    path = tmp_path / "payload.json"
    if contents is not None:
        path.write_text(contents)
    monkeypatch.setattr(sys, "argv", ["validate_segment_contract", str(path)])
    with pytest.raises(SystemExit) as exc:
        validate_payload()
    output = capsys.readouterr()
    assert not output.out
    assert str(path) in (output.err or str(exc.value))


def test_missing_required_utility_field_fails_validation():
    """Required fields inherited from metrics-utility remain enforced."""
    payload = valid_payload()
    del payload["statistics"]["rollup_period_jobs_total"]

    with pytest.raises(ValidationError, match="rollup_period_jobs_total"):
        payload_adapter.validate_python(payload, strict=True)


def test_unknown_service_field_fails_validation():
    """Strict validation rejects fields outside the final contract."""
    payload = valid_payload()
    payload["unexpected"] = True

    with pytest.raises(ValidationError, match="unexpected"):
        payload_adapter.validate_python(payload, strict=True)


def test_schema_contains_service_sections():
    """Generated schema exposes the service-owned payload sections."""
    schema = payload_adapter.json_schema(ref_template="#/components/schemas/{model}")

    assert {"summary_metadata", "dashboard_telemetry", "leaderboard_telemetry", "api_usage_telemetry"} <= set(
        schema["required"]
    )
