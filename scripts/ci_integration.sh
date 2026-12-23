#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# The CI validation container owns every PostgreSQL and Garage instance that this script starts.
# Every test empties all the tables, so the pytest processes that share the suite have servers of
# their own. This script makes one database with the schema, stops it, and calls itself for each
# process (tests) and for the checks of the migrations (migrations); each works on a copy.
#   ci_integration.sh
#   ci_integration.sh tests <data directory> <number> <pytest arguments>...
#   ci_integration.sh migrations <data directory>
set -euo pipefail
[[ "${WEATHER_CI_IN_CLUSTER:-}" == "1" && "$(uname -s)" == Linux && "$(id -u)" != 0 ]] || {
  echo 'Database integration requires approved non-root in-cluster CI' >&2
  exit 2
}
cd "$(dirname "$0")/.."
wx_pg_root="$(mktemp -d "${TMPDIR:-/tmp}/weather-schema-ci.XXXXXX")"
wx_pg_started=0
wx_garage_pid=
cleanup() {
  if [[ -n "$wx_garage_pid" ]]; then
    kill "$wx_garage_pid" 2>/dev/null || true
    wait "$wx_garage_pid" 2>/dev/null || true
  fi
  if [[ "$wx_pg_started" == 1 ]]; then
    if ! pg_ctl -D "$wx_pg_root/data" -m immediate -w -t 20 stop >/dev/null 2>&1; then
      if pg_ctl -D "$wx_pg_root/data" status >/dev/null 2>&1; then
        echo 'Disposable PostgreSQL still running; preserving its temporary directory' >&2
        return 1
      fi
    fi
  fi
  rm -rf -- "$wx_pg_root"
}
trap 'wx_exit_status=$?; cleanup || wx_exit_status=1; exit "$wx_exit_status"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$wx_pg_root/socket"
wx_url() { echo "postgresql+asyncpg://$1@/$2?host=$wx_pg_root/socket"; }
# This database is deleted at the end, so nothing waits until it has reached the disk (--no-sync, fsync,
# synchronous_commit, full_page_writes). That changes only what is left after the server or its machine crashes,
# and no test makes them crash. Never copy these settings to a database that is kept.
start_postgres() {
  wx_pg_started=1
  pg_ctl -D "$wx_pg_root/data" -l "$wx_pg_root/server.log" -w -t 30 \
    -o "-k $wx_pg_root/socket -c listen_addresses='' -c max_connections=30 -c shared_buffers=64MB -c fsync=off -c synchronous_commit=off -c full_page_writes=off -c weather.integration_test=on" start >/dev/null
}
# A loopback-only, single-node Garage with the two production bucket names and one test key.
start_garage() {
  wx_garage="$wx_pg_root/garage"
  mkdir -p "$wx_garage/meta" "$wx_garage/data"
  cat > "$wx_garage/garage.toml" <<TOML
metadata_dir = "$wx_garage/meta"
data_dir = "$wx_garage/data"
db_engine = "sqlite"
replication_factor = 1
rpc_bind_addr = "127.0.0.1:$(($1 + 1))"
rpc_public_addr = "127.0.0.1:$(($1 + 1))"
rpc_secret = "$(python3 -c 'import secrets; print(secrets.token_hex(32))')"

[s3_api]
s3_region = "garage"
api_bind_addr = "127.0.0.1:$1"
TOML
  garage -c "$wx_garage/garage.toml" server >"$wx_garage/server.log" 2>&1 &
  wx_garage_pid=$!
  wx_g() { garage -c "$wx_garage/garage.toml" "$@"; }
  for _ in $(seq 60); do wx_g status >/dev/null 2>&1 && break; sleep 0.5; done
  wx_g layout assign -z ci -c 1G "$(wx_g node id -q | cut -d@ -f1)" >/dev/null
  wx_g layout apply --version 1 >/dev/null
  WEATHER_CI_S3_ACCESS_KEY="GK$(python3 -c 'import secrets; print(secrets.token_hex(12))')"
  WEATHER_CI_S3_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  wx_g key import --yes -n weather-ci "$WEATHER_CI_S3_ACCESS_KEY" "$WEATHER_CI_S3_SECRET_KEY" >/dev/null
  for wx_bucket in weather-media weather-originals; do
    wx_g bucket create "$wx_bucket" >/dev/null
    wx_g bucket allow --read --write --owner "$wx_bucket" --key weather-ci >/dev/null
  done
  export WEATHER_CI_S3_ENDPOINT="http://127.0.0.1:$1" WEATHER_CI_S3_ACCESS_KEY WEATHER_CI_S3_SECRET_KEY
  echo "Garage $(wx_g --version 2>/dev/null | head -n1 || true) ready on loopback"
}
case "${1:-}" in
  tests)
    cp -a "$2" "$wx_pg_root/data"
    start_postgres
    start_garage "$((3900 + 10 * $3))"
    WEATHER_CI_DATABASE_URL="$(wx_url weather_migrator weather_ci)"
    WEATHER_CI_ADMIN_DATABASE_URL="$(wx_url postgres weather_ci)"
    export WEATHER_CI_DATABASE_URL WEATHER_CI_ADMIN_DATABASE_URL
    shift 3
    uv run --frozen pytest -m integration "$@"
    # Confirm terminal test success before removing all disposable server state.
    # An immediate stop leaves out the final checkpoint, which only a kept database needs.
    pg_ctl -D "$wx_pg_root/data" -m immediate -w -t 60 stop >/dev/null
    wx_pg_started=0
    exit
    ;;
  migrations)
    cp -a "$2" "$wx_pg_root/data"
    start_postgres
    createdb -h "$wx_pg_root/socket" -U postgres weather_ci_empty
    # Production already holds the restore-drill sentinel schema; the baseline must ignore it.
    psql -h "$wx_pg_root/socket" -U postgres -d weather_ci_empty -v ON_ERROR_STOP=1 -q <<'SQL'
