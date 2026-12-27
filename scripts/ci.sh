#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
set -euo pipefail
cd "$(dirname "$0")/.."
export UV_PYTHON_DOWNLOADS=never
# In CI a mode fetches the pinned tools that it uses; anywhere else they have to be installed.
fetch() { [[ "${WEATHER_CI_IN_CLUSTER:-}" != "1" ]] || python3 scripts/bootstrap_ci.py "$@"; }
# lint, typecheck and supply-chain only collect their commands. They run side by side at the end,
# so one run shows everything that fails.
checks=()
run_checks() { # the minutes that a command may take: fewer than its job has in ci.yml
  local code=0
  if (( ${#checks[@]} )); then python3 scripts/side_by_side.py "$1" "${checks[@]}" || code=$?; fi
  checks=()
  return "$code"
}
if (( $# == 0 )); then set -- all; fi
while (( $# )); do
  mode="$1"; shift
  case "$mode" in
    lint)
      pnpm --dir web install --frozen-lockfile --ignore-scripts
      pnpm --dir web/contract-tools install --frozen-lockfile --ignore-scripts
      checks+=(
        'uv lock --check'
        'uv export --frozen --no-dev --no-emit-project --no-header --no-annotate --quiet | cmp requirements.lock -'
        'uv run --frozen ruff check app scripts deploy/k8s/restore-drill/restore_drill.py deploy/acceptance/restore/media-drill/driver.py'
        'uv run --frozen python scripts/lint_repository.py'
        'uv run --frozen python scripts/check_web_assets.py'
        'cd web && pnpm lint'
        # Fails when a Pydantic change lacks regenerated OpenAPI/TypeScript.
        'uv run --frozen python scripts/generate_api_contracts.py'
      )
      ;;
    contracts)
      pnpm --dir web/contract-tools install --frozen-lockfile --ignore-scripts
      if [[ "${1:-}" == "--write" ]]; then
        shift; uv run --frozen python scripts/generate_api_contracts.py --write
      else
        uv run --frozen python scripts/generate_api_contracts.py
      fi
      ;;
    typecheck)
      checks+=('uv run --frozen mypy' 'cd web && pnpm typecheck')
      ;;
    unit)
      run_checks 12
      fetch gitleaks
      # The DOM/route tests have wall-clock deadlines. Do not make them compete
      # with three CPU-heavy pytest processes. Both waves still run on failure;
      # their combined bounds leave setup time within the 25-minute CI job.
      # scripts/web-browser.sh says what the option for Node does.
      result=0
      checks=('cd web && NODE_OPTIONS=--max-semi-space-size=1 pnpm test')
      run_checks 3 || result=$?
      # Several processes share the files that take the longest (--queue), and one runs all others.
      # Each writes the coverage of its tests; the limit is for all of them together.
      shared="$(mktemp -d)"
      mkdir "$shared/queue"
      slow=(app/tests/test_keogram.py app/tests/test_pipeline.py app/tests/test_preview.py app/tests/test_cleanup.py)
      pytest="uv run --frozen pytest -m 'not integration' --cov=weather.timemodel --cov-report="
      checks=("COVERAGE_FILE=$shared/unit.0 $pytest ${slow[*]/#/--ignore=}")
      for number in 1 2; do
        checks+=("COVERAGE_FILE=$shared/unit.$number $pytest --queue $shared/queue ${slow[*]}")
      done
      checks+=('node --test scripts/retain-web-assets.test.mjs')
      run_checks 20 || result=$?
      COVERAGE_FILE="$shared/unit" uv run --frozen coverage combine --quiet
      COVERAGE_FILE="$shared/unit" uv run --frozen coverage report --show-missing --fail-under=95 || result=$?
      rm -rf "$shared"
      (( result == 0 )) || exit "$result"
      ;;
    unit-manifests)
      # A pull request whose code paths did not change (ci.yml, path classes): only
      # the unit test files that read deploy/; with none found, the whole unit suite.
      mapfile -t manifest_tests < <(grep -rlF --include='test_*.py' deploy app/tests | sort)
      if (( ${#manifest_tests[@]} )); then
        uv run --frozen pytest -m 'not integration' "${manifest_tests[@]}"
      else
        set -- unit "$@"
      fi
      ;;
    integration)
      [[ "${WEATHER_CI_IN_CLUSTER:-}" == "1" ]] || { echo 'Integration requires in-cluster CI' >&2; exit 2; }
      bash scripts/ci_integration.sh
      ;;
    browser)
      [[ "${WEATHER_CI_IN_CLUSTER:-}" == "1" ]] || { echo 'Browser checks require in-cluster CI' >&2; exit 2; }
      bash scripts/web-browser.sh
      ;;
    supply-chain)
      fetch gitleaks
      checks+=('gitleaks dir --redact --no-banner --config .gitleaks.toml .')
      # The jobs use uv and Node of the image, and none uses syft. So a change of the addresses and checksums, and the
      # nightly run, which has no commit to compare with, fetch all tools here once.
      if [[ "${WEATHER_CI_IN_CLUSTER:-}" == 1 ]] && ! git diff --quiet HEAD^ -- scripts/bootstrap_ci.py 2>/dev/null; then
        checks+=("WEATHER_CI_TOOLS=$(mktemp -d) python3 scripts/bootstrap_ci.py uv node gitleaks syft garage")
      fi
      if [[ "${1:-}" == "--license-manifest" ]]; then
        shift; fixture="$1"; shift
        checks+=("uv run --frozen python scripts/license_inventory.py --manifest $(printf '%q' "$fixture")")
      else
        checks+=('uv run --frozen python scripts/license_inventory.py')
      fi
      if [[ "${1:-}" == "--image" ]]; then
        [[ "${WEATHER_CI_IN_CLUSTER:-}" == "1" ]] || { echo 'Image SBOM requires in-cluster CI' >&2; exit 2; }
        shift; image="$1"; shift
        fetch syft
        mkdir -p artifacts
        image_name="${image##*/}"
        image_name="${image_name%%[@:]*}"
        [[ "$image_name" =~ ^[A-Za-z0-9._-]+$ ]] || exit 2
        image_name="${image_name#weather-}"
        syft "registry:$image" -o "cyclonedx-json=artifacts/sbom-$image_name.json"
        sha256sum "artifacts/sbom-$image_name.json" > "artifacts/sbom-$image_name.json.sha256"
      fi
      ;;
    all)
      scripts/ci.sh lint typecheck unit integration supply-chain
      ;;
    *) echo "Unknown CI mode: $mode" >&2; exit 2 ;;
  esac
done
run_checks 12
