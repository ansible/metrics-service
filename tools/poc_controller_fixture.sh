#!/usr/bin/env bash
# Shared Controller (seeded) PostgreSQL bootstrap for the POC smoke scripts.
# Source this file from bash; do not execute it. Both poc_controller_generation_smoke.sh and
# poc_controller_pipeline_e2e.sh reuse it so the fixture layout stays in one place.
#
# Fixtures: metrics-utility/tools/docker/latest.sql plus the seed dumps, and
# tools/seed-awx-demo.sql (run from the repository root). Synthetic data only.
#
# Optional anchor: pass an ISO-8601 timestamp as the third argument to
# controller_fixture_seed to pin the demo seed's clock via the demo.anchor_now
# session setting (see tools/seed-awx-demo.sql). Without it the fixture uses now().
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    echo "Source this file; do not execute it." >&2
    exit 2
fi

# controller_fixture_init <pg_dir> <socket_and_log_dir>
controller_fixture_init() {
    local pg="$1" sock="$2"
    initdb -D "$pg" -U awx --auth-local=trust --auth-host=reject --no-locale >/dev/null
    pg_ctl -D "$pg" -l "$sock/controller.log" -o "-k '$sock' -c listen_addresses=''" -w start >/dev/null
}

# controller_fixture_seed <socket_dir> <port> [anchor_now]
controller_fixture_seed() {
    local sock="$1" port="$2" anchor="${3:-}"
    export PGHOST="$sock" PGPORT="$port" PGDATABASE=postgres PGUSER=awx PGTZ=UTC
    local anchor_re='^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(:[0-9]{2})?(\.[0-9]+)?([+-][0-9]{2}(:?[0-9]{2})?|Z)?$'
    if [[ -n "$anchor" ]] && ! [[ "$anchor" =~ $anchor_re ]]; then
        echo "Invalid demo.anchor_now value: $anchor" >&2
        return 2
    fi
    local sql=(psql -Xq -v ON_ERROR_STOP=1)
    local fixture=../metrics-utility/tools/docker
    "${sql[@]}" -f "$fixture/latest.sql" >/dev/null
    local seed
    for seed in conf_setting main_hostmetric main_instance main_jobhostsummary dab_feature_flags main_indirectmanagednodeaudit; do
        "${sql[@]}" -f "$fixture/$seed.sql" >/dev/null
    done
    if [[ -n "$anchor" ]]; then
        "${sql[@]}" -c "SET demo.anchor_now = '$anchor'" -f tools/seed-awx-demo.sql >/dev/null
    else
        "${sql[@]}" -f tools/seed-awx-demo.sql >/dev/null
    fi
    "${sql[@]}" <<'SQL'
CREATE ROLE collector LOGIN;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO collector;
ALTER ROLE collector SET default_transaction_read_only = on;
SQL
}

# controller_fixture_source <socket_dir> <port>  -> prints INSTALL_UUID
controller_fixture_source() {
    psql -Xq -At -h "$1" -p "$2" -U awx -d postgres \
        -c "select value #>> '{}' from conf_setting where key='INSTALL_UUID'"
}
