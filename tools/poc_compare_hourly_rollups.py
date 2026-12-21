"""Compare one committed hour to the legacy collectors on the same, quiescent test Controller.

Run with `manage.py shell < tools/poc_compare_hourly_rollups.py` and POC_COMPARE_HOUR set to
a seeded hour. This is a fixture oracle: it deliberately queries Controller and never sends data.
"""

import os
import sys
from datetime import datetime, timedelta

from apps.analytics.exclusions import apply_exclusions
from apps.analytics.registry import get_entry_by_type
from apps.core.json_utils import to_jsonable
from apps.tasks.collectors.collect_hourly_metrics import _get_hourly_collectors
from apps.tasks.collectors.parquet_daily_rollup import generation_for_window, read_dataset
from apps.tasks.utils import get_db_connection


def compare_hour(start: datetime) -> None:
    """Compare the rollup content that each source would write to service PostgreSQL."""
    end = start + timedelta(hours=1)
    path, manifest = generation_for_window(start, end)
    source_db = get_db_connection("awx")
    for kind, config in _get_hourly_collectors().items():
        if not config.get("persist_to_hourly", True):
            continue
        entry = get_entry_by_type(kind)
        live = config["collector_func"](db=source_db, since=start, until=end).gather()
        live = apply_exclusions(live, entry.exclude_columns, entry.key_field)
        stored = read_dataset(path, manifest, entry.name)
        processor = config["rollup_processor"]
        if to_jsonable(processor().prepare(live)) != to_jsonable(processor().prepare(stored)):
            raise ValueError(f"Live and Parquet rollups differ for {entry.name} at {start.isoformat()}")
        sys.stdout.write(f"Matched {entry.name} rollup for {start.isoformat()}\n")


compare_hour(datetime.fromisoformat(os.environ["POC_COMPARE_HOUR"]))
