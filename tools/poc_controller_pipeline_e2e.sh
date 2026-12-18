#!/usr/bin/env bash
# Reproducible end-to-end POC verification for one complete, deterministic UTC reporting day.
#
# Architecture exercised (matching the published Parquet pipeline):
#   Controller (seeded, temporary)                     Service (migrated, temporary)
#      1. hourly Parquet publishing (collect-hours)        after-publish dashboard hooks project
#      2. live-fixture parity oracle (read-only)          JobData/JobHostSummary from generations
#      3. Controller stopped                                real daily rollup + anonymize
#      4. partial-day negative test (scratch service DB)   no partial summary, no payload
#
# Legacy hourly Controller rollup collectors and snapshot intermediates are never invoked:
# POC_PARQUET_ROLLUPS=true suppresses them in the scheduler (replaced_by_daily_parquet) and
# this fixture does not call them either. The daily rollup consumes committed generations.
# The Controller instance is stopped before the daily path runs, so every downstream read
# is committed Parquet or the service database. The seeded demo fixture is anchored to a
# fixed, already-closed UTC day (POC_DEMO_DAY, default 2026-12-16). Synthetic data only;
# no Segment/HCC/network sends (the send task is created but never run).
#
# Shares tools/poc_controller_fixture.sh with tools/poc_controller_generation_smoke.sh.
# Run from the metrics-service checkout with the paired metrics-utility beside it:
#   bash tools/poc_controller_pipeline_e2e.sh /absolute/path/to/new-store
#
# POC_DEMO_DAY      reporting day, YYYY-MM-DD (must be fully closed: day+1 <= now UTC)
# POC_DEMO_ANCHOR   seed anchor timestamp (default "$POC_DEMO_DAY 12:00:00+00")
#
# Requires initdb, pg_ctl, psql, pg_isready and .venv with the parquet-poc extra.
set -euo pipefail
umask 077

