# Dashboard Reports API

The `apps/dashboard_reports` app exposes REST APIs for the **automation-reports**
dashboard UI. Data is populated by the sync pipeline described in
[dashboard-sync.md](dashboard-sync.md); this document covers the **consumer API**.

Base path: `/api/v1/dashboard_reports/`

Interactive schema: `/api/docs/` when the service is running.

## Architecture

```mermaid
flowchart LR
    subgraph sync [Data collection]
        Backfill["initial backfill"]
        Hooks["hourly sync hooks"]
    end

    subgraph store [metrics-service DB]
        JobData["JobData"]
        JHS["JobHostSummary"]
        JobLabel["JobLabel"]
        Meta["FilterSet, TemplateMetadata,\nSubscriptionCost"]
        Telemetry["DashboardTelemetry"]
    end

    subgraph api [REST API]
        Report["/report/"]
        Filters["filter endpoints"]
        Admin["collection_status,\ntelemetry, costs"]
    end

    Backfill --> JobData
    Hooks --> JobData
    Hooks --> JHS
    JobData --> Report
    JHS --> Report
    Meta --> Report
    Telemetry --> Admin
```

## Authentication and Permissions

Most dashboard endpoints require **Platform Auditor** or system admin
(`IsSystemAdminOrAuditor` via `BaseAdminViewSet`).
The `/report/` endpoints — the dashboard report table and KPIs, not the whole
Dashboard UI — are gated by **`CanReadDashboardReport`**: any caller whose RBAC
read scope is not default-deny may use the six read actions (`list`, `query`,
`details`, `details_query`, `export`, `export_query`). Read scope derives from a
**view or change** permission: a global `view` or `change` permission grants a
global scope (platform admin/auditor), while an org-level `view_automation_dashboard`
or `change_automation_dashboard` permission (including custom org editors) grants
an organization-scoped read scope over the caller's allowed orgs. Callers with no
read scope are denied. All other actions/methods keep the usual admin-or-auditor
behaviour.

| Audience | Typical role |
|----------|----------------|
| Report table and KPIs (`/report/` endpoints) | Non-NONE read scope: global `view`/`change` (platform admin/auditor), or org-level `view_automation_dashboard`/`change_automation_dashboard` (incl. custom org editors), restricted to allowed orgs |
| CSV export | Same read scope as the other report actions |
| Other dashboard endpoints (filter options, admin views) | Their existing permissions, unchanged (typically Platform Auditor+) |
| Saved filter sets | Authenticated users (see `FilterSetsViewSet`) |

See [core-rbac.md](core-rbac.md) for JWT auth and role details.

## Endpoint Map

Registered in `apps/dashboard_reports/urls.py`:

| Path | ViewSet | Purpose |
|------|---------|---------|
| `/report/` | `DashboardReportViewSet` | Main job run metrics, charts, cost analytics |
| `/organizations/` | `OrganizationsViewSet` | AWX organizations for filter dropdowns |
| `/templates/` | `JobTemplatesViewSet` | AWX job templates for filters |
| `/projects/` | `ProjectsViewSet` | AWX projects for filters |
| `/labels/` | `LabelsViewSet` | AWX labels for filters |
| `/filter_sets/` | `FilterSetsViewSet` | Saved user filter configurations (CRUD) |
| `/subscription_costs/` | `SubscriptionCostViewSet` | Subscription cost settings for ROI calculations |
| `/template_metadata/` | `TemplateMetadataViewSet` | Per-template time estimates for cost math |
| `/collection_status/` | `DashboardCollectionStatusViewSet` | Enablement state and backfill status |
| `/collection_telemetry/` | `DashboardTelemetryViewSet` | Last 30 days of collection performance stats |

### Main report (`/report/`)

`DashboardReportViewSet` — read-only aggregated analytics over `JobData`, gated by
`CanReadDashboardReport` (non-NONE read scope on the six read actions below):

- **`list`** — paginated report rows with filtering (`DateFilter`, `CustomReportFilter`)
- **`query`** — `POST /report/query/`, read-only body counterpart of `list` for large filter selections
- **`details`** — summary stats, chart data, top users/projects
- **`details_query`** — `POST /report/details/query/`, read-only body counterpart of `details`
- **`export`** — CSV export via `GET /report/export/`
- **`export_query`** — CSV export via `POST /report/export/query/` (read-only POST counterpart for large filter selections)

Query parameters include date ranges, organization/project/template filters,
and custom period validation via `validate_custom_period_dates`.

