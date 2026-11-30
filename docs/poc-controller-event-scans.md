# Collecting Controller events without sampling

**Recommendation:** use a server-side cursor for a closed reporting window. Let the *meaning of the dataset* determine the index. The raw feed and the job-finish rollup cannot share a time predicate without changing what gets reported.

| Dataset | Driving predicate | Access path |
| --- | --- | --- |
| `controller.events_table` (raw HCC/BI) | `modified > since AND modified <= until`, every event type | Use each leaf's `modified` B-tree for selective windows. For bulk Parquet writes, omit `ORDER BY id`: no consumer needs a global ID order before publication. The direct Utility collector still defaults to its previous ordered output. |
| `controller.main_jobevent_service` (Segment rollup inputs) | Jobs `finished >= since AND finished < until`, runner/annotation events only | Filter `main_unifiedjob` by `finished`; join on **both** `e.job_id = uj.id` and `e.job_created = uj.created`. Controller writes the job creation timestamp into each event. PostgreSQL can prune partitions at execution and use the existing `(job_id, job_created, event)` B-tree. The normal path no longer fetches a list of jobs into Python or interpolates an `IN (...)` list. |

**Why not prune raw data by job creation time?** Controller partitions `main_jobevent` by `job_created`, not by event `modified`. An old job can emit or update events in the requested window. An additional `job_created >= since` predicate makes a scan cheaper by omitting real records. A raw scan can legitimately probe every attached partition. Equally, do not add the event-modified filter to the job-finish rollup.

## Inspect an installation before changing indexes

The reviewed Utility Controller schema (`tools/docker/latest.sql`) declares a `modified` index and several `job_id, job_created, …` indexes on the partitioned parent, and a `finished` index on the job table. A parent definition in a dump does **not** prove that a particular installation has valid indexes on every attached leaf.

From the paired Metrics Service/Utility worktrees with the service's normal read-only `awx` connection:

```sh
.venv/bin/python manage.py poc_event_query_plan raw \
    --since 2026-11-02T12:00:00Z --until 2026-11-02T13:00:00Z
.venv/bin/python manage.py poc_event_query_plan rollup \
    --since 2026-11-02T12:00:00Z --until 2026-11-02T12:01:00Z --analyze
```

The command reports the partition key, leaf count, leaves missing each expected usable B-tree prefix, job `finished` indexes, and the actual collector SQL's cursor plan. Default `EXPLAIN` does not fetch events. `--analyze` executes the read and reports actual loops, rows, buffers and spills; start with a short representative window on a reporting replica. The default per-statement timeout is 30 seconds (`--timeout-ms`).

- For sparse rollups, look for the `finished` index, a nested loop and event leaves marked `never executed`. For dense windows a hash join/sequence scan can be cheaper. Do not force nested loops globally.
- For raw export, look for `Index Cond` on `modified` in cold leaves. A sequential scan of a hot leaf where nearly every row qualifies can be the right choice. Compare planning time as well as actual buffers and temp writes.
- If coverage is missing, investigate the Controller migration/partition creation job with the Controller owner. Do not create indexes from Metrics Service. There is no benchmark evidence here for adding another index to every partition. A `(modified, id)` index would make more sense for a future ordered seek/checkpoint reader, not the current unordered full-window stream.

## What the local benchmark showed

PostgreSQL 14.25, 36 hourly partitions, 60,000 jobs and 338,400 events. The selected hour contained 1,200 finished jobs; their event partitions **all predated** the requested hour. The baseline was the previous POC with sampling deliberately disabled, so both sides did the same work. The resulting Parquet IDs were sorted and compared **including multiplicity** against independent SQL.

| Collector | Correct rows in Parquet | Before: cursor → Parquet | After: cursor → Parquet |
| --- | ---: | --- | --- |
| Raw | 220,800 | 3.07 / 2.97 s | 2.93 / 2.97 s |
| Rollup input | 216,000 | 5.00 / 5.01 s | 3.64 / 3.64 s |

Two warm local runs, reversed order on the second pass. The raw change was primarily about eliminating a sort: the baseline standalone `EXPLAIN ANALYZE` wrote 3,224 temp blocks versus zero without the sort; its parallel sorted plan actually had a **lower** standalone execution time. Do not interpret that measurement as a universal latency win. The rollup write was about 27% faster on this fixture. On a one-minute cursor probe the rollup read **one of 36** event leaves; raw checked all 36 and correctly returned late events. Real payload widths, JSON diversity, partition counts and cache warmth can change both plans.

## Limits that still matter

Metrics Service no longer applies `JOBEVENT_ROW_LIMIT` or `JOBEVENT_JOB_LIMIT` on its hourly, on-demand or Parquet paths. Positive sample sizes remain available to explicitly invoked standalone Utility diagnostic tools. `METRICS_SERVICE_POC_ANALYTICS_FETCH_ROWS` (default `2048`) controls rows **per fetch/write batch**, never the total; lower it for unusually wide event records. Use consecutive, non-overlapping windows for backfills.

Only the Parquet path streams through to disk. The older JSON persistence paths still build full pandas frames, and Segment preparation still materializes its event frame. For large backfills run the Parquet collector with short windows rather than treating unlimited legacy collection as memory-bounded. A follow-up Segment implementation needs job-aligned aggregation or a disk-backed distinct-key reduction: simply summing per-batch rollups can double-count jobs and tasks crossing batch boundaries.
