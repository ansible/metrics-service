#!/usr/bin/env bash
# Disposable Controller-shaped PostgreSQL fixture. Run from the service repository root.
set -euo pipefail
work=$(mktemp -d "${TMPDIR:-/tmp}/poc2255.XXXXXX")
work=$(cd "$work" && pwd -P)
pg="$work/pg"
cleanup() {
    if [ -f "$pg/postmaster.pid" ]; then pg_ctl -D "$pg" -m fast -w stop >/dev/null; fi
    rm -rf -- "$work"
}
trap cleanup EXIT
export PGHOST="$work" PGPORT=5432 PGUSER=pocowner PGDATABASE=postgres
initdb -D "$pg" -U "$PGUSER" --auth-local=trust --auth-host=reject --no-locale >/dev/null
pg_ctl -D "$pg" -l "$work/postgres.log" -o "-k '$work' -c listen_addresses='' -p $PGPORT" -w start >/dev/null
source_id=54a7c85d-f7cd-44bf-ac97-5dc96ffca807
psql -X -q -v ON_ERROR_STOP=1 -v uuid="$source_id" <<'SQL'
CREATE TABLE conf_setting (key text PRIMARY KEY, value text);
INSERT INTO conf_setting VALUES ('INSTALL_UUID', to_json(:'uuid'::text)::text);
CREATE TABLE main_hostmetricsummarymonthly (
    id bigint PRIMARY KEY, date date NOT NULL, license_capacity bigint NOT NULL,
    license_consumed bigint NOT NULL, hosts_added integer NOT NULL,
    hosts_deleted integer NOT NULL, indirectly_managed_hosts integer NOT NULL
);
INSERT INTO main_hostmetricsummarymonthly VALUES
    (1, '2026-09-01', 9007199254740993, 17, 3, 2, 0),
    (2, '2026-10-01', 200, 23, 7, 1, 4);
CREATE ROLE pilot_reader LOGIN;
GRANT SELECT ON conf_setting, main_hostmetricsummarymonthly TO pilot_reader;
SQL
export METRICS_SERVICE_DATABASES__awx__HOST="$PGHOST" METRICS_SERVICE_DATABASES__awx__PORT="$PGPORT"
export METRICS_SERVICE_DATABASES__awx__USER=pilot_reader METRICS_SERVICE_DATABASES__awx__NAME="$PGDATABASE"
python=${PYTHON:-.venv/bin/python}
command=("$python" manage.py poc_controller_parquet)
publish=(--store "$work/store" --expected-source "$source_id" --batch-size 1)
"${command[@]}" "${publish[@]}" > "$work/a.json" &
first=$!
"${command[@]}" "${publish[@]}" > "$work/b.json" &
second=$!
wait "$first"
wait "$second"
snapshot=$("$python" - "$work" <<'PY'
import json, sys
from pathlib import Path
import duckdb, psycopg
work = Path(sys.argv[1])
a,b = (json.loads((work / f"{name}.json").read_text()) for name in ("a","b"))
assert {a["status"], b["status"]} == {"published","existing"}
assert a["directory"] == b["directory"] and a["rows"] == b["rows"] == 2
with psycopg.connect() as pg, duckdb.connect(":memory:") as db:
    expected = pg.execute("select * from main_hostmetricsummarymonthly order by id").fetchall()
    actual = db.execute("select * from read_parquet(?) order by id", [a["directory"] + "/data.parquet"]).fetchall()
    assert expected == actual and actual[0][2] == 9007199254740993
print(a["directory"])
PY
)
echo "PASS: concurrent publication, two native-date rows equal PostgreSQL, bigint > 2^53 preserved"
if "${command[@]}" --store "$work/wrong" --expected-source 00000000-0000-0000-0000-000000000000 >"$work/err" 2>&1; then exit 1; fi
grep -q 'does not match' "$work/err"
test ! -e "$work/wrong"
psql -X -q -v ON_ERROR_STOP=1 -c 'ALTER TABLE main_hostmetricsummarymonthly ALTER COLUMN hosts_added DROP NOT NULL; UPDATE main_hostmetricsummarymonthly SET hosts_added = NULL WHERE id = 2'
if "${command[@]}" --store "$work/invalid" --expected-source "$source_id" --batch-size 1 >"$work/err" 2>&1; then exit 1; fi
grep -q 'Unexpected null' "$work/err"
test -z "$(find "$work/invalid" -type f -print)"
echo "PASS: invalid second batch leaves no published artifact"
psql -X -q -v ON_ERROR_STOP=1 -c 'TRUNCATE main_hostmetricsummarymonthly'
"${command[@]}" --store "$work/empty" --expected-source "$source_id" > "$work/empty.json"
"$python" -c 'import json,sys; assert json.load(open(sys.argv[1]))["rows"] == 0' "$work/empty.json"
echo "PASS: mismatched identity rejected; empty snapshot publishes zero rows"
pg_ctl -D "$pg" -m fast -w stop >/dev/null
cp -R "$work/store" "$work/restored"
restored="$work/restored/${snapshot#"$work/store/"}"
rm -r -- "$work/store"
"${command[@]}" --verify "$restored"
if [ -n "${POC_SAMPLE_DIR:-}" ]; then
    mkdir "$POC_SAMPLE_DIR" # Refuse to overwrite an existing sample.
    cp -R "$work/restored/." "$POC_SAMPLE_DIR/"
fi
printf 'damaged' >> "$restored/data.parquet"
if "${command[@]}" --verify "$restored" >"$work/err" 2>&1; then exit 1; fi
grep -q 'checksum or schema mismatch' "$work/err"
echo "PASS: independent copy verified offline; corrupted artifact rejected"
