# Task State Machine

The task system uses five states. Every non-terminal state is self-recovering
via the 30-second periodic sync — if the process crashes at any point, the
database state alone is enough to resume.

## 1. Core State Machine

```mermaid
stateDiagram-v2
    [*] --> pending: Task created

    pending --> running: _claim_task()<br/>attempts++ (atomic)
    running --> completed: Worker success
    running --> failed: Worker error / exception
    running --> failed: _fail_stuck_tasks()<br/>timeout > TASK_TIMEOUT

    failed --> pending: _retry_failed_tasks()<br/>if attempts < max_attempts<br/>with exponential backoff
    failed --> pending: API/CLI retry<br/>via task.retry() (immediate)
    failed --> pending: API/CLI retry(force=True)<br/>bypasses max_attempts

    pending --> cancelled: API POST /cancel<br/>or CLI cancel
    running --> cancelled: API POST /cancel<br/>or CLI cancel

    completed --> [*]
    cancelled --> [*]

    note right of failed
        Terminal when attempts ≥ max_attempts
        (unless force=True overrides).
        Periodic sync skips these.
    end note
```

## 2. Task Types and Entry Paths

Every task is a `Task` row. Three shapes exist, distinguished by `scheduled_time`
and `cron_expression`. They differ only in *how they enter* the state machine —
once a task is `pending` and due, all three flow through the same
`pending → running → completed/failed` cycle from §1.

| Type | `scheduled_time` | `cron_expression` | Query | How it enters |
|------|------------------|-------------------|-------|---------------|
| Immediate | `NULL` | `NULL` | `Task.immediate_tasks()` | Periodic sync submits it to the dispatcher right away |
| Scheduled | set | `NULL` | `Task.scheduled_tasks()` | APScheduler `DateTrigger` at `scheduled_time` (submitted immediately if past due; may re-submit each sync until claimed) |
| Recurring | `NULL` | set | `Task.recurring_tasks()` | APScheduler `CronTrigger` — the row is a template, see below |

### Recurring tasks are templates

A recurring task (`cron_expression` set) **never runs itself**. On each cron fire,
`_execute_database_task()` creates a fresh one-shot child `Task`
(`cron_expression=None`, `scheduled_time=None`) and submits *that*; the recurring
row stays `pending` forever as a template.

The child is therefore an ordinary **immediate** task and runs through the full
state machine — claim, execute, fail, retry — exactly like any other. It is not a
special case; only the *template* is:

- `_fail_stuck_tasks()` only touches `status="running"`, and a template is never running
- `_retry_failed_tasks()` excludes `cron_expression IS NOT NULL` — a template never
  fails, so it never needs retrying; its children fail and retry normally

Wherever this doc says a transition is "non-recurring only," it means the special-cased
template is skipped — the recurring task's spawned children are still fully processed.

### Retried tasks become scheduled

