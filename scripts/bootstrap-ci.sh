#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
[[ "${WEATHER_CI_IN_CLUSTER:-}" == "1" ]] || { echo 'Bootstrap requires in-cluster CI' >&2; exit 2; }
cd "$(dirname "$0")/.."
export WEATHER_CI_TOOLS="${WEATHER_CI_TOOLS:-/tmp/weather-ci-tools}"
pnpm_version=12.15.0
# The CI image has uv, Node and pnpm. Fetch one only while the image has another version than the address in
# bootstrap_ci.py or the line above, as in a pull request that raises it. The npm that installs another pnpm comes
# with the Node archive; the image has none.
named() { grep -qF "$1" scripts/bootstrap_ci.py; }
has_pnpm() { [[ "$(pnpm --version 2>/dev/null)" == "$pnpm_version" ]]; }
missing=()
named "/uv-$(uv --version 2>/dev/null | cut -d' ' -f2)-py3-" || missing+=(uv)
{ named "/node-$(node --version 2>/dev/null)-linux-x64.tar" && has_pnpm; } || missing+=(node)
if (( ${#missing[@]} )); then python3 scripts/bootstrap_ci.py "${missing[@]}"; fi
export PATH="$WEATHER_CI_TOOLS/bin:$WEATHER_CI_TOOLS:$WEATHER_CI_TOOLS/nodejs/bin:$PATH"
has_pnpm || npm install --global --prefix "$WEATHER_CI_TOOLS" "pnpm@$pnpm_version" --ignore-scripts --no-audit --no-fund
echo "CI toolchain: Node $(node --version), pnpm $(pnpm --version)"
# Keep the uv environment out of the checkout so the gitleaks scan of `.` needs no path
# exception (weather#336). For the same reason mypy and ruff write no cache; nothing reads it again.
export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-${RUNNER_TEMP:-/tmp}/weather-ci-venv}"
export MYPY_CACHE_DIR=/dev/null RUFF_NO_CACHE=true
if [[ "${UV_PYTHON:-}" == /usr/local/bin/python3 ]]; then
  [[ "$("$UV_PYTHON" -c 'import platform; print(platform.python_version())')" == 3.14.9 ]] || {
    echo 'Preinstalled CI Python must be exactly 3.14.9' >&2
    exit 2
  }
else
  export UV_PYTHON_INSTALL_DIR="$WEATHER_CI_TOOLS/python"
  uv python install 3.14.9
fi
# The browser checks run no Python.
[[ " $* " == *" browser "* ]] || uv sync --frozen
exec "$@"
