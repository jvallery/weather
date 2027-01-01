#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Import Tempest history from the verdify-platform database into weather-pg (#167).
#
#   IMPORT_SOURCE_NAMESPACE=... IMPORT_SOURCE_POD=... \
#     scripts/import_verdify_history.sh FIRST_MONTH LAST_MONTH   (YYYY-MM, inclusive)
#
# One batch per month, streamed in-cluster: a read-only COPY out of its database (owner role, read-only
# transaction), the tested transform in the weather app pod (weather.importer.verdify), and one
# transaction into weather-pg that inserts only rows before the first live report. Reruns insert
# nothing (on conflict over source, family and source time, a row only gains keys it lacks). Rows are station reports
# (family obs_st) and the Tempest's rapid-wind samples (rapid_wind). This machine only pipes the bytes; nothing is
# written to disk.
#
# A stream that breaks off looks like a normal end to whoever reads it. So the source database prints END after a
# COPY that succeeded, the transform passes END on only when it got it and has written every row, and the load
# refuses a batch without it: an interrupted month leaves no batch and no rows, and can simply be run again.
# Runbook: docs/operations/telemetry.md, "Imported history".
set -euo pipefail
CONTEXT=${KUBE_CONTEXT:-vallery}
PAUSE=${IMPORT_PAUSE_SECONDS:-20}
SOURCE_NAMESPACE=${IMPORT_SOURCE_NAMESPACE:?namespace of the source database}
SOURCE_POD=${IMPORT_SOURCE_POD:?pod of the source database}
first=${1:?first month YYYY-MM}
last=${2:?last month YYYY-MM}
[[ $first =~ ^[0-9]{4}-[0-9]{2}$ && $last =~ ^[0-9]{4}-[0-9]{2}$ ]] || { echo "months are YYYY-MM" >&2; exit 2; }

src() { kubectl --context "$CONTEXT" -n "$SOURCE_NAMESPACE" "$@"; }
dst() { kubectl --context "$CONTEXT" -n weather "$@"; }
app=$(dst get pods -l app.kubernetes.io/name=api -o name | head -1)
[ -n "$app" ] || app=$(dst get pods -o name | grep '^pod/api-' | head -1)
[ -n "$app" ] || { echo "weather app pod not found" >&2; exit 1; }
# The database that the application uses now: after a recovery the old cluster is still there.
host=$(dst exec "$app" -- python -c "from weather.db.connection import database_host; print(database_host())")
primary=$(dst get pods -l "cnpg.io/cluster=${host%-rw},cnpg.io/instanceRole=primary" -o name | head -1)
[ -n "$primary" ] || { echo "no primary of ${host%-rw} found" >&2; exit 1; }

next_month() { python3 -c "import sys; y, m = map(int, sys.argv[1].split('-')); print(f'{y + m // 12:04d}-{m % 12 + 1:02d}')" "$1"; }

END='end of export'
# Runs in the app pod. It holds back the last line, so a row that was cut off is never read as a reading.
transform="
import sys
from weather.importer import verdify

def export():
    last = None
    for line in sys.stdin:
        if last is not None:
            yield last
        last = line
    if last != '$END\n':
        sys.exit('the export broke off: nothing of this month is imported')

if verdify.main(export(), sys.stdout) == 0:
    print('$END,-infinity,{},0')
"

month=$first
while [[ $month < $(next_month "$last") ]]; do
  start="${month}-01T00:00:00Z"; end="$(next_month "$month")-01T00:00:00Z"
  # IMPORT_TABLE=weather_station exports public.weather_station instead of public.climate.
  query=$([ "${IMPORT_TABLE:-climate}" = weather_station ] && echo WEATHER_STATION_EXPORT_SQL || echo EXPORT_SQL)
  export_sql=$(dst exec "$app" -- python -c "from weather.importer.verdify import $query; print($query.format(start='$start', end='$end'))")
  batch=$(python3 -c "import uuid; print(uuid.uuid4())")
  # The load ends here, and the transaction with it, unless the transform confirmed the end of the export.
  end_sql="DO \$\$ BEGIN
      IF (SELECT count(*) FROM staging WHERE family='$END') <> 1 THEN
        RAISE EXCEPTION 'the export did not arrive whole: nothing of this month is imported';
      END IF;
      DELETE FROM staging WHERE family='$END';
    END \$\$"
  # Two statements: the batch row first (its cutoff is the first live report now), then the rows.
  batch_sql="INSERT INTO weather.import_batch(id,source,source_start,source_end,cutoff)
    VALUES ('$batch','verdify-platform','$start','$end',
            coalesce((SELECT min(source_ts) FROM weather.obs_st),'infinity'::timestamptz))"
  # A row that already exists gains only keys it lacks (no value is ever overwritten); a rerun of
  # an unchanged source inserts and merges nothing.
  load_sql="WITH c AS (SELECT cutoff FROM weather.import_batch WHERE id='$batch'),
    up AS (
      INSERT INTO weather.obs_import AS o(batch_id,source,family,source_ts,\"values\",cap_seconds)
      SELECT '$batch','verdify-platform',s.family,s.source_ts,s.\"values\",s.cap_seconds
      FROM staging s CROSS JOIN c WHERE s.source_ts < c.cutoff
      ON CONFLICT (source,family,source_ts) DO UPDATE SET \"values\" = EXCLUDED.\"values\" || o.\"values\"
        WHERE NOT o.\"values\" ?& ARRAY(SELECT jsonb_object_keys(EXCLUDED.\"values\"))
      RETURNING (xmax = 0) AS inserted)
    UPDATE weather.import_batch i SET
      source_rows=(SELECT count(*) FROM staging),
      inserted_rows=(SELECT count(*) FROM up WHERE inserted),
      overlap_rows=(SELECT count(*) FROM staging s CROSS JOIN c WHERE s.source_ts >= c.cutoff),
      duplicate_rows=(SELECT count(*) FROM staging s CROSS JOIN c WHERE s.source_ts < c.cutoff)
                     - (SELECT count(*) FROM up),
      finished_at=clock_timestamp(),state='complete'
    WHERE i.id='$batch'
    RETURNING i.source_start,i.source_rows,i.inserted_rows,
      (SELECT count(*) FROM up WHERE NOT inserted) AS merged_rows,i.overlap_rows,i.duplicate_rows"
  echo "== $month"
  src exec "$SOURCE_POD" -c postgres -- sh -c 'psql -U "${POSTGRES_USER:-postgres}" -d verdify -X -q -v ON_ERROR_STOP=1 -c "SET default_transaction_read_only = on" -At -c "$1" -c "$2"' sh "$export_sql" "SELECT '$END'" \
    | dst exec -i "$app" -- python -c "$transform" \
    | dst exec -i "$primary" -c postgres -- psql -d weather -X -q -v ON_ERROR_STOP=1 -1 \
        -c "CREATE TEMP TABLE staging (family varchar(16) NOT NULL, source_ts timestamptz NOT NULL, \"values\" jsonb NOT NULL, cap_seconds integer NOT NULL)" \
        -c "COPY staging FROM STDIN WITH (FORMAT csv)" \
        -c "$end_sql" \
        -c "$batch_sql" \
        -c "$load_sql"
  month=$(next_month "$month")
  [[ $month < $(next_month "$last") ]] && sleep "$PAUSE"
done
echo "done"