`retry(delay_seconds=N)` sets `scheduled_time = now + N`, so a failed task waiting out
its backoff delay is effectively a **scheduled** task until the delay elapses
(`ready_to_run()` won't claim it before `scheduled_time`).

## 3. Transitions Reference

| # | From | To | Trigger | Code | attempts? |
|---|------|----|---------|------|-----------|
| 1 | `pending` | `running` | Dispatcher worker picks up task | `tasks_system.py:_claim_task()` | +1 (atomic F-expression) |
| 2 | `running` | `completed` | Task function returns success | `utils.py:update_task_status()` | no |
| 3 | `running` | `failed` | Task function returns error | `utils.py:update_task_status()` | no |
| 4 | `running` | `failed` | Unhandled exception in worker | `utils.py:handle_task_error()` | no |
| 5 | `running` | `failed` | Stuck beyond TASK_TIMEOUT (1h) | `cron_scheduler.py:_fail_stuck_tasks()` | no |
| 6 | `pending` | `failed` | Error before _claim_task runs | `utils.py:handle_task_error()` | +1 |
| 7 | `failed` | `pending` | Periodic retry (auto, non-recurring only) | `cron_scheduler.py:_retry_failed_tasks()` → `task.retry()` | no (already counted) |
| 8 | `failed` | `pending` | API `POST /retry` | `v1/views.py` → `task.retry()` | no |
| 9 | `failed` | `pending` | CLI `tasks retry <id>` | `metrics_service.py` → `task.retry()` | no |
| 10 | `failed` | `pending` | CLI `tasks retry <id> --force` | `metrics_service.py` → `task.retry(force=True)` | no |
| 11 | `pending` | `cancelled` | API `POST /cancel` or CLI | `v1/views.py` / `metrics_service.py` | no |
| 12 | `running` | `cancelled` | API `POST /cancel` or CLI | `v1/views.py` / `metrics_service.py` | no |

### Retry paths

All retry paths go through `task.retry()` (`models.py`), which is an atomic
conditional update — it issues `UPDATE ... WHERE status='failed'` (and
`attempts < max_attempts` unless `force=True`), preventing races with
concurrent `_claim_task` or other retry callers. It never submits to the
dispatcher.

| Caller | Guard | Delay | Notes |
|--------|-------|-------|-------|
| `_retry_failed_tasks` (periodic) | `can_retry()` | exponential backoff | sole automatic retry mechanism |
| API `POST /retry` | `can_retry()` | none (immediate) | user-initiated |
| CLI `tasks retry` | `can_retry()` | none (immediate) | user-initiated |
| CLI `tasks retry --force` | `status == "failed"` only | none (immediate) | `retry(force=True)`, bypasses max_attempts |

Key invariant: `attempts` is incremented exactly once per execution attempt,
in `_claim_task()`, via an atomic `UPDATE ... SET attempts = attempts + 1
WHERE status = 'pending'`. This guarantees convergence — every retry burns
one attempt, and `max_attempts` (default 3) caps the total.

Exception: `handle_task_error()` increments attempts when a task fails before
reaching `_claim_task` (previous_status == "pending"), since the atomic
increment never ran.

## 4. Crash Recovery

Every state is self-recovering. The periodic sync
(`_periodic_database_sync`) is the sole recovery mechanism.

```mermaid
flowchart TD
    subgraph "What if the system crashes while..."
        A["Submitting to dispatcher"]
        B["Worker executing task"]
        C["Worker saving result"]
        D["_retry_failed_tasks calling retry()"]
        E["retry() saving to DB"]
    end

    subgraph "DB state left behind"
        A1["pending<br/>(submit never reached broker)"]
        B1["running<br/>(worker died)"]
        C1["running<br/>(txn didn't commit)"]
        D1["failed<br/>(save didn't commit)"]
        E1["failed<br/>(save didn't commit)"]
    end

    subgraph "Recovery (next periodic sync)"
        R1["Re-submitted to dispatcher"]
        R2["_fail_stuck_tasks → failed<br/>then _retry_failed_tasks → pending"]
        R3["retry() called again"]
    end

    A --> A1 --> R1
    B --> B1 --> R2
    C --> C1 --> R2
    D --> D1 --> R3
    E --> E1 --> R3
```

The periodic sync has three distinct, non-overlapping recovery handlers:

- **Orphaned `pending`** (submit never reached the broker) → recovered by the
  `immediate_tasks()` re-submission scan, **not** the retry path. A `pending`
  task that isn't tracked in `_db_task_jobs` is simply re-submitted. The same
  applies to **past-due scheduled** tasks until a worker claims them (see
  [apscheduler.md](apscheduler.md)).
- **Stuck `running`** (worker died) → `_fail_stuck_tasks()` moves it to `failed`,
  then `_retry_failed_tasks()` retries it on the next pass.
- **`failed` with attempts remaining** → `_retry_failed_tasks()` → `retry()`.

Only the last two involve the retry path; `_retry_failed_tasks()` acts solely on
`status="failed"`.

## 5. Periodic Sync Flow

`_periodic_database_sync()` runs every 30–60 seconds (class default 30s,
management command default 60s) and handles all state recovery in a single pass.

```mermaid
flowchart TD
    Start["_periodic_database_sync()"] --> Stuck

    Stuck["_fail_stuck_tasks()<br/>running tasks past TASK_TIMEOUT → failed"]
    Stuck --> Retry

    Retry["_retry_failed_tasks()<br/>failed tasks with attempts < max_attempts → pending<br/>(excludes recurring templates)<br/>with exponential backoff delay"]
    Retry --> CheckDB{"awx_db_ready?"}

    CheckDB -- No --> End["return"]
    CheckDB -- Yes --> Immediate

    Immediate["Submit immediate pending tasks<br/>Task.immediate_tasks()"]
    Immediate --> Scheduled

    Scheduled["Register scheduled tasks<br/>Task.scheduled_tasks() → APScheduler DateTrigger<br/>(submit now if past due)"]
    Scheduled --> Recurring

    Recurring["Sync recurring task jobs<br/>add/remove APScheduler cron jobs"]
    Recurring --> End
```

## 6. Attempt Counting and Backoff

```
Attempt budget: max_attempts (default 3)

  pending ──[_claim_task: attempts++ ]──► running ──► failed
                                                        │
                                        attempts < max? │
                                              ┌─────────┘
                                              ▼
                                    _retry_failed_tasks
                                    compute backoff delay
                                              │
                                              ▼
                                  pending (with scheduled_time)
                                              │
                              (wait for backoff to elapse)
                                              │
                                              ▼
                                    ... next attempt ...
```

Backoff formula (`tasks_system.py:compute_retry_delay`):

```
delay = min(base_delay × 2^(attempts-1), max_delay)

base_delay = task_data["retry_delay_seconds"] or RETRY_BASE_DELAY_SECONDS (480s / 8min)
max_delay  = RETRY_MAX_DELAY_SECONDS (28800s / 8h)
```

| Failure # | attempts | Delay before next run |
|-----------|----------|-----------------------|
| 1st | 1 | 8 min |
| 2nd | 2 | 16 min |
| **3rd** | **3** | **32 min** ← default max_attempts (terminal after this) |
| 4th | 4 | 64 min |
| 5th | 5 | 128 min |
| 6th | 6 | 256 min |
| **7th+** | **7+** | **8h (capped)** ← `daily_anonymize_and_prepare` max_attempts |

Each individual delay is capped at `RETRY_MAX_DELAY_SECONDS` (8h).

After `max_attempts` failures, the task stays `failed` permanently
(until a manual retry via CLI `--force`, i.e. `task.retry(force=True)`).

## 7. Data Model: Task vs TaskExecution

```
Task (one per logical task)
├── status, attempts, max_attempts
├── started_at, completed_at          ← current/last run timestamps
├── error_message                     ← cleared on retry()
└── executions → [TaskExecution, ...] ← one row per attempt, never overwritten

TaskExecution (one per attempt)
├── status
├── started_at (auto_now_add)         ← immutable once created
├── completed_at
├── error_message
├── result_data
└── execution_time_seconds            ← auto-calculated on save
```

`_claim_task()` creates a new `TaskExecution` per attempt.
`retry()` only touches the `Task` — old `TaskExecution` records are preserved.
`_fail_stuck_tasks()` only updates executions with `status="running"`.

A recurring task adds a second layer: each cron fire creates a new child `Task`
(not just a `TaskExecution`), and that child owns its own `TaskExecution` rows.
The recurring template itself never gains executions — see §2.

## 8. Terminal vs Non-Terminal States

```mermaid
flowchart LR
    subgraph Non-Terminal
        pending
        running
        failed_retry["failed<br/>(attempts < max_attempts)"]
    end

    subgraph Terminal
        completed
        cancelled
        failed_exhausted["failed<br/>(attempts ≥ max_attempts)"]
    end

    pending -.->|"periodic sync<br/>submits"| pending
    running -.->|"stuck timeout<br/>detects"| running
    failed_retry -.->|"periodic sync<br/>retries"| failed_retry
```

Non-terminal states all have a periodic sync handler that drives them
toward resolution. Terminal states are ignored by the sync.

## 9. Design Invariants

These are the properties the state machine depends on for correctness. Check
changes against the properties, not against a list of functions: a new writer is
fine as long as it keeps them.

1. **Every status write is guarded by the row's own current state** — in the
   same statement (`UPDATE ... WHERE status = ...`) or on the row locked with
   `select_for_update()`, never read-then-save. The guard of each transition is
   in §3: the claim needs `pending`, a worker result its claim's `attempts` and
   `running` (or `cancelled`, for a success), timeout recovery `running` past
   `TASK_TIMEOUT`, `retry()` `failed`, cancelling `pending` or `running`.
2. **Only the claim starts an attempt** — `_claim_task` alone sets `running` and
   `started_at`, increments `attempts` and creates the `TaskExecution`. Since
   nothing else changes `attempts`, it identifies the claim.
3. **An execution is closed once** — by its worker or by timeout recovery,
   whichever comes first, and never reopened.
4. **The periodic sync recovers every non-terminal state, and is the only
   automatic retry** — a task that was not claimed stays `pending` and is
   submitted again; a stuck one times out to `failed`; a `failed` one with
   attempts left is retried.

Races whose worst outcome is repaired by (4) need no extra locking. A guard is
only needed where an outcome would otherwise stick, such as a terminal state
overwritten or a retry lost.

Submitting a task twice is harmless, as only one claim succeeds. With more than
one scheduler, a recurring task can still fire once per scheduler, so task
functions must tolerate running twice.
