#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Temporary qualification: removed before merge.
set -euo pipefail
engine="$2"
pnpm --dir web install --frozen-lockfile --ignore-scripts
bash scripts/bootstrap-browser.sh
cd web
export NODE_OPTIONS=--max-semi-space-size=1
saved=$(mktemp)
cp e2e/search.spec.ts "$saved"
trap 'cp "$saved" e2e/search.spec.ts; rm -f "$saved"' EXIT
pnpm build

# Reproduce a legal slow-runner schedule in the original test: its first request
# finishes before the next submit. No production source or timeout is changed.
git show 48361f4:web/e2e/search.spec.ts > e2e/search.spec.ts
python3 - <<'PY'
from pathlib import Path
p = Path('e2e/search.spec.ts')
s = p.read_text()
s = s.replace('  const aborted = page.waitForEvent', '  const finished = page.waitForEvent("requestfinished", (request) => isSearch(request) && request.postDataJSON().query === "slow rain");\n  const aborted = page.waitForEvent')
s = s.replace('record("submit", "slow rain"); await submit(page);', 'record("submit", "slow rain"); await submit(page); await finished;')
p.write_text(s)
PY
status=0
pnpm test:browser --project "$engine" --grep 'rapid changes abort' --workers 1 || status=$?
test "$status" = 1
node --input-type=module - <<'JS'
import fs from 'node:fs';
const report = JSON.parse(fs.readFileSync('../artifacts/playwright-results.json'));
if (report.stats.unexpected !== 1 || report.stats.expected !== 0 || !JSON.stringify(report.suites).includes('page.waitForEvent: Test timeout')) process.exit(1);
console.log('BASELINE: reproduced timeout waiting for abort after first slow request finished');
JS

cp "$saved" e2e/search.spec.ts
pnpm test:browser --project "$engine" --grep 'rapid changes abort' --repeat-each 20 --workers 1
echo "QUALIFIED: 20 consecutive passes for $engine"

# Mutate cleanup only; the deadline and stale-result guard remain intact.
python3 - <<'PY'
from pathlib import Path
p = Path('app/routes/search.tsx')
s = p.read_text()
old = 'return () => { current = false; controller.abort(); clearTimeout(timer); };'
assert s.count(old) == 1
p.write_text(s.replace(old, 'return () => { current = false; clearTimeout(timer); };'))
PY
pnpm build
status=0
pnpm test:browser --project "$engine" --grep 'rapid changes abort' --workers 1 || status=$?
test "$status" = 1
node --input-type=module - <<'JS'
import fs from 'node:fs';
const report = JSON.parse(fs.readFileSync('../artifacts/playwright-results.json'));
if (report.stats.unexpected !== 1 || report.stats.expected !== 0 || !JSON.stringify(report.suites).includes('failed.includes')) process.exit(1);
console.log('MUTATION: removing cleanup abort fails the request cancellation assertion');
JS
