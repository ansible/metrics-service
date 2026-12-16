# Dynamic Settings and Feature Enablement

The `apps/dynamic_settings` app stores runtime configuration in PostgreSQL and
powers **feature enablement settings** — the toggles that gate scheduled task
groups (`METRICS_COLLECTION`, `DASHBOARD_COLLECTION`, etc.).

This is **not** the same as **platform feature flags** (DAB `AAPFlag` rows,
`/api/v1/feature_flags_state/`, or Controller `feature_flags_service` collector
data). See [collectors.md](collectors.md) for platform flag snapshots in the
metrics rollup pipeline.

## Overview

```mermaid
flowchart TB
    subgraph sources [Resolution order for enablement settings]
        DB["Setting row\n(dynamic_settings_setting)"]
        Env["METRICS_SERVICE_FEATURE__*"]
        Installer["FEATURE_*_ENABLED\nin settings.yaml"]
        AAPFlag["DAB AAPFlag\nFEATURE_*_ENABLED"]
        Default["Static default\nsettings.FEATURE"]
    end

    DB -->|"wins if present"| Resolved["get_feature_enabled_from_db()"]
    Env --> Resolved
    Installer --> Resolved
    AAPFlag --> Resolved
    Default --> Resolved

    Resolved --> Scheduler["Scheduler / workers\n_task_feature_flag_enabled()"]
    Resolved --> Hooks["Collector post_collect hooks"]
```

| Concept | What it controls | Where stored |
|---------|------------------|--------------|
| Feature enablement setting | Whether a **task group** runs | `Setting.setting_key` = `METRICS_COLLECTION`, etc. |
| Platform feature flag | Controller/AAP platform flag **state** (metrics data) | AWX DB → `feature_flags_service` collector |
| DAB `AAPFlag` | Platform installer defaults for AAP features | `ansible_base_feature_flags` tables |

## Setting Model

`apps/dynamic_settings/models.py` — `Setting`:

| Field | Purpose |
|-------|---------|
| `setting_key` | Unique key (e.g. `METRICS_COLLECTION`) |
| `current_value` | JSON-serialized value |
| `previous_value` | Legacy/unpopulated field; not written automatically |
| `last_modified_by` | User who made the change (nullable for system) |

The application does not populate `previous_value` automatically or use it for
rollback. Values explicitly written to that legacy column may still be present.

`Setting` does not redact values based on the setting key. ORM saves can also
record field values in the Django Ansible Base activity stream. Do not store
secrets in `Setting`.

There is no generic settings REST API. Authorized system administrators and
auditors can set the boolean `SHOW_LEADERBOARD` value by sending
`{"show_leaderboard": true}` or `{"show_leaderboard": false}` to
`POST /api/v1/dashboard_reports/collection_status/`.

For feature enablement, use environment variables (`METRICS_SERVICE_FEATURE__*`)
or update the corresponding `Setting` rows directly.

## Feature Enablement Settings

Defined in `apps/settings/defaults.py` under `FEATURE` and referenced in
`apps/tasks/task_groups.py`:

| Setting key | Default | Task group |
|-------------|---------|------------|
| `METRICS_COLLECTION` | `true` | Hourly/daily collectors, rollup, metrics cleanup |
| `ANONYMIZED_DATA_COLLECTION` | `true` | `daily_anonymize_and_prepare` |
| `DASHBOARD_COLLECTION` | `true` | Dashboard backfill and cleanup |
| `INDIRECT_NODE_COLLECTION` | `true` | Indirect managed node collector |

### Resolution order

`get_feature_enabled_from_db()` in `task_groups.py`:

1. **`Setting` DB row** — if `setting_key` exists and `current_value` parses as boolean
2. **`settings.FEATURE[key]`** — includes `METRICS_SERVICE_FEATURE__*` env merges via Dynaconf
3. **Top-level `FEATURE_<name>_ENABLED`** — installer `settings.yaml` attribute
4. **DAB `AAPFlag`** — `FEATURE_<name>_ENABLED` boolean flag
5. **Function `default` argument**

A `false` DB row is an **explicit opt-out** that survives upgrades. A `true` DB
row is **not** always redundant: when env or installer settings resolve to
`false`, a `true` DB row is an intentional override. `init-default-settings`
only removes `true` rows that are redundant with defaults (no conflicting
`false` from env/installer).

### Runtime gating

System tasks store the enablement key in `task_data["_feature_flag"]` (legacy
field name). The scheduler and workers call `get_feature_enabled_from_db()` at
execution time — toggling a `Setting` row or using the dynamic settings path
takes effect **without redeploying** task definitions.

Env var changes require a **pod restart** to reload Dynaconf.

```bash
# Pause metrics collection (requires restart)
METRICS_SERVICE_FEATURE__METRICS_COLLECTION=false

# Opt out of upstream transmission (requires restart)
METRICS_SERVICE_FEATURE__ANONYMIZED_DATA_COLLECTION=false
```

## Management Commands

Via `python manage.py metrics_service`:

| Command | Behavior |
|---------|----------|
| `init-default-settings` | Removes redundant `true` rows for `FEATURE` keys so env vars apply |
| `remove-default-settings --all-settings` | Deletes all `Setting` rows |

Standalone:

```bash
python manage.py dynamic_settings reload_config
```

## init-default-settings behavior

`initialize_default_settings()` does **not** seed feature enablement values into
the database on fresh install. On upgrade it removes only redundant `true` rows
(where env/installer also resolve to `true`). Explicit `false` opt-outs and
intentional `true` overrides of `false` env values are preserved.

## Related Documentation

- [README.md](README.md) — settings layering and enablement table
- [task-system.md](task-system.md) — how `_feature_flag` gates task groups
- [collectors.md](collectors.md) — per-collector enablement effects
- [dashboard-sync.md](dashboard-sync.md) — `DASHBOARD_COLLECTION` enablement
