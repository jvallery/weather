#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
[[ "${WEATHER_CI_IN_CLUSTER:-}" == 1 && "$(uname -s)" == Linux ]] || { echo 'Browser qualification requires approved in-cluster CI' >&2; exit 2; }
cd "$(dirname "$0")/.."
pnpm --dir web install --frozen-lockfile --ignore-scripts
bash scripts/bootstrap-browser.sh
(cd web && pnpm build)
node scripts/check-web-build.mjs
result=0
# WEATHER_BROWSER_PROJECT runs one engine (CI runs the three engines as parallel jobs).
project_args=()
if [[ -n "${WEATHER_BROWSER_PROJECT:-}" ]]; then
  [[ "$WEATHER_BROWSER_PROJECT" =~ ^(chromium|webkit|firefox)$ ]] || { echo "Unknown browser project: $WEATHER_BROWSER_PROJECT" >&2; exit 2; }
  project_args=(--project "$WEATHER_BROWSER_PROJECT")
fi
if [[ "$WEATHER_BROWSER_PROJECT" == webkit ]]; then
  (cd web && NODE_OPTIONS=--max-semi-space-size=1 pnpm test:browser --project webkit --workers 1 --grep 'event bookmarks seek|keogram bins:|link survives|same UTC interval')
fi
# Several tests run at a time, each with Node processes of its own. Node lets garbage grow far in the space for new
# objects; with a small one a test process needs half of the memory for the same work.
(cd web && NODE_OPTIONS=--max-semi-space-size=1 pnpm test:browser "${project_args[@]}") || result=$?
node scripts/web-browser-report.mjs "$result" || result=1
exit "$result"
