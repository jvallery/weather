#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Render deploy/k8s with a pinned kustomize (same check as the native "manifests" step).
set -euo pipefail
cd "$(dirname "$0")/.."
export UV_PYTHON="$(command -v python3)"
version=v5.7.1
sha=ea375e7372f9aa029129d4b2d16c66b7750b7f1213c4f66f910d981c895818d8
tools="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/weather-kustomize-${version}"
if [[ ! -x "$tools/kustomize" ]]; then
  mkdir -p "$tools"
  curl -fsSL --retry 3 -o "$tools/k.tgz" \
    "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2F${version}/kustomize_${version}_linux_amd64.tar.gz"
  echo "${sha}  $tools/k.tgz" | sha256sum -c - >/dev/null
  tar -xzf "$tools/k.tgz" -C "$tools" kustomize
fi
rendered="$("$tools/kustomize" build deploy/k8s)"
echo "deploy/k8s renders"
# Every pod deploy/k8s renders, plus one run of each Job and CronJob and the largest
# RollingUpdate surge, fits the namespace ResourceQuota in deploy/k8s/guardrails.yaml, so a
# request or replica change that the quota would refuse fails here, not after the merge.
# quota-fit.py ships in the estate-ci runner; a workstation without it skips the check.
quota_fit="${ESTATE_CI:-/opt/estate-ci}/quota-fit.py"
if [[ -f "$quota_fit" ]]; then
  # The CI image has uv but no PyYAML in its python3 (see project-fit below). --root (not the
  # render above) lets the N-1 step compare with the base commit's render, not running pods.
  if [[ "${GITHUB_EVENT_NAME:-}" == pull_request ]]; then
    uv run --no-project --with pyyaml==6.0.3 python ci/check-previous.py
  fi
  PATH="$tools:$PATH" uv run --no-project --with pyyaml==6.0.3 python "$quota_fit" check --root deploy/k8s
elif [[ -d "${ESTATE_CI:-/opt/estate-ci}" ]]; then
  echo "quota-fit.py not found in the estate-ci runner scripts" >&2; exit 1
else
  echo "quota-fit skipped: $quota_fit does not exist"
fi
# weather#223: every pipeline WEATHER_IMAGE_DIGEST equals the weather-app digest pin.
pin="$(awk '/^- name: weather-app$/{f=1;next} f&&/digest:/{print $2;exit}' deploy/k8s/kustomization.yaml)"
[[ "$pin" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "weather-app digest pin not found" >&2; exit 1; }
values="$(grep -A1 -- '- name: WEATHER_IMAGE_DIGEST' <<<"$rendered" | awk '/value:/{print $2}')"
[[ "$(wc -l <<<"$values" | tr -d ' ')" == 3 && "$(sort -u <<<"$values")" == "$pin" ]] \
  || { echo "WEATHER_IMAGE_DIGEST differs from the weather-app pin ${pin}: ${values//$'\n'/ }" >&2; exit 1; }
echo "pipeline WEATHER_IMAGE_DIGEST x3 == weather-app pin ${pin:0:19}"
# Every kind deploy/k8s renders is one the Argo CD project of this repository permits, so a new
# kind fails here rather than in the sync after the merge. project-fit.py ships in the estate-ci
# runner; a workstation without it skips the check.
project_fit="${ESTATE_CI:-/opt/estate-ci}/project-fit.py"
if [[ -f "$project_fit" ]]; then
  # The CI image (manifests runs in it) has uv but no PyYAML in its python3; uv runs the script
  # with the pinned PyYAML of pyproject.toml, outside the project environment.
  PATH="$tools:$PATH" uv run --no-project --with pyyaml==6.0.3 python "$project_fit" check --repo jvallery/weather --quiet
elif [[ -d "${ESTATE_CI:-/opt/estate-ci}" ]]; then
  echo "project-fit.py not found in the estate-ci runner scripts" >&2; exit 1
else
  echo "project-fit skipped: $project_fit does not exist"
fi
