#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
service=$1
shift
if [ "$service" = app ]; then
  test -r /var/run/weather-api-cursor/CURSOR_HMAC_KEY || { echo "Missing API fixture"; exit 1; }
  export WEATHER_CI_IN_CLUSTER=1 WEATHER_PUBLIC_ORIGIN=https://weather.invalid
  export WEATHER_CI_DATABASE_URL=postgresql+asyncpg://localhost:1/weather
  probe() {
    python -c 'import json, urllib.request
with urllib.request.urlopen("http://localhost:8000/healthz", timeout=2) as r:
    raise SystemExit(json.load(r) != {"status": "ok", "service": "weather-api"})'
  }
else
  probe() {
    node --input-type=module -e '
      const r = await fetch("http://localhost:3000/healthz", { signal: AbortSignal.timeout(2000) });
      const body = await r.json();
      if (!r.ok || body.status !== "ok" || body.service !== "weather-web") process.exit(1);'
  }
fi
# Emit only exception classes and Python frame names on early exit.
errors=$(mktemp)
"$@" >/dev/null 2>"$errors" &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" || true; rm -f "$errors"' EXIT
# The API allows 60 seconds for its first connection before serving liveness offline.
for attempt in $(seq 1 90); do
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "$service exited before /healthz" >&2
    sed -nE 's/^([A-Za-z_.]+Error):.*/\1/p; s/^  File .+, in ([A-Za-z_]+)$/in \1/p' "$errors"
    exit 1
  fi
  if probe 2>/dev/null && kill -0 "$pid" 2>/dev/null; then
    echo "$service /healthz OK"
    exit 0
  fi
  sleep 1
done
echo "$service /healthz timed out" >&2
exit 1