Data sources: `JobData`, `JobHostSummary`, `JobLabel`, `SubscriptionCost`,
`TemplateMetadata` (+ the caller's `TemplateMetadataOverride`).

Personal template time-estimate overrides are honored by the report cost/time
math for the caller only. The aggregation is built with a single bounded SQL
`LEFT OUTER JOIN` (`FilteredRelation`, no N+1) from each job's
`template_metadata` to the caller's override keyed on the job's
`organization_ansible_id`. Overrides fall back to the shared `TemplateMetadata`
**field by field** (a null override estimate uses the shared value). Jobs with
a NULL `organization_ansible_id` match no override (fail closed: shared
estimates are reported), and an override never applies across users,
organizations, or templates. Grouping stays **by template only**: manual time
and manual costs sum the per-job effective manual estimates across all included
jobs; the reported per-run manual estimate is the uniform effective value, or
`null` when the included jobs disagree (no single estimate); the reported
per-run creation estimate is the **MAX** effective creation estimate across the
included jobs, charged once per template row (ignored when
`include_template_creation_time_in_costs` is off). Callers without overrides
(including global admins) see identical rows and totals as before.

### Filter option endpoints

`OrganizationsViewSet`, `JobTemplatesViewSet`, `ProjectsViewSet`, `LabelsViewSet`
extend `FilterOptionsViewSet` — paginated AWX-backed lists with `search` support
for UI dropdowns. Some queries use live AWX DB reads via `awx_queries.py`.

### Filter sets (`/filter_sets/`)

User-saved filter configurations stored in metrics-service DB (`FilterSet` model).
Full CRUD for authenticated users (not limited to auditor-only admin base).

### Subscription costs (`/subscription_costs/`)

Singleton-style `SubscriptionCost` record (monthly cost, engineer hourly rate,
template creation time toggle). List + update for admin/auditor.

### Scoped ROI

ROI and cost-per-elapsed-second figures treat the subscription as a fixed period cost,
divided by the elapsed seconds of the caller's readable, eligible jobs. Report filters
only narrow which rows are shown and do not change the rate; unreadable elapsed time
does not affect the figures.

### Template metadata (`/template_metadata/`)

Per job-template estimated run time used in cost calculations. Retrieve + update.
With `?organization=<Controller org id>` the detail endpoints instead read/write
a **per-user, per-organization override** (`TemplateMetadataOverride`); the
shared row is never modified by scoped requests. Reports honor those overrides
(see below).

## Operator Endpoints

### Collection status (`/collection_status/`)

Returns feature enablement and pipeline state for operators:

| Field | Description |
|-------|-------------|
| `enabled` | `DASHBOARD_COLLECTION` enablement setting |
| `next_run` | Next `hourly_unified_jobs` cron fire (ongoing sync driver) |
| `initial_collection_status` | Status of one-shot `initial_dashboard_collection` task |
| `min_collection_timestamp` | Earliest `JobData` timestamp when data exists |

When `enabled` is `false`, timing fields are `null`.

### Collection telemetry (`/collection_telemetry/`)

Daily performance stats from `DashboardTelemetry` for the last 30 days (batch
counts, durations). No sensitive job payload data.

## Data Models (API layer)

| Model | Role in API |
|-------|-------------|
| `JobData` | Primary job execution records for reports |
| `JobHostSummary` | Per-host outcomes linked to jobs |
| `JobLabel` | Label associations on jobs |
| `FilterSet` | Saved filter UI state |
| `SubscriptionCost` | ROI / cost configuration |
| `TemplateMetadata` | Template duration estimates |
| `TemplateMetadataOverride` | Per-user, per-org private duration estimates (scoped `?organization=` overrides) |
| `DashboardTelemetry` | Collection run metrics |

Full ER relationships: [data-models.md](data-models.md).

## Relationship to Metrics Pipeline

| Data | Dashboard API | Anonymization / Segment |
|------|---------------|-------------------------|
| `JobData` / host summaries | Full detail for local UI | Not transmitted |
| Hourly rollups | Not used directly | Anonymized aggregates only |
| `DashboardTelemetry` | Operator telemetry endpoint | Included in anonymized payload metadata |

Hourly collectors write rollup JSON (metrics DB) and may dispatch dashboard sync
tasks when the respective enablement settings are on. **Ongoing** dashboard sync
requires `METRICS_COLLECTION` (hooks live in hourly collectors). See
[collectors.md](collectors.md) and [anonymization-and-transmission.md](anonymization-and-transmission.md).

## Related Documentation

- [dashboard-sync.md](dashboard-sync.md) — how `JobData` is populated
- [data-models.md](data-models.md) — model relationships
- [dynamic-settings.md](dynamic-settings.md) — `DASHBOARD_COLLECTION` enablement
- [core-rbac.md](core-rbac.md) — API authentication
