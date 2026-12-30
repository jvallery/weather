#!/bin/bash
# SPDX-License-Identifier: MIT
# weather#77 media drill: catalog copy. Restores the newest base backup of weather-pg from the B2
# custody copy of its archive (the source the weather-pg drill reads, reader
# weather-custody-restore-reader referenced in place), replays the archived WAL there, promotes,
# then prepares the copy for the drill: pod-generated role passwords, TLS, and every media row
# outside the drill day marked unavailable so reconcile-objects checks only that day. Picks the
# drill day (DRILL_LAG_DAYS before today in America/Denver, or DRILL_DAY when set) and hands it,
# the RPO candidates and its own record to the driver in /work. Production is never contacted.
set -Eeuo pipefail
umask 077
export PGDATA=/pgdata/data PGHOST=/pgdata/run PGPORT=5432 PGUSER=postgres
mkdir -p "$PGHOST"
src=s3://object-custody-vallery/object-custody/weather-pg-archive/cnpg; ep="--endpoint-url https://s3.us-west-000.backblazeb2.com"
start=$(date -u +%s)
# On a failure, print why: PostgreSQL logs to a file that goes with the pod. Never a password line.
trap 'rc=$?; [ "$rc" = 0 ] || [ ! -s /pgdata/recovery.log ] || { echo "[catalog] failed ($rc); PostgreSQL log:"; grep -vi password /pgdata/recovery.log | tail -n 60; }' EXIT
day="${DRILL_DAY:-$(TZ=America/Denver date -d "-${DRILL_LAG_DAYS:?} days" +%F)}"
[[ "$day" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]
barman-cloud-backup-list $ep --format json "$src" weather-pg > /pgdata/backups.json
base=$(python3 -c 'import json;b=[x for x in json.load(open("/pgdata/backups.json"))["backups_list"] if x.get("status","DONE")=="DONE"];print(sorted(x["backup_id"] for x in b)[-1])')
echo "[catalog] restoring base $base"
barman-cloud-restore $ep "$src" weather-pg "$base" "$PGDATA"
chmod 0700 "$PGDATA"
# Restored config files can arrive read-only; the drill owns this copy.
chmod u+w "$PGDATA"/postgresql.conf "$PGDATA"/postgresql.auto.conf "$PGDATA"/pg_hba.conf 2>/dev/null || true
sed -i -E 's/^(include|include_if_exists|include_dir)/#&/' "$PGDATA/postgresql.conf" || true
cat >> "$PGDATA/postgresql.auto.conf" <<CONF
restore_command = 'barman-cloud-wal-restore $ep $src weather-pg %f %p'
recovery_target_action = 'promote'
archive_mode = 'off'
hot_standby = 'off'
listen_addresses = ''
unix_socket_directories = '$PGHOST'
CONF
printf 'local all all trust\n' > "$PGDATA/pg_hba.conf"
touch "$PGDATA/recovery.signal"
pg_ctl -D "$PGDATA" -w -t 3000 start -l /pgdata/recovery.log >/dev/null
# hot_standby is off, so connections open only once replay ends and the copy promotes.
for _ in $(seq 1 1500); do
  [ "$(psql -d postgres -Atc 'select pg_is_in_recovery()' 2>/dev/null)" = f ] && break
  sleep 2
done
test "$(psql -d postgres -Atc 'select pg_is_in_recovery()')" = f
replay=$(psql -d postgres -Atc "select coalesce(extract(epoch from pg_last_xact_replay_timestamp())::bigint,0)")
q() { psql -d weather -v ON_ERROR_STOP=1 -Atc "$1"; }
for role in weather_api weather_worker weather_editor; do
  psql -d postgres -v ON_ERROR_STOP=1 -q -c "ALTER ROLE $role PASSWORD '$(cat /keys/db-$role/password)'"
done
# RPO candidates, before the day scoping below (it changes state only): the newest 40 rows plus
# the newest row of every hour for 21 days in each bucket, newest first. Custody trails the
# catalog by more than 40 objects, so the hourly series is what locates the custody frontier of
# each bucket (resolution 1 h). next_created_epoch is the bucket's next row after a candidate:
# the oldest object that can be missing when custody ends at that candidate, however long the
# bucket was quiet in between.
q "SELECT coalesce(json_agg(t ORDER BY created_epoch DESC), '[]') FROM (
  WITH a AS (SELECT bucket, object_key, created_at, lead(created_at) OVER
             (PARTITION BY bucket ORDER BY created_at, object_key) AS next_at FROM weather.media_asset)
  SELECT bucket, object_key, extract(epoch FROM created_at)::bigint AS created_epoch,
         extract(epoch FROM next_at)::bigint AS next_created_epoch
  FROM (SELECT * FROM a ORDER BY created_at DESC, object_key DESC LIMIT 40) n
  UNION SELECT bucket, object_key, extract(epoch FROM created_at)::bigint,
         extract(epoch FROM next_at)::bigint
  FROM (SELECT DISTINCT ON (bucket, date_trunc('hour', created_at)) *
        FROM a WHERE created_at > now() - interval '21 days'
        ORDER BY bucket, date_trunc('hour', created_at) DESC, created_at DESC, object_key DESC) h) t" > /work/rpo-candidates.json
inday="(created_at AT TIME ZONE 'America/Denver')::date = DATE '$day'"
scoped=$(q "WITH u AS (UPDATE weather.media_asset SET state='unavailable' WHERE state='available' AND NOT ($inday) RETURNING 1) SELECT count(*) FROM u")
dayrows=$(q "SELECT count(*) FROM weather.media_asset WHERE state='available' AND $inday")
pg_ctl -D "$PGDATA" -m fast -w stop >/dev/null
cat >> "$PGDATA/postgresql.auto.conf" <<CONF
listen_addresses = '127.0.0.1'
port = 5432
ssl = on
ssl_cert_file = '/keys/tls/server.crt'
ssl_key_file = '/keys/pgkey/server.key'
CONF
printf 'local all all trust\nhostssl weather all 127.0.0.1/32 scram-sha-256\n' > "$PGDATA/pg_hba.conf"
printf '{"event":"weather_drill_catalog","base":"%s","replay_epoch":%s,"start_epoch":%s,"end_epoch":%s,"day":"%s","day_rows_available":%s,"rows_scoped_out":%s}\n' \
  "$base" "$replay" "$start" "$(date -u +%s)" "$day" "$dayrows" "$scoped" | tee /work/catalog.json
printf '%s\n' "$day" > /work/drill-day
# The driver runs as another user; these three files hold metadata only.
chmod 0644 /work/catalog.json /work/drill-day /work/rpo-candidates.json
