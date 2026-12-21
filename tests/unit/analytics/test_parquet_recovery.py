"""A failed catch-up must resume the same hourly slots as the recurring collector."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest


@pytest.mark.unit
def test_resume_after_interruption(tmp_path, settings, monkeypatch):
    """Keep the first published hour and only recollect the interrupted one."""
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    pytest.importorskip("metrics_utility.library.collectors.row_batches")
    from apps.analytics import parquet_generation as parquet

    settings.POC_ANALYTICS_STORE = str(tmp_path)
    source = UUID(int=1)
    first = datetime(2025, 1, 1, tzinfo=UTC)
    hour = timedelta(hours=1)
    calls = []

    def publish(_connection, source, since, until):
        calls.append(since)
        if len(calls) == 2:
            raise OSError("interrupted")
        key = parquet.window_generation_id(source, since, until)
        path = tmp_path / str(key)
        path.mkdir()
        file = path / "controller.example.parquet"
        pq.write_table(pa.table({"id": [1]}), file)
        manifest = {
            "generation": str(key),
            "source": str(source),
            "since": since.isoformat(),
            "until": until.isoformat(),
            "datasets": {"controller.example": {"rows": 1, "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}},
        }
        (path / "manifest.json").write_text(json.dumps(manifest))
        return manifest

    monkeypatch.setattr(parquet, "collect", publish)
    with pytest.raises(OSError, match="interrupted"):
        list(parquet.collect_hours(None, source, first, first + 2 * hour))
    recovered = list(parquet.collect_hours(None, source, first, first + 2 * hour))
    assert calls == [first, first + hour, first + hour]
    assert [m["since"] for m in recovered] == [first.isoformat(), (first + hour).isoformat()]

    with (tmp_path / recovered[0]["generation"] / "controller.example.parquet").open("ab") as file:
        file.write(b"changed")
    with pytest.raises(ValueError, match="Checksum mismatch"):
        list(parquet.collect_hours(None, source, first, first + 2 * hour))
    assert len(calls) == 3