CREATE EXTENSION vector;
ALTER DATABASE weather_ci_empty OWNER TO weather_migrator;
CREATE SCHEMA weather_recovery_drill;
CREATE TABLE weather_recovery_drill.sentinel(operation text NOT NULL, sequence integer NOT NULL,
  PRIMARY KEY (operation, sequence));
INSERT INTO weather_recovery_drill.sentinel VALUES ('ci', 0);
SQL
    WEATHER_CI_DATABASE_URL="$(wx_url weather_migrator weather_ci_empty)"
    export WEATHER_CI_DATABASE_URL
    uv run --frozen python -m alembic upgrade head
    uv run --frozen python -m alembic check
    uv run --frozen python -m alembic current --check-heads
    [[ "$(psql -h "$wx_pg_root/socket" -U postgres -d weather_ci_empty -Atqc "SELECT count(*) FROM weather_recovery_drill.sentinel")" == 1 ]] || {
      echo 'Baseline touched the restore-drill sentinel schema' >&2
      exit 1
    }
    WEATHER_CI_DATABASE_URL="$(wx_url weather_migrator weather_ci)"
    # A repeated upgrade at head is a no-op.
    uv run --frozen python -m alembic upgrade head
    uv run --frozen python -m alembic check
    exit
    ;;
esac
# The production version is read from the weather-pg imageName tag (":<major>.<minor>-<build>-..."),
# so the CI image must move whenever production moves, and a drift fails here loudly.
wx_pg_prod="$(sed -nE 's/^[[:space:]]*imageName:[[:space:]]*[^:[:space:]]+:([0-9]+[.][0-9]+)-.*/\1/p' deploy/k8s/database/cluster.yaml)"
[[ "$wx_pg_prod" =~ ^[0-9]+[.][0-9]+$ ]] || {
  echo 'Cannot read the production PostgreSQL version from deploy/k8s/database/cluster.yaml' >&2
  exit 2
}
wx_pg_ci="$(postgres --version | sed -nE 's/^postgres [(]PostgreSQL[)] ([0-9]+[.][0-9]+).*/\1/p')"
[[ "$wx_pg_ci" == "$wx_pg_prod" ]] || {
  echo "Integration requires the production PostgreSQL $wx_pg_prod image (found ${wx_pg_ci:-unknown})" >&2
  exit 2
}
export WEATHER_CI_PG_VERSION_NUM="$((${wx_pg_prod%%.*} * 10000 + ${wx_pg_prod#*.}))"
# Garage is downloaded while the database is made.
python3 scripts/bootstrap_ci.py garage &
wx_garage_download=$!
initdb -D "$wx_pg_root/data" --username=postgres --auth-local=trust --auth-host=reject \
  --encoding=UTF8 --no-locale --no-sync >/dev/null
