#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Aggregate CI gate: each argument is name=result (a GitHub Actions needs.<job>.result).
# Fails unless every listed shard job finished "success" (skipped/failure/cancelled fail).
# "not-impacted" also passes: ci.yml passes it, instead of the result, for a shard
# that the change's path classes skip (only on an explicit code == 'false').
set -euo pipefail
(( $# )) || { echo 'no shard results given' >&2; exit 2; }
failed=0
for pair in "$@"; do
  echo "$pair"
  if [[ "${pair#*=}" != success && "${pair#*=}" != not-impacted ]]; then
    echo "::error::CI shard ${pair%%=*} finished ${pair#*=}"
    failed=1
  fi
done
exit "$failed"
