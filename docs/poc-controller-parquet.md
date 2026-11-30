# ANSTRAT-2255: Controller → Parquet → DuckDB

For the full registry, HCC and Segment delivery, scheduled collection and BI reads, see the [end-to-end pipeline](poc-analytics-pipeline.md).

This manual pilot snapshots **`controller.host_metric_summary_monthly_table`** using the existing Metrics Utility collector and the service’s `awx` database connection. It writes seven typed fields per row under a local store root. The data comes from Controller; the command does not synthesize rows, change schedules or write to Controller.

## Install the paired branches

From the `metrics-service` worktree, with the matching `metrics-utility` worktree alongside it:

```sh
uv sync --locked --extra parquet-poc
uv pip install --no-deps -e ../metrics-utility
```

Use `.venv/bin/python` below: another `uv sync` can replace the pilot Utility with the published version, which does not have `RowBatchOutput`. Existing service installs need neither optional native dependency.

## Try it without a Controller

```sh
bash tools/poc_controller_parquet_smoke.sh
```

Requires `initdb`, `pg_ctl` and `psql` on PATH. The script starts its own Unix-socket-only PostgreSQL server, seeds two Controller-shaped tables, grants the service user SELECT only, invokes the real management command and compares all stored rows to SQL using DuckDB. It also tests two simultaneous writers, failed publication, a verified empty result, a wrong source UUID, offline restore and corruption. Set `POC_SAMPLE_DIR` to a **new** directory to keep the verified synthetic sample after the database is removed.

## Collect from a configured Controller

Configure the normal Metrics Service `awx` DB alias using a read-only role with SELECT on `conf_setting` and `main_hostmetricsummarymonthly`. Obtain that Controller’s expected `INSTALL_UUID` independently. Choose a service-owned persistent local directory:

```sh
.venv/bin/python manage.py poc_controller_parquet \
    --store "$STORE_ROOT" --expected-source "$CONTROLLER_INSTALL_UUID"
```

Output is JSON containing `status` (`published` or `existing`), `directory`, source identity, UTC daily snapshot slot, schema version, observed time, row count and SHA-256. Each committed directory contains `manifest.json` and `data.parquet`. The slot is **when the snapshot was taken**, not the month represented by its `date` column. A retry on the same UTC day verifies the first committed observation rather than replacing it with current data.

```sh
# SNAPSHOT is the 'directory' returned above. Neither operation needs Controller.
.venv/bin/python manage.py poc_controller_parquet --verify "$SNAPSHOT"
.venv/bin/python - "$SNAPSHOT/data.parquet" <<'PY'
import sys, duckdb
with duckdb.connect() as db:
    print(db.execute("SELECT date, license_consumed FROM read_parquet(?) ORDER BY date", [sys.argv[1]]).fetchall())
PY
```

For an offline restore, copy the committed `dataset/source/slot` tree to another root and verify from that root. Verification checks identity/slot against the directory, file SHA-256, Arrow schema and DuckDB row count. Read exact paths from committed manifests, never a recursive glob: interrupted processes may leave `.stage-*` directories.

**Limits:** local POSIX rename is the publication boundary. This proves concurrent publication on one filesystem, not power-loss durability, cross-dataset generations, signed manifests, S3/PVC support, retention/compaction, or source trust beyond an explicit UUID check. The existing JSON, dashboard and export paths continue to use their current sources.
