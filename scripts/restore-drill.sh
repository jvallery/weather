#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# weather#33: the weather-pg restore drill from the B2 custody copy.
#   scripts/restore-drill.sh plan        print the rendered drill manifest (no cluster access)
#   scripts/restore-drill.sh run <id>    run one drill now, as a Job from the CronJob, inside
#                                        namespace weather, and print its receipt
# The drill itself is deploy/k8s/restore-drill/restore_drill.py; it runs only in the cluster,
# so the read-only keys are referenced in place and never leave namespace weather.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
kc=(kubectl --context "${KUBE_CONTEXT:-vallery}" --namespace weather)

fail() { echo "restore drill: $*" >&2; exit 1; }

# Bound the whole invocation as well as individual API calls (including logs).
kube() {
  local remaining=$((deadline - SECONDS))
  (( remaining > 0 )) || fail "total timeout reached; inspect job/$job before retrying"
  local budget="$request_timeout"
  (( budget <= remaining )) || budget="$remaining"
  timeout --signal=KILL "${budget}s" "${kc[@]}" --request-timeout="${budget}s" "$@"
}

case "${1:-}" in
  plan)
    exec python3 "$root/deploy/k8s/restore-drill/restore_drill.py" --plan ;;
  run)
    id="${2:?usage: restore-drill.sh run <id>}"
    [[ "$id" =~ ^[a-z0-9]([a-z0-9-]{0,22}[a-z0-9])?$ ]] || { echo "id: 1-24 character DNS slug" >&2; exit 2; }
    job="weather-pg-restore-drill-$id"
    total_timeout="${RESTORE_DRILL_TIMEOUT_SECONDS:-10800}"
    poll_interval="${RESTORE_DRILL_POLL_SECONDS:-10}"
    request_timeout="${RESTORE_DRILL_REQUEST_TIMEOUT_SECONDS:-30}"
    for value in "$total_timeout" "$poll_interval" "$request_timeout"; do
      [[ "$value" =~ ^[1-9][0-9]{0,7}$ ]] || fail "timeouts and poll interval must be positive integer seconds"
    done
    deadline=$((SECONDS + total_timeout))

    # CronJob jobTemplate labels live on the pod template, not the Job itself.
    # Include pending Jobs and failed attempts which have not reached a terminal condition.
    inventory="$(kube get jobs -o json)" || fail "cannot list drill Jobs: API unavailable or request timed out"
    active="$(python3 -c '
import json, sys
names = ("weather-pg-restore-drill", "weather-media-restore-drill")
for job in json.load(sys.stdin)["items"]:
    metadata = job["metadata"]
    name = metadata["name"]
    labels = {**metadata.get("labels", {}),
              **job.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {})}
    drill = (any(name == n or name.startswith(n + "-") for n in names)
             or any(ref.get("kind") == "CronJob" and ref.get("name") in names
                    for ref in metadata.get("ownerReferences", []))
             or labels.get("app.kubernetes.io/component") == "restore-drill"
             or labels.get("app.kubernetes.io/name") in names
             or labels.get("weather.vallery.net/restore-drill") == "media"
             or labels.get("weather.vallery.net/restore-drill-runner") == "weather-pg")
    status = job.get("status", {})
    terminal = any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
                   for c in status.get("conditions", []))
    if drill and (not terminal or status.get("active", 0)):
        print(name)
' <<< "$inventory")" || fail "cannot interpret drill Job inventory"
    [[ -z "$active" ]] || fail "another database or media drill is active: $active"

    copy="$(kube get clusters.postgresql.cnpg.io weather-pg-restore-drill-copy --ignore-not-found -o name)" \
      || fail "cannot check database drill copy: API unavailable or request timed out"
    [[ -z "$copy" ]] || fail "database drill copy weather-pg-restore-drill-copy already exists; inspect it before retrying"

    kube create job "$job" --from=cronjob/weather-pg-restore-drill \
      || fail "could not confirm creation of job/$job; inspect it before retrying"
    # A restore takes about 20 minutes; the Job and this caller both have a 3 h deadline.
    while :; do
      status="$(kube get "job/$job" --ignore-not-found -o json)" \
        || fail "cannot read job/$job: API unavailable or request timed out"
      [[ -n "$status" ]] || fail "job/$job is gone before its result could be read"
      state="$(python3 -c '
import json, sys
conditions = json.load(sys.stdin).get("status", {}).get("conditions", [])
terminal = {c.get("type") for c in conditions if c.get("status") == "True"}
print("failed" if "Failed" in terminal else "complete" if "Complete" in terminal else "running")
' <<< "$status")" || fail "cannot interpret status of job/$job"
      [[ "$state" == running ]] || break
      remaining=$((deadline - SECONDS))
      (( remaining > 0 )) || fail "total timeout reached waiting for job/$job; inspect it before retrying"
      pause="$poll_interval"
      (( pause <= remaining )) || pause="$remaining"
      sleep "$pause"
    done
    log="$(kube logs "job/$job" -c drill --pod-running-timeout="${request_timeout}s")" \
      || fail "cannot read receipt from job/$job: Job gone, API unavailable or request timed out"
    grep '^weather_pg_restore_drill_receipt ' <<< "$log" \
      || fail "no receipt in job/$job logs (Job $state)"
    [[ "$state" == complete ]] || fail "job/$job failed" ;;
  *)
    echo "usage: restore-drill.sh plan | run <id>" >&2; exit 2 ;;
esac
