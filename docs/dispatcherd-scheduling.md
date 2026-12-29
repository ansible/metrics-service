# Dispatcherd scheduling proof of concept

Every `run_dispatcherd` instance runs a local `ScheduledProducer`. Every 15 seconds
it enqueues `apps.tasks.tasks_system.process_due_tasks` in its own worker pool.
`on_duplicate: discard` limits overlap locally. Database updates coordinate nodes;
there is no leader, persistent lock connection or separate scheduler deployment.

## Rollout

1. Stop older schedulers and workers. Older schedulers ignore the database cursor.
2. Run `python manage.py migrate` and the normal initialization commands once,
   before starting workers. `init-system-tasks` replaces system templates; do not
   run it on individual replica restarts.
3. Start `metrics_service run` or run the API and `run_dispatcherd` separately.
   Remove old scheduler containers. `run_task_scheduler` is a manual single scan
   and exits. The old scheduler check interval no longer controls scheduling.

## What a tick does

1. Recover stuck and retryable tasks using existing conditional status updates.
   The Controller database readiness check gates new scheduling, not recovery.
2. For each due cron template, compare its saved `next_run_at` with the database
   value and advance it to the first future occurrence. Only the winning update
   creates a pending child in the same transaction. A failed insert rolls back
   the advance. Disabled occurrences advance without creating work.
3. Scan due non-recurring tasks, including the new children. An atomic update
   reserves publication for 30 seconds using `next_run_at`. A missing notification
   is retried after expiry. `scheduled_time` still controls worker eligibility.
   `_claim_task` transitions pending work to running and clears the reservation.
   Duplicate notifications are possible; external effects are not exactly-once.
4. Update the shared heartbeat after a ready scan. The scheduler status endpoint
   reports running if a worker completed a scan within 45 seconds. This is
   cluster-wide progress, not a guarantee that every publication succeeded.

## Timing and compatibility

The first scan initializes null cursors lazily and includes the current minute
if the template already existed at its boundary. Later scans coalesce missed
occurrences into one execution using the current dispatch window. Collection
timestamps are copied onto the child so retries retain their original window.

Scheduling latency includes the tick interval and worker queue delay. Saturating
all worker slots can delay recovery as well as new work. Monitor heartbeat age.
Cron expressions use `croniter` in UTC with both day fields required to match.
Review user-defined numeric weekdays before rollout: `croniter` starts at Sunday
where APScheduler started at Monday. Prefer named weekdays. Built-in schedules
use wildcards for this field.

## Reproducing failover

On an isolated initialized database with Controller readiness satisfied, start
two `run_dispatcherd` processes. Create a `hello_world` template with cron
`* * * * *`. Check for one child per minute and a single successful execution
per child. Stop either process and check the following minute. To exercise the
race deterministically, run `pytest tests/unit/tasks/test_dispatcherd_scheduling.py`.