start_postgres
createdb -h "$wx_pg_root/socket" -U postgres weather_ci
psql -h "$wx_pg_root/socket" -U postgres -d weather_ci -v ON_ERROR_STOP=1 -q <<'SQL'
CREATE ROLE weather_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE weather_ingest LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE weather_worker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE weather_api LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE weather_editor LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE EXTENSION vector;
ALTER DATABASE weather_ci OWNER TO weather_migrator;
SQL
wx_vector="$(psql -h "$wx_pg_root/socket" -U postgres -d weather_ci -Atqc "SELECT extversion FROM pg_extension WHERE extname='vector'")"
# pgvector comes with the PostgreSQL image, and production creates it the same way (CREATE EXTENSION
# vector in postInitApplicationSQL), so the expected version is the one the image ships.
wx_vector_shipped="$(psql -h "$wx_pg_root/socket" -U postgres -d weather_ci -Atqc "SELECT default_version FROM pg_available_extensions WHERE name='vector'")"
[[ -n "$wx_vector" && "$wx_vector" == "$wx_vector_shipped" ]] || {
  echo "Integration requires the image's pgvector ${wx_vector_shipped:-unknown} (found ${wx_vector:-none})" >&2
  exit 2
}
export WEATHER_CI_VECTOR_VERSION="$wx_vector"
psql -h "$wx_pg_root/socket" -U postgres -d weather_ci -v ON_ERROR_STOP=1 \
  -c "SELECT version() AS postgres_version, (SELECT extversion FROM pg_extension WHERE extname='vector') AS vector_version"
WEATHER_CI_DATABASE_URL="$(wx_url weather_migrator weather_ci)" uv run --frozen python -m alembic upgrade head
# A clean stop, because the directory is copied.
pg_ctl -D "$wx_pg_root/data" -m fast -w -t 60 stop >/dev/null
wx_pg_started=0
echo "Production PostgreSQL timezone package: $(cat /usr/share/doc/weather-ci/production-tzdata.txt)"
sha256sum -c /usr/share/doc/weather-ci/production-denver.sha256
echo "CI timezone package: $(dpkg-query -W -f='${Version}' tzdata)"
uv run --frozen python - <<'PY'
from weather.timemodel.site import IANA_VERSION, TZDATA_VERSION
print(f'Python timezone package: tzdata {TZDATA_VERSION}, IANA {IANA_VERSION}')
PY
wait "$wx_garage_download"
command -v garage >/dev/null || { echo 'Integration requires the bootstrapped Garage binary' >&2; exit 2; }
# CI may split the suite across parallel jobs, each with its own disposable servers.
# "heavy" is the two longest files; "rest" is every other integration test and the migrations,
# so the two shards together are always the whole suite. Unset runs everything.
wx_heavy=(app/tests/test_pipeline_integration.py app/tests/test_media_integration.py)
mapfile -t wx_files < <(grep -rl --include='*.py' --exclude=conftest.py 'mark\.integration' app/tests | sort)
wx_steps=("bash scripts/ci_integration.sh migrations $wx_pg_root/data")
case "${WEATHER_CI_INTEGRATION_SHARD:-}" in
  '') ;;
  heavy) wx_files=("${wx_heavy[@]}"); wx_steps=() ;;
  rest) mapfile -t wx_files < <(printf '%s\n' "${wx_files[@]}" | grep -vxF "$(printf '%s\n' "${wx_heavy[@]}")") ;;
  *) echo "Unknown WEATHER_CI_INTEGRATION_SHARD: ${WEATHER_CI_INTEGRATION_SHARD}" >&2; exit 2 ;;
esac
mkdir "$wx_pg_root/queue"
for wx_number in 0 1 2; do
  wx_steps+=("bash scripts/ci_integration.sh tests $wx_pg_root/data $wx_number --queue $wx_pg_root/queue ${wx_files[*]}")
done
# 20 minutes for each; the job has 25 (ci.yml).
python3 scripts/side_by_side.py 20 "${wx_steps[@]}"
echo "PostgreSQL $wx_pg_ci / pgvector $wx_vector / Garage integration completed; disposable servers stopped"
