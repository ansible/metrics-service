"""SQL Server task locks retain exclusive and non-blocking behavior."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from apps.tasks.utils import run_with_lock


@pytest.mark.unit
@pytest.mark.parametrize("acquired", [True, False])
def test_sql_server_task_lock_only_runs_when_acquired(acquired):
    @contextmanager
    def advisory_lock(key, *, wait):
        assert key == "collector-lock"
        assert wait is False
        yield acquired

    ran = []
    with (
        patch("django.db.connection", SimpleNamespace(vendor="microsoft")),
        patch("django.db.close_old_connections"),
        patch("ansible_base.lib.utils.db.advisory_lock", advisory_lock),
    ):
        result = run_with_lock("collector-lock", "collector", lambda: ran.append(True) or {"status": "success"})

    assert ran == ([True] if acquired else [])
    assert result["status"] == ("success" if acquired else "error")