if [[ $# != 1 || $1 != /* ]]; then
    echo "Usage: bash $0 /absolute/path/to/new-store" >&2
    exit 2
fi
out="$1"
mkdir "$out"  # Never overwrite a previous export.

DEMO_DAY="${POC_DEMO_DAY:-2026-12-16}"
[[ "$DEMO_DAY" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "POC_DEMO_DAY must be YYYY-MM-DD" >&2; exit 2; }
ANCHOR="${POC_DEMO_ANCHOR:-$DEMO_DAY 12:00:00+00}"
python=.venv/bin/python
SINCE="${DEMO_DAY}T00:00:00+00:00"
UNTIL=$("$python" -c 'from datetime import date, timedelta; import sys; print((date.fromisoformat(sys.argv[1]) + timedelta(days=1)).isoformat() + "T00:00:00+00:00")' "$DEMO_DAY")
SUMMARY_DATE="$DEMO_DAY"
hours=()
for h in 00 01 02 03 04 05 06 07 08 09 10 11 12 13 14 15 16 17 18 19 20 21 22 23; do
    hours+=("${DEMO_DAY}T${h}:00:00+00:00")
done

work=$(mktemp -d "${TMPDIR:-/tmp}/e2e.XXXXXX")
pg_ctl_dir="$work/pg-controller"
pg_svc_dir="$work/pg-service"
svc_port=55433
cleanup() {
    for pg in "$pg_ctl_dir" "$pg_svc_dir"; do
        if [[ -f "$pg/postmaster.pid" ]]; then pg_ctl -D "$pg" -m fast -w stop >/dev/null; fi
    done
    dropdb -h "$pg_svc_dir" -p "$svc_port" -U metrics_service metrics_service_neg >/dev/null 2>&1 || true
    rm -rf -- "$work"
}
trap cleanup EXIT

failures=0
ok()  { echo "ok    - $*"; }
bad() { echo "FAIL  - $*"; failures=$((failures + 1)); }

# shellcheck source=tools/poc_controller_fixture.sh
# shellcheck disable=SC1091
source "$(dirname "${BASH_SOURCE[0]}")/poc_controller_fixture.sh"

# ---------------------------------------------------------------- Controller (seeded)
controller_fixture_init "$pg_ctl_dir" "$work"
controller_fixture_seed "$work" 5432 "$ANCHOR"
source_id=$(controller_fixture_source "$work" 5432)
demo_events=$(psql -Xq -At -h "$work" -p 5432 -U awx -d postgres -c "select count(*) from main_jobevent where job_created >= '$DEMO_DAY'::timestamptz")
echo "Controller seeded: source=$source_id day=$DEMO_DAY anchor=$ANCHOR demo_events=$demo_events"

# ------------------------------------------------------------ Service (migrated)
initdb -D "$pg_svc_dir" -U metrics_service --auth-local=trust --auth-host=reject --no-locale >/dev/null
pg_ctl -D "$pg_svc_dir" -l "$work/service.log" -o "-k '$pg_svc_dir' -c listen_addresses='' -p $svc_port" -w start >/dev/null
createdb -h "$pg_svc_dir" -p "$svc_port" -U metrics_service metrics_service

export DJANGO_SETTINGS_MODULE=metrics_service.settings
export PYTHONPATH=.
export METRICS_SERVICE_DATABASES__default__ENGINE=django.db.backends.postgresql
export METRICS_SERVICE_DATABASES__default__NAME=metrics_service
export METRICS_SERVICE_DATABASES__default__HOST="$pg_svc_dir"
export METRICS_SERVICE_DATABASES__default__PORT="$svc_port"
export METRICS_SERVICE_DATABASES__default__USER=metrics_service
export METRICS_SERVICE_DATABASES__awx__HOST="$work"
export METRICS_SERVICE_DATABASES__awx__PORT=5432
export METRICS_SERVICE_DATABASES__awx__USER=collector
export METRICS_SERVICE_DATABASES__awx__NAME=postgres
export METRICS_SERVICE_POC_ANALYTICS_STORE="$out"
export METRICS_SERVICE_POC_ANALYTICS_SOURCE_UUID="$source_id"
export METRICS_SERVICE_POC_PARQUET_ROLLUPS=true
export METRICS_SERVICE_POC_PARQUET_DASHBOARD=true
export METRICS_SERVICE_LOG_LEVEL=WARNING

echo "Running service migrations..."
"$python" manage.py migrate >/dev/null
ok "service database migrated (PostgreSQL, separate from Controller)"

command=("$python" manage.py poc_analytics_pipeline)

# --------------------------------------- Stage 1: hourly publishing (Controller up)
echo "Collecting 24 hourly generations for $DEMO_DAY..."
"${command[@]}" collect-hours --expected-source "$source_id" --since "$SINCE" --until "$UNTIL" > "$work/collect-hours.json"
hourly_gens=$("$python" -c 'import json,sys; print(" ".join(item["generation"] for item in json.load(open(sys.argv[1]))))' "$work/collect-hours.json")
echo "Generations: $hourly_gens"
test "$(printf '%s' "$hourly_gens" | wc -w | tr -d ' ')" = 24 || bad "expected 24 hourly generations, got: $hourly_gens"

# Expected terminal-status jobs and host summaries from the committed Parquet (independent).
if "$python" - "$out" "$hourly_gens" <<'PY' > "$work/expected.json"
import json, sys
from pathlib import Path
import duckdb

store = Path(sys.argv[1])
terminal = ("failed", "successful")
job_ids, hosts = set(), 0
with duckdb.connect(":memory:") as db:
    for gen in sys.argv[2].split():
        path = str(store / gen / "controller.unified_jobs_dashboard.parquet")
        for (fid,) in db.execute(
            "SELECT id FROM read_parquet(?) WHERE status IN (SELECT unnest(?))", [path, list(terminal)]
        ).fetchall():
            job_ids.add(fid)
        hosts += db.execute(
            "SELECT count(*) FROM read_parquet(?)",
            [str(store / gen / "controller.job_host_summary_service.parquet")],
        ).fetchone()[0]
print(json.dumps({"job_ids": sorted(job_ids), "host_summaries": hosts}))
PY
then
    ok "expected jobs/hosts computed from committed Parquet"
else
    echo "failed to compute expectations from committed Parquet" >&2
    exit 1
fi

# Dashboard must be populated by the after-publish hooks BEFORE any manual projection.
if EXPECTED_FILE="$work/expected.json" "$python" - > "$work/assert-hooks.json" <<'PY'
import django
django.setup()
import json, os, sys
from apps.dashboard_reports.models import JobData, JobHostSummary

expected = json.load(open(os.environ["EXPECTED_FILE"]))
job_ids = expected["job_ids"]
present = set(JobData.objects.filter(job_id__in=job_ids).values_list("job_id", flat=True))
hosts = JobHostSummary.objects.filter(job_data__job_id__in=job_ids).count()
result = {
    "expected_jobs": len(job_ids),
    "hook_projected_jobs": len(present),
    "job_data_rows_total": JobData.objects.count(),
    "host_summaries": hosts,
    "host_summaries_expected": expected["host_summaries"],
}
print(json.dumps(result))
if present != set(job_ids) or hosts != expected["host_summaries"] or JobData.objects.count() != len(present):
    sys.exit(1)
PY
then
    ok "after-publish hooks projected jobs/hosts without manual projection ($(cat "$work/assert-hooks.json"))"
else
    bad "dashboard not populated by hooks:\n$(cat "$work/assert-hooks.json")"
fi

# --------------------------------------- Stage 1b: live-fixture parity oracle (Controller up)
compare_hour=$(psql -Xq -At -h "$work" -p 5432 -U awx -d postgres -c "select to_char(date_trunc('hour', min(job_created)) at time zone 'UTC', 'YYYY-MM-DD\"T\"HH24:00:00+00:00') from main_jobevent where job_created >= '$DEMO_DAY'::timestamptz")
echo "Oracle compare for seeded hour ${compare_hour} (live, read-only fixture)..."
if POC_COMPARE_HOUR="$compare_hour" "$python" manage.py shell < tools/poc_compare_hourly_rollups.py > "$work/compare.log" 2>&1; then
    cat "$work/compare.log"
    matched=$(grep -c '^Matched ' "$work/compare.log" || true)
    if [[ "$matched" == 4 ]]; then
        ok "live-vs-Parquet oracle matched all four production rollups for $compare_hour"
    else
        bad "oracle matched $matched rollups, expected 4:\n$(cat "$work/compare.log")"
    fi
else
    bad "oracle compare failed for $compare_hour:\n$(cat "$work/compare.log")"
fi

# --------------------------------------- Controller disconnected from here on
pg_ctl -D "$pg_ctl_dir" -m fast -w stop >/dev/null
if pg_isready -h "$work" -p 5432 -U awx -d postgres >/dev/null 2>&1; then
    bad "Controller PostgreSQL still reachable after shutdown"
else
    ok "Controller PostgreSQL stopped; consumers run with Controller disconnected"
fi

# Source facts: every committed generation must bind to the expected Controller.
if EXPECTED_SOURCE="$source_id" "$python" - "$out" "$hourly_gens" > "$work/assert-source.json" <<'PY'
import json, os, sys
from pathlib import Path

source = os.environ["EXPECTED_SOURCE"]
bad = [g for g in sys.argv[2].split()
       if json.loads((Path(sys.argv[1]) / g / "manifest.json").read_text())["source"] != source]
print(json.dumps({"mismatched": bad}))
sys.exit(1 if bad else 0)
PY
then
    ok "all 24 generations bind to expected Controller source $source_id"
else
    bad "generation source mismatch: $(cat "$work/assert-source.json")"
fi

# Offline verify + idempotent replay of every generation.
for gen in $hourly_gens; do
    if "${command[@]}" verify "$gen" > "$work/verify-$gen.json" 2>&1; then
        ok "verify offline: $gen"
    else
        bad "verify failed for $gen: $(cat "$work/verify-$gen.json")"
    fi
    if "${command[@]}" project-dashboard "$gen" > "$work/dash-$gen.json" 2>&1; then
        :
    else
        bad "project-dashboard failed for $gen: $(cat "$work/dash-$gen.json")"
    fi
done
ok "verify + offline project-dashboard replay succeeded for all 24 generations"

if EXPECTED_FILE="$work/expected.json" "$python" - > "$work/assert-dashboard.json" <<'PY'
import django
django.setup()
import json, os, sys
from apps.dashboard_reports.models import JobData, JobHostSummary

expected = json.load(open(os.environ["EXPECTED_FILE"]))
job_ids = expected["job_ids"]
present = set(JobData.objects.filter(job_id__in=job_ids).values_list("job_id", flat=True))
missing = sorted(set(job_ids) - present)
hosts = JobHostSummary.objects.filter(job_data__job_id__in=job_ids).count()
result = {
    "expected_jobs": len(job_ids),
    "projected_jobs": len(present),
    "missing_job_ids": missing,
    "job_data_rows_total": JobData.objects.count(),
    "host_summaries": hosts,
    "host_summaries_expected": expected["host_summaries"],
}
print(json.dumps(result))
if missing or result["job_data_rows_total"] != len(present) or hosts != expected["host_summaries"]:
    sys.exit(1)
PY
then
    ok "dashboard projects every terminal seeded job exactly once ($(cat "$work/assert-dashboard.json"))"
else
    bad "dashboard projection mismatch: $(cat "$work/assert-dashboard.json")"
fi

# --------------------------------------- Stage 3: partial-day negative test (scratch service DB)
neg_store="$work/partial-store"
mkdir "$neg_store"
cp -R "$out/." "$neg_store/"
gen_08=$("$python" - "$neg_store" "$DEMO_DAY" <<'PY'
import json, sys
from pathlib import Path

for item in Path(sys.argv[1]).iterdir():
    if item.is_dir() and not item.name.startswith("."):
        manifest = json.loads((item / "manifest.json").read_text())
        if manifest["since"].startswith(sys.argv[2] + "T08:"):
            print(item.name)
            break
PY
)
[[ -n "$gen_08" && -d "$neg_store/$gen_08" ]] || { echo "could not locate the 08:00 generation to remove" >&2; exit 1; }
rm -rf -- "$neg_store/$gen_08"
echo "Partial store: removed $gen_08 ($DEMO_DAY 08:00 hour)"
createdb -h "$pg_svc_dir" -p "$svc_port" -U metrics_service metrics_service_neg
METRICS_SERVICE_DATABASES__default__NAME=metrics_service_neg "$python" manage.py migrate >/dev/null
if METRICS_SERVICE_DATABASES__default__NAME=metrics_service_neg METRICS_SERVICE_POC_ANALYTICS_STORE="$neg_store" "$python" - "$DEMO_DAY" > "$work/negative.json" <<'PY'
import django
django.setup()
import json, sys
from datetime import date

from apps.tasks.collectors.daily_metrics_rollup import daily_metrics_rollup

summary_date = sys.argv[1]
result = daily_metrics_rollup(summary_date=summary_date)

from apps.tasks.models import AnonymizedMetricsPayload, DailyMetricsSummary

summary_rows = DailyMetricsSummary.objects.filter(summary_date=date.fromisoformat(summary_date)).count()
payload_rows = AnonymizedMetricsPayload.objects.count()
print(json.dumps({"rollup_status": result.get("status"), "error": result.get("error"),
                  "summaries": summary_rows, "payloads": payload_rows}))
if result.get("status") == "success" or summary_rows or payload_rows:
    sys.exit(1)
PY
then
    ok "partial day refused: no summary, no payload ($(cat "$work/negative.json"))"
else
    bad "partial day produced a result or rows: $(cat "$work/negative.json" 2>/dev/null)"
fi
dropdb -h "$pg_svc_dir" -p "$svc_port" -U metrics_service metrics_service_neg

# ------------------------- Stage 4: real daily rollup + anonymize from committed Parquet
export SUMMARY_DATE SINCE_ISO="$SINCE" UNTIL_ISO="$UNTIL" LAST_HOUR="${hours[23]}" HOURS="${hours[*]}"
if "$python" - > "$work/daily.json" <<'PY'
import django
django.setup()
import json, os

since, until = os.environ["SINCE_ISO"], os.environ["UNTIL_ISO"]
summary_date = os.environ["SUMMARY_DATE"]

results = {}

def leg(key, fn):
    try:
        results[key] = fn()
    except Exception as exc:
        results[key] = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}

# Service-local executions only; Controller collectors are not invoked in Parquet mode.
from apps.tasks.collectors.collect_daily_metrics import collect_daily_metrics
leg("daily:task_executions_service", lambda: collect_daily_metrics(
    collector_type="task_executions_service", since=since, until=until))

from apps.tasks.collectors.daily_metrics_rollup import daily_metrics_rollup
leg("rollup", lambda: daily_metrics_rollup(summary_date=summary_date))

from apps.tasks.collectors.daily_anonymize_and_prepare import daily_anonymize_and_prepare
leg("anonymize", lambda: daily_anonymize_and_prepare(summary_date=summary_date))

print(json.dumps(results, default=str, indent=2))
PY
then
    ok "daily rollup + anonymize ran with Controller disconnected"
else
    bad "daily/anonymize driver crashed:\n$(cat "$work/daily.json" 2>/dev/null)"
fi

# Replay + race: summary and payload must not duplicate or regress.
if "$python" - > "$work/replay.json" <<'PY'
import django
django.setup()
import json, os
from concurrent.futures import ThreadPoolExecutor

from django.db import connections

summary_date = os.environ["SUMMARY_DATE"]
out = {}

def tick():
    connections.close_all()
    from apps.tasks.collectors.daily_metrics_rollup import daily_metrics_rollup
    from apps.tasks.collectors.daily_anonymize_and_prepare import daily_anonymize_and_prepare
    r = {"rollup_replay": daily_metrics_rollup(summary_date=summary_date),
         "anonymize_replay": daily_anonymize_and_prepare(summary_date=summary_date)}
    connections.close_all()
    return r

out.update(tick())

def race(_):
    connections.close_all()
    from apps.tasks.collectors.daily_anonymize_and_prepare import daily_anonymize_and_prepare
    result = daily_anonymize_and_prepare(summary_date=summary_date)
    connections.close_all()
    return result

with ThreadPoolExecutor(max_workers=2) as pool:
    out["race"] = list(pool.map(race, range(2)))
print(json.dumps(out, default=str, indent=2))
PY
then
    ok "rollup/anonymize replay and concurrent race completed"
else
    bad "replay driver crashed:\n$(cat "$work/replay.json" 2>/dev/null)"
fi

if FAILURES_FILE="$work/daily.json" REPLAY_FILE="$work/replay.json" "$python" - > "$work/assert-daily.json" <<'PY'
import django
django.setup()
import json, os, sys
from datetime import date

from apps.tasks.models import AnonymizedMetricsPayload, DailyMetricsSummary, HourlyMetricsCollection

legs = json.load(open(os.environ["FAILURES_FILE"])) or {}
try:
    replay = json.load(open(os.environ["REPLAY_FILE"])) or {}
except Exception:
    replay = {}
results = {}
failed = []
for key, value in legs.items():
    status = value.get("status") if isinstance(value, dict) else None
    results[key] = status
    if status != "success":
        failed.append(key)
results["replay"] = {
    "rollup_replay": (replay.get("rollup_replay") or {}).get("status"),
    "anonymize_replay": (replay.get("anonymize_replay") or {}).get("status"),
    "race_statuses": [(r or {}).get("status") for r in (replay.get("race") or [])],
}

# No Controller-sourced hourly rows may exist; service-local task executions are allowed.
allowed = {"task_executions_service"}
collected = sorted(set(HourlyMetricsCollection.objects.values_list("collector_type", flat=True)))
results["hourly_collection_types"] = collected
controller_rows = HourlyMetricsCollection.objects.exclude(collector_type__in=allowed).count()
results["controller_hourly_rows"] = controller_rows
if controller_rows:
    failed.append(f"controller_hourly_rows:{controller_rows}")

try:
    summary_date = date.fromisoformat(os.environ["SUMMARY_DATE"])
    summaries = list(DailyMetricsSummary.objects.filter(summary_date=summary_date))
    results["daily_summaries"] = len(summaries)
    if len(summaries) != 1:
        failed.append(f"daily_summary_count:{len(summaries)}")
    summary = summaries[0] if summaries else None
    if summary:
        results["daily_summary_status"] = summary.status
        results["hourly_collections_count"] = summary.hourly_collections_count
        results["missing_hours"] = summary.missing_hours
        if summary.missing_hours:
            failed.append(f"missing_inputs:{len(summary.missing_hours)}")
        if summary.status != "anonymized":
            failed.append(f"daily_summary_status:{summary.status}")
    payloads = list(AnonymizedMetricsPayload.objects.filter(daily_summary=summary)) if summary else []
    results["payloads"] = len(payloads)
    results["payload_statuses"] = [p.status for p in payloads]
    if len(payloads) != 1:
        failed.append(f"payload_count:{len(payloads)}")
    payload = payloads[0] if payloads else None
    if payload:
        blob = json.dumps(payload.anonymized_data, default=str)
        stats = payload.anonymized_data.get("statistics") or {}
        results["payload_bytes"] = len(blob)
        results["payload_has_statistics"] = bool(stats)
        results["payload_leaks_hostnames"] = "metrics-demo-host" in blob
        results["payload_leaks_launched_by"] = "launched_by" in blob
        if not stats:
            failed.append("payload_statistics")
        if "metrics-demo-host" in blob or "launched_by" in blob:
            failed.append("payload_privacy")
        if payload.status != "pending":
            failed.append(f"payload_status:{payload.status}")
except Exception as exc:
    results["assert_error"] = str(exc)
    failed.append("assertions")

print(json.dumps(results, indent=2))
if failed:
    print("FAILED_LEGS: " + ", ".join(failed), file=sys.stderr)
    sys.exit(1)
PY
then
    ok "daily summary and single pending payload verified after replay/race ($(cat "$work/assert-daily.json" | tr -d '\n' | head -c 400)...)"
else
    bad "daily pipeline check failed:\n$(cat "$work/assert-daily.json")"
fi

# --------------------------------------- Stage 5 (offline): independently compare counts
if [[ -s "$work/assert-daily.json" ]]; then
    if "$python" - "$out" "$hourly_gens" "$SUMMARY_DATE" > "$work/counts.json" <<'PY'
import django
django.setup()
import json, sys
from pathlib import Path
import duckdb

store = Path(sys.argv[1])
generations = sys.argv[2].split()

def parquet_arg(dataset):
    return [str(store / g / dataset) for g in generations]

with duckdb.connect(":memory:") as db:
    def scalar(sql, paths):
        return db.execute(sql, [paths]).fetchone()[0]
    jobs = parquet_arg("controller.unified_jobs_dashboard.parquet")
    hosts = parquet_arg("controller.job_host_summary_service.parquet")
    events = parquet_arg("controller.main_jobevent_service.parquet")
    expected = {
        "rollup_period_jobs_total": scalar("SELECT count(*) FROM read_parquet(?) WHERE finished IS NOT NULL", jobs),
        "rollup_period_jobs_failed": scalar("SELECT count(*) FROM read_parquet(?) WHERE status = 'failed'", jobs),
        "rollup_period_jobs_successful": scalar("SELECT count(*) FROM read_parquet(?) WHERE status = 'successful'", jobs),
        "rollup_period_unique_hosts_total": scalar("SELECT count(DISTINCT host_remote_id) FROM read_parquet(?)", hosts),
        "rollup_period_job_host_pairs_total": scalar("SELECT count(*) FROM read_parquet(?)", hosts),
        "rollup_period_collected_events_total": scalar("SELECT count(*) FROM read_parquet(?)", events),
    }

from apps.tasks.models import AnonymizedMetricsPayload, DailyMetricsSummary
from datetime import date

summary = DailyMetricsSummary.objects.get(summary_date=date.fromisoformat(sys.argv[3]))
payload = AnonymizedMetricsPayload.objects.get(daily_summary=summary)
stats = payload.anonymized_data.get("statistics") or {}

comparison = {}
failures = []
for key, exp in expected.items():
    got = stats.get(key)
    ok = got == exp
    comparison[key] = {"expected": exp, "payload": got, "match": ok}
    if not ok:
        failures.append(key)
print(json.dumps(comparison, indent=2))
if failures:
    print("COUNT_MISMATCH: " + ", ".join(failures), file=sys.stderr)
    sys.exit(1)
PY
    then
        ok "independently computed Parquet counts match payload statistics ($(cat "$work/counts.json" | tr -d '\n '))"
    else
        bad "payload statistics mismatch vs committed Parquet:\n$(cat "$work/counts.json")"
    fi
fi

# Preserve the run's evidence next to the generations (store is kept; temp was wiped).
artifacts="$out/.e2e-artifacts"
mkdir -p "$artifacts"
for name in collect-hours.json expected.json assert-hooks.json assert-source.json \
            assert-dashboard.json compare.log controller.log service.log \
            daily.json replay.json assert-daily.json counts.json negative.json \
            $(cd "$work" && ls verify-*.json dash-*.json 2>/dev/null); do
    [[ -f "$work/$name" ]] && cp "$work/$name" "$artifacts/"
done
echo
echo "Artifacts preserved at: $artifacts"
echo "Generations preserved at: $out"
if (( failures > 0 )); then
    echo "E2E RESULT: FAIL ($failures check(s) failed)"
    exit 1
fi
echo "E2E RESULT: PASS"
