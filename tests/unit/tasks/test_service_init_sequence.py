"""The initialization script prepares messaging before registering tasks."""

import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.unit
@pytest.mark.parametrize("fail_setup", [False, True])
def test_init_runs_service_broker_setup_before_system_tasks(tmp_path, fail_setup):
    calls = tmp_path / "calls"
    python = tmp_path / "python"
    python.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS_FILE"\n'
        'if [ "$FAIL_SETUP" = 1 ] && [ "$2" = setup_service_broker ]; then exit 1; fi\n'
    )
    python.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CALLS_FILE": str(calls),
        "FAIL_SETUP": str(int(fail_setup)),
    }
    script = Path(__file__).resolve().parents[3] / "scripts" / "init.sh"
    result = subprocess.run(["/bin/sh", str(script)], env=env, capture_output=True, text=True, check=False)
    commands = calls.read_text().splitlines()

    assert "manage.py setup_service_broker" in commands
    if fail_setup:
        assert result.returncode != 0
        assert "manage.py metrics_service init-system-tasks" not in commands
    else:
        assert result.returncode == 0
        assert commands.index("manage.py setup_service_broker") < commands.index(
            "manage.py metrics_service init-system-tasks"
        )
