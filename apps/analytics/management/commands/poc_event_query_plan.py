"""Inspect Controller event indexes and the exact SQL used by the Parquet collectors."""

import json
from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import connections, transaction

LEAF_INDEXES = """
    WITH leaves AS (
        SELECT relid FROM pg_partition_tree('main_jobevent') WHERE isleaf
        UNION SELECT 'main_jobevent'::regclass WHERE pg_get_partkeydef('main_jobevent'::regclass) IS NULL
    )
    SELECT l.relid::regclass::text,
           coalesce(bool_or(pg_get_indexdef(i.indexrelid, 1, true) = 'modified'), false),
           coalesce(bool_or(pg_get_indexdef(i.indexrelid, 1, true) = 'job_id'
                     AND pg_get_indexdef(i.indexrelid, 2, true) = 'job_created'
                     AND pg_get_indexdef(i.indexrelid, 3, true) = 'event'), false)
      FROM leaves l LEFT JOIN pg_index i ON i.indrelid = l.relid AND i.indisvalid AND i.indisready
        AND i.indpred IS NULL AND i.indexrelid IN (
            SELECT c.oid FROM pg_class c JOIN pg_am am ON am.oid = c.relam WHERE am.amname = 'btree'
        )
     GROUP BY l.relid ORDER BY 1
"""


class QueryOnly:
    def sql(self, db, query, params=None):
        return query, params


class Command(BaseCommand):
    help = "Show partition/index coverage and EXPLAIN for a raw or rollup window (no event output)."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("dataset", choices=("raw", "rollup"))
        parser.add_argument("--since", type=datetime.fromisoformat, required=True)
        parser.add_argument("--until", type=datetime.fromisoformat, required=True)
        parser.add_argument("--analyze", action="store_true", help="Execute the SELECT to measure actual rows and I/O")
        parser.add_argument("--timeout-ms", type=int, default=30000)

    def handle(self, *args, **options):
        from metrics_utility.library.collectors.controller import events_table, main_jobevent_service

        since, until = options["since"], options["until"]
        if since.tzinfo is None or until.tzinfo is None or since >= until or options["timeout_ms"] < 1:
            raise CommandError("Use ordered timezone-aware bounds and a positive timeout")
        db = connections["awx"]
        with transaction.atomic(using=db.alias), db.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT set_config('statement_timeout', %s, true)", [str(options["timeout_ms"])])
            cur.execute("SELECT pg_get_partkeydef('main_jobevent'::regclass)")
            partition_key = cur.fetchone()[0]
            cur.execute(LEAF_INDEXES)
            leaves = cur.fetchall()
            cur.execute(
                "SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid = 'main_unifiedjob'::regclass "
                "AND indisvalid AND indisready AND pg_get_indexdef(indexrelid, 1, true) = 'finished'"
            )
            finished_indexes = [row[0] for row in cur.fetchall()]
            params = {"db": db, "output": QueryOnly(), "since": since, "until": until}
            if options["dataset"] == "raw":
                query, bounds = events_table(**params, ordered=False).gather()
            else:
                query, bounds = main_jobevent_service(**params).gather()
            explain = "EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) " if options["analyze"] else "EXPLAIN (FORMAT TEXT) "
            cur.execute(explain + "DECLARE event_probe NO SCROLL CURSOR FOR " + query, bounds)
            plan = "\n".join(row[0] for row in cur.fetchall())
        inventory = {
            "partition_key": partition_key,
            "leaves": len(leaves),
            "missing_modified_btree": [name for name, modified, _ in leaves if not modified],
            "missing_job_created_event_btree": [name for name, _, composite in leaves if not composite],
            "finished_indexes": finished_indexes,
        }
        return json.dumps(inventory, indent=2) + "\n" + plan
