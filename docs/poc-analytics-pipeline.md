# Controller analytics pipeline POC

Metrics Service runs the Controller collectors through its read-only `awx` connection. A successful run publishes one **generation** (one source and requested window). HCC, Segment and BI can each consume that generation independently:

| Path | What is produced |
| --- | --- |
| Collection | One Parquet file per enabled Controller analytics dataset, plus the HCC-specific jobs, host metrics and workflow-node projections. At this revision: 33 registry datasets + 3 export projections. SQL results are streamed; dynamic dictionary snapshots are stored as JSON documents in Parquet. |
| HCC | A versioned JSON member bundle and split CSV tarballs with `config.json` and `manifest.json`. Includes the raw modified-time `events_table`, not the filtered event-module rollup. Each tarball is uploaded as multipart `file`. |
| Segment | Existing Utility rollup processors transform nine Controller datasets read **from Parquet**; `anonymize_rollups` produces the payload and `StorageSegment` sends track events through `/v1/batch`. Raw archives and Controller identity are not Segment inputs. |
| BI | Admins/auditors can discover generations and page a registry dataset from an immutable generation. Internal `hcc.*` projections are not exposed. The existing JSON endpoints retain their existing contract. |
| Automation Dashboard | DuckDB joins the generation's `controller.unified_jobs_dashboard` and `controller.job_host_summary_service` files. Terminal jobs, labels, template metadata and per-job host summaries populate the existing dashboard tables. Reports continue using their normal permissions, cost settings and filters. |

## Run one collection

