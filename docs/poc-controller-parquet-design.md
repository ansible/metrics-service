# Controller Parquet: storage and collection decisions

The [working POC](poc-analytics-pipeline.md) **pulls** data through the service's
read-only PostgreSQL `awx` alias. Controller does not produce or push Parquet.
Today the producer publishes one directory per closed UTC hour on a shared
filesystem. The dashboard reads it after publication; the daily anonymizer
reads the 24 committed hours and closing snapshots without reconnecting to Controller.

## Target storage: S3 with customer-managed retention

The Metrics operator would claim the bucket and configure access for Metrics
Service. The customer would set the retention period using bucket lifecycle
rules. Removing the service or releasing its claim should retain the data.
Lifecycle rules for Parquet would not change retention in service PostgreSQL.
The POC image and deployment overlay do not implement this backend yet.

Use the Controller install UUID as the source identity. For example, the
following proposed key contains jobs collected for the hour **08:00–09:00 UTC**,
independent of when the file was uploaded:

```text
controller/<install-uuid>/hourly/2026/12/16/08/<generation-id>/controller.unified_jobs_dashboard.parquet
```

S3 has no directory rename. Upload immutable data objects first, then
conditionally publish a manifest for the source and window. Consumers should
only read files referenced by the committed manifest. A retry must not count
the hour twice; a missing or expired input must be reported before a partial
daily summary is published.

## Candidate cadence change

Keep the finished-job and host-summary queries hourly for dashboard freshness.
Keep event and credential deltas bounded to hourly reads to avoid one large
daily query against Controller. The daily reader already takes `config`,
`execution_environments`, `controller_version_service`, `table_metadata` and
`feature_flags_service` from the closing generation; those are candidates for
one daily snapshot. Review full-inventory and count snapshots similarly.
Before omitting a file from an hourly generation, check the BI and HCC consumers
that may request it. A snapshot is observed at collection time; it cannot be
reconstructed for a past day simply by giving today's snapshot an older key.

To inspect the actual SQL in paired checkouts, start in Metrics Service at
`apps/analytics/parquet_generation.py` (`inventory`, `_gather`, `collect`).
The SQL is in Metrics Utility under `metrics_utility/library/collectors/controller/`;
for example `unified_jobs_dashboard.py`, `job_host_summary_service.py`,
`main_jobevent_service.py`, `events_table.py`, `counts.py` and `main_host.py`.
`metrics_utility/library/collectors/row_batches.py` executes tabular queries
with a server-side cursor. Dictionary collectors such as `counts` execute their
own queries.

## Future scope, not POC acceptance criteria

- **Historical import owned by Metrics.** On operator-managed AAP, platform
  backup orchestration delegates the Controller database dump to the Controller
  operator. A future Metrics operator job could mount a completed backup
  read-only, restore it to temporary PostgreSQL, then run a one-shot Metrics
  Service collector against that database. Publish under the original Controller
  UUID and record the import window so it does not overlap live collection.
  A backup may omit jobs or events: distinguish unavailable history from zero
  activity. Only the history actually present in the backup is importable.
- **Shared bucket and CLI writers.** Source identity leaves room for more than
  one Controller and for Metrics Utility CLI exports in the same bucket. Writer
  coordination, cross-version compatibility and combined reporting remain
  future work; they are not required to deliver single-Controller collection.
