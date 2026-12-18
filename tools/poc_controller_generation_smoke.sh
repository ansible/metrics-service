#!/usr/bin/env bash
# Run from the metrics-service checkout with the paired metrics-utility beside it.
set -euo pipefail
umask 077
if [[ $# != 1 || $1 != /* ]]; then
    echo "Usage: bash $0 /absolute/path/to/new-store" >&2
    exit 2
fi
mkdir "$1" # Never overwrite a previous export.
export METRICS_SERVICE_POC_ANALYTICS_STORE="$1"
work=$(mktemp -d "${TMPDIR:-/tmp}/dbparquet.XXXXXX")
pg="$work/pg"
cleanup() {
    if [[ -f "$pg/postmaster.pid" ]]; then pg_ctl -D "$pg" -m fast -w stop >/dev/null; fi
    rm -rf -- "$work"
}
trap cleanup EXIT
export PGHOST="$work" PGPORT=5432 PGDATABASE=postgres PGUSER=awx PGTZ=UTC
initdb -D "$pg" -U awx --auth-local=trust --auth-host=reject --no-locale >/dev/null
pg_ctl -D "$pg" -l "$work/postgres.log" -o "-k '$work' -c listen_addresses=''" -w start >/dev/null
fixture=../metrics-utility/tools/docker
sql=(psql -Xq -v ON_ERROR_STOP=1)
"${sql[@]}" -f "$fixture/latest.sql" >/dev/null
for seed in conf_setting main_hostmetric main_instance main_jobhostsummary dab_feature_flags main_indirectmanagednodeaudit; do
    "${sql[@]}" -f "$fixture/$seed.sql" >/dev/null
done
"${sql[@]}" -f tools/seed-awx-demo.sql >/dev/null
"${sql[@]}" <<'SQL'
CREATE ROLE collector LOGIN;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO collector;
ALTER ROLE collector SET default_transaction_read_only = on;
SQL
source_id=$("${sql[@]}" -Atc "select value #>> '{}' from conf_setting where key='INSTALL_UUID'")
since=$("${sql[@]}" -Atc "select max(job_created) - interval '3 hours' from main_jobevent")
until=$("${sql[@]}" -Atc "select max(job_created) + interval '1 hour' from main_jobevent")
"${sql[@]}" -At -v since="$since" -v until="$until" > "$work/event-ids" <<'SQL'
SELECT id FROM main_jobevent WHERE modified >= :'since' AND modified < :'until' ORDER BY id;
SQL
export METRICS_SERVICE_DATABASES__awx__HOST="$PGHOST" METRICS_SERVICE_DATABASES__awx__PORT="$PGPORT"
export METRICS_SERVICE_DATABASES__awx__USER=collector METRICS_SERVICE_DATABASES__awx__NAME="$PGDATABASE"
export METRICS_SERVICE_POC_PARQUET_DASHBOARD=false
command=(.venv/bin/python manage.py poc_analytics_pipeline)
collect=(collect --expected-source "$source_id" --since "$since" --until "$until")
"${command[@]}" "${collect[@]}" > "$work/result"
generation=$(.venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["generation"])' < "$work/result")
dir="$1/$generation"
cp "$dir/manifest.json" "$work/manifest.json"
"${command[@]}" "${collect[@]}" > "$work/retry"
cmp "$work/result" "$work/retry"
cmp "$work/manifest.json" "$dir/manifest.json"
pg_ctl -D "$pg" -m fast -w stop >/dev/null
"${command[@]}" verify "$generation"
.venv/bin/python - "$dir/controller.events_table.parquet" "$work/event-ids" <<'PY'
import sys
from pathlib import Path

import duckdb

expected = [int(line) for line in Path(sys.argv[2]).read_text().splitlines()]
with duckdb.connect() as db:
    actual = db.execute("SELECT id FROM read_parquet(?) ORDER BY id", [sys.argv[1]]).fetchall()
if len(expected) != 216 or actual != [(event_id,) for event_id in expected]:
    raise ValueError("Exported events differ from the seeded Controller events")
print(f"Verified all {len(actual)} event IDs with PostgreSQL stopped.")
PY
echo "Export: $dir"