Install the two [paired worktrees and `parquet-poc` extra](poc-controller-parquet.md#install-the-paired-branches). Set up the service's normal Controller `awx` DB alias. It needs SELECT on the collector tables and Controller’s existing `metrics_utility_parse_yaml_field` and `metrics_utility_is_valid_json` helpers. The collection transaction is read-only and repeatable-read.

```sh
export METRICS_SERVICE_POC_ANALYTICS_STORE=/absolute/path/to/analytics
.venv/bin/python manage.py poc_analytics_pipeline collect \
  --expected-source "$CONTROLLER_INSTALL_UUID" \
  --since 2026-11-28T00:00:00Z --until 2026-11-29T00:00:00Z
```

Use a completed window. Save the returned UUID as `GEN`. Files are at `$METRICS_SERVICE_POC_ANALYTICS_STORE/$GEN/`. The manifest records checksums, row counts, source, window and observation time. Snapshots are observed now, not reconstructed as of the historical window. All collectors must succeed before the generation becomes visible. Repeating the same source/window reuses the generation. Use a store accessible to the worker and web processes.

### Reproduce and inspect a complete export

Use paired `poc/controller-db-parquet` checkouts with the dependencies installed as above.
From Metrics Service, with `initdb`, `pg_ctl`, and `psql` on `PATH`:

```sh
bash tools/poc_controller_generation_smoke.sh "$PWD/demo-export"
```

Supply a **new** absolute directory. The script starts a temporary Unix-socket-only PostgreSQL
instance, loads the paired Utility's Controller schema and fixture data, and runs the service
collector twice with a SELECT-only role for the same four completed hours. It checks that the
generation and manifest are unchanged, stops PostgreSQL, verifies every file against the
manifest, and uses DuckDB to compare all 216 exported event IDs with the source query.
The synthetic export remains in the supplied directory for inspection.

To check an export later, including one copied to another store, set
`METRICS_SERVICE_POC_ANALYTICS_STORE` to the parent of the generation directory and run:

```sh
.venv/bin/python manage.py poc_analytics_pipeline verify "$GEN"
```

This checks inventory, SHA-256 and Parquet footer row counts offline. The manifest is
trusted; verification detects file loss or corruption, not deliberate manifest replacement.

For large event tables see [uncapped event collection and Controller index plans](poc-controller-event-scans.md), including the read-only plan inspector and fetch-size tuning.

**To schedule collection:** configure `METRICS_SERVICE_FEATURE__PARQUET_COLLECTOR_POC=true`, `METRICS_SERVICE_POC_ANALYTICS_SOURCE_UUID` and the store on the scheduler/worker. Run `manage.py metrics_service init-system-tasks` through the normal deployment procedure. `hourly_parquet_generation` starts at minute 0 with the previous hour pinned in the dispatch record, ahead of the first hourly rollup consumer at minute 5. Scheduling collection does not send data.

**Missed hours:** recover the input files for a known gap with `collect-hours`. It writes the
same one-hour generations as the scheduler. After an interruption, rerun the same command:
committed hours are verified and reused, and only missing hours query Controller. Corruption
stops recovery. Use `collect` instead when you explicitly want one file set for a wider window.

```sh
.venv/bin/python manage.py poc_analytics_pipeline collect-hours \
    --expected-source "$CONTROLLER_INSTALL_UUID" \
    --since 2026-11-28T00:00:00Z --until 2026-11-29T00:00:00Z
```

Recovery can only collect what Controller still retains. Windowed rows and observed-at
snapshots have different semantics; a late backfill does not reconstruct historical snapshots.
Recovering input files does not automatically requeue rollup tasks that exhausted their retries.

## Export or send

### Feed the Automation Dashboard

Set `METRICS_SERVICE_POC_ANALYTICS_SOURCE_UUID` to the single Controller whose job IDs belong in this dashboard. The service database must be migrated and `DASHBOARD_COLLECTION` enabled. To project an existing window (Controller need not be reachable):

```sh
.venv/bin/python manage.py poc_analytics_pipeline project-dashboard "$GEN"
```

To project after every successful manual or scheduled collection, also set `METRICS_SERVICE_POC_PARQUET_DASHBOARD=true`. When the hourly Parquet collector is enabled, this setting replaces the legacy hourly dashboard hooks with the Parquet feed. Existing one-time backfills, explicitly requested direct Controller syncs and retention jobs retain their own behavior.

The projection checks the source and file checksums and writes one generation transactionally. Replaying the same generation updates rows by job ID; it does not add duplicate runs or hosts. Check `GET /api/v1/dashboard_reports/report/` using a period covering the generation and the normal dashboard credentials. Unlike BI reads, dashboard requests need no generation parameter.

Launcher usernames are intentionally absent from public Parquet. The projector preserves a known username on the same job if the launcher ID still matches; a newly projected job has its Controller launcher ID but no username. Personal leaderboard views that match by username cannot attribute those new jobs from these files alone.

### HCC and Segment

```sh
.venv/bin/python manage.py poc_analytics_pipeline prepare "$GEN"       # offline preview of both
.venv/bin/python manage.py poc_analytics_pipeline send-hcc "$GEN"      # HCC only
.venv/bin/python manage.py poc_analytics_pipeline send-segment "$GEN"  # Segment only
```

`prepare` writes archives and `segment.json` into separate destination directories under `.outbox/$GEN/`. Each send command can prepare its own destination on demand. It checks the source binding and current participation setting before transmission.

- **HCC:** defaults to `https://console.redhat.com/api/ingress/v1/upload`. Set `POC_HCC_BEARER_TOKEN`, or `POC_HCC_CERT` + `POC_HCC_KEY` and the certificate ingress URL in `POC_HCC_URL`. `POC_HCC_CA` can name a custom CA bundle. The POC requires explicit true `INSIGHTS_TRACKING_STATE` and license `valid_key` in Controller settings. Missing/inaccessible entitlement or `SYSTEM_UUID` must be resolved with the Controller owner. Do not run alongside another sender for the same production window.
- **Segment:** uses `METRICS_SERVICE_SEGMENT_WRITE_KEY`, the existing `ANONYMIZED_DATA_COLLECTION` feature flag, and optionally `METRICS_SERVICE_SEGMENT_URL` (base URL, without `/v1/batch`). The POC event is `Controller Metrics Window Rollup POC`; it is not the existing daily production event. No service-only telemetry is fabricated.
- **Receipts:** accepted parts are not resent. An outstanding `.attempt` without a `.receipt` means the outcome is unknown; reconcile it with the receiver before explicitly enabling a replay. HTTP acceptance does not prove downstream processing.

## Read from BI

```text
GET /api/v1/analytics/parquet/generations/
GET /api/v1/analytics/controller.events_table/parquet/<generation>/?limit=100&offset=0
```

Use the same authentication and system-admin/auditor permissions as the analytics rows endpoint. The index returns up to 100 recent generations. The response includes source, observation time, requested bounds for windowed data, count, results and `next_offset`. Use the same generation throughout pagination. Raw JSON fields in tabular datasets are represented as text in this prototype.

## Remaining production work

Validate field and archive parity on supported live Controller versions and prove receiver processing (including config/license metadata from Controller rather than local runtime defaults). Production still needs automated entitlement integration, host full-sync/checkpoints, recovery of missed schedule windows, bounded Segment rollup memory, and retention/compaction and PVC/S3 lifecycle. This branch uses local POSIX atomic rename and local receipt files; it does not switch off Controller's sender.
