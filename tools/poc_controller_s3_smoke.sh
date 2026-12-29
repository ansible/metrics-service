#!/usr/bin/env bash
# Run at the service root with paired Utility, PostgreSQL tools and moto_server.
set -euo pipefail
umask 077
source tools/poc_controller_fixture.sh
work=$(mktemp -d "${TMPDIR:-/tmp}/s3poc.XXXXXX")
cleanup() {
    if [[ -n ${server:-} ]]; then kill "$server" 2>/dev/null || true; fi
    for db in "$work/controller" "$work/metrics"; do
        if [[ -f $db/postmaster.pid ]]; then pg_ctl -D "$db" -w -m fast stop >/dev/null; fi
    done
    rm -rf -- "$work"
}
trap cleanup EXIT
python=.venv/bin/python
port=$("$python" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
moto_server -H 127.0.0.1 -p "$port" >"$work/moto.log" 2>&1 &
server=$!
export PGPORT=5432
controller_fixture_init "$work/controller" "$work"
controller_fixture_seed "$work" "$PGPORT" '2026-12-16T12:00:00Z'
source_id=$(controller_fixture_source "$work" "$PGPORT")
initdb -D "$work/metrics" -U metrics_service --auth-local=trust --auth-host=reject --no-locale >/dev/null
pg_ctl -D "$work/metrics" -l "$work/service.log" -o "-k '$work' -c listen_addresses='' -p 55433" -w start >/dev/null
createdb -h "$work" -p 55433 -U metrics_service metrics_service
export METRICS_SERVICE_DATABASES__default__HOST="$work" METRICS_SERVICE_DATABASES__default__PORT=55433
export METRICS_SERVICE_DATABASES__default__USER=metrics_service METRICS_SERVICE_DATABASES__default__NAME=metrics_service
export METRICS_SERVICE_DATABASES__awx__HOST="$work" METRICS_SERVICE_DATABASES__awx__PORT=5432
export METRICS_SERVICE_DATABASES__awx__USER=collector METRICS_SERVICE_DATABASES__awx__NAME=postgres
export METRICS_SERVICE_POC_PARQUET_BACKEND=s3 METRICS_SERVICE_POC_PARQUET_ROLLUPS=true
export METRICS_SERVICE_POC_ANALYTICS_SOURCE_UUID="$source_id" METRICS_SERVICE_POC_ANALYTICS_STORE="$work/workerA"
export METRICS_SERVICE_POC_S3_ENDPOINT="http://127.0.0.1:$port" METRICS_SERVICE_POC_S3_BUCKET=fixture
export METRICS_SERVICE_POC_S3_REGION=us-east-1 METRICS_SERVICE_POC_S3_PREFIX=pilot
export POC_S3_ACCESS_KEY_ID=fixture POC_S3_SECRET_ACCESS_KEY=fixture
"$python" manage.py migrate --verbosity 0
"$python" manage.py shell -c '
from apps.analytics.parquet_s3 import S3Store
s = S3Store()
assert s.client.meta.endpoint_url.startswith("http://127.0.0.1:")
s.client.create_bucket(Bucket=s.bucket)
s.probe()
'
"$python" manage.py poc_analytics_pipeline collect-hours --expected-source "$source_id" \
    --since 2026-12-16T00:00:00Z --until 2026-12-17T00:00:00Z >"$work/result"
pg_ctl -D "$work/controller" -m fast -w stop >/dev/null
export METRICS_SERVICE_POC_ANALYTICS_STORE="$work/workerB"
"$python" manage.py shell -c '
from datetime import datetime, UTC
from apps.analytics.parquet_s3 import S3Store
from apps.analytics.parquet_generation import committed_paths, verify_generation, window_generation_id
from apps.analytics.tasks import collect_parquet_window
from apps.dashboard_reports.models import JobData, JobHostSummary
from apps.tasks.collectors.daily_metrics_rollup import daily_metrics_rollup
from apps.tasks.collectors.daily_anonymize_and_prepare import daily_anonymize_and_prepare
from apps.tasks.models import AnonymizedMetricsPayload
from uuid import UUID
s = S3Store()
assert len(list(committed_paths())) == 24
assert (JobData.objects.count(), JobHostSummary.objects.count()) == (12,72)
hour = datetime(2026,12,16,8,tzinfo=UTC)
gen = window_generation_id(UUID(s.source),hour,hour.replace(hour=9))
assert verify_generation(gen)["verified_datasets"] == 36
assert collect_parquet_window(hour.isoformat())["dashboard"]["jobs_added"] == 0
m = s.manifest(str(gen))
s._commit(f"{s.index}{gen}.json", b"must not overwrite")
assert s.manifest(str(gen)) == m
assert daily_metrics_rollup(summary_date="2026-12-16")["status"] == "success"
assert daily_anonymize_and_prepare(summary_date="2026-12-16")["status"] == "success"
assert AnonymizedMetricsPayload.objects.get().status == "pending"
from botocore.exceptions import ClientError
s.client.delete_object(Bucket=s.bucket, Key=s._key(m,"controller.credentials_service"))
try:
    verify_generation(gen)
except ClientError as exc:
    assert exc.response["ResponseMetadata"]["HTTPStatusCode"] == 404, exc
else:
    raise AssertionError("Expired input silently accepted")
print("PASS: 24 S3 generations, independent scratch, conditional commit, dashboard replay, daily payload and missing input")
'
test -z "$(find "$work/workerA" "$work/workerB" -type f -print -quit)"
