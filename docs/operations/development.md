# Development and checks

Toolchains: CPython 3.14.11, uv 0.13.5, Node 24.24.0, pnpm 12.15.0, gitleaks 8.30.1, Syft 1.55.0 (image SBOMs only).
Install these versions. Run `uv sync --frozen`, then
`cd web && pnpm install --frozen-lockfile --ignore-scripts`.
The three Node packages set `engineStrict: true` and `strictPeerDependencies: true` in their own
`pnpm-workspace.yaml`; pnpm 12 does not read these settings from `.npmrc`. An install under a different
Node release fails with `ERR_PNPM_UNSUPPORTED_ENGINE`. Keep these files in the Docker install layers too.

Locally, run only `scripts/ci.sh lint typecheck unit` and the image-free supply-chain scan.
`integration`, `all`, image builds, SBOM generation and browser suites run only on the
self-hosted runners through `.github/workflows/`, which set `WEATHER_CI_IN_CLUSTER=1`.
The CI entrypoint is `WEATHER_CI_IN_CLUSTER=1 bash scripts/bootstrap-ci.sh bash scripts/ci.sh all`;
it takes uv, Node, pnpm and Python from the CI image. Each mode fetches the other tools that it needs,
checksum-verified, into disposable `/tmp` storage. To raise a tool, change its address and checksum in
`scripts/bootstrap_ci.py`, or `pnpm_version` in `scripts/bootstrap-ci.sh`: the checks fetch that version until the
image has it. Python follows `.python-version`. Update the archive and checksum in
`scripts/install-ci-python.sh` with that file. Both the toolbox build and jobs on an older toolbox
use that installer. Bootstrap verifies the actual uv interpreter before running Python tests.
Ruff and strict mypy include both the database and media restore drivers.

Checks that do not need each other run side by side (`scripts/side_by_side.py`): each prints its output in one
piece when it ends, all run to their end, and the last lines name those that failed. In CI, one that hangs is
stopped before its job runs out of time.

### Secret scans

The `supply-chain` stage runs both `gitleaks dir --redact` on the working tree and
`gitleaks git --redact` on commit patches. The application-checks job fetches full history
(`fetch-depth: 0`). On a pull request, the checked-out test merge must match the event SHA
and have exactly two parents. The range is its first parent (tested base), exclusive,
through its second parent (tested branch), inclusive: `HEAD^1..HEAD^2`. All commits unique
to the branch are scanned, including changes removed by a later commit. Merge commits
are compared to their first parent; the directory scan also covers the final test merge.
The log prints the range and commit count. Missing or empty ranges, shallow checkouts,
unexpected pull-request context and scanner errors fail the check. Both scanners run
at error log level, and any diagnostic fails even if gitleaks exits zero (as it can
when Git cannot read a historical object).

Nightly runs on `main`, manual runs and local runs scan the current commit's patch
(`--max-count=1`, including merge changes against the first parent) and the working tree.
They do not repeat the historical baseline audit. For a separate full-history audit,
fetch all branches, tags and pull-request refs, then use `gitleaks git --redact
--log-opts='--all --full-history --diff-merges=first-parent'`. Keep its redacted report
in a private file with mode `0600`, review findings privately, and delete it afterwards.
An exception must match an exact false positive in `.gitleaks.toml`, never a whole path.

The `unit` mode runs the web unit tests first, with a three-minute command bound,
then the three Python workers and the asset-retention tests with a twenty-minute
bound (each may also use the supervisor's 30-second termination grace). This
keeps the DOM and route tests' wall-clock deadlines from competing
with the CPU-heavy Python tests. Both phases run even when the first fails, and
either phase or the combined coverage check can fail the job. Test timeouts and
the history request replay snapshot are unchanged. When investigating timing,
compare the same tests with and without bounded CPU contention; a successful
retry alone does not identify the cause.

The Python production requirements are generated from the lock with
`uv export --frozen --no-dev --no-emit-project --no-header --no-annotate --quiet > requirements.lock`.
After changing locks, review upstream metadata and run
`uv run python scripts/license_inventory.py --update`, which writes that export and the license inventory.
When an input of the web image differs from `main`, it also sets `previous` in `Dockerfile.web` to the web image that
`origin/main` deploys ([why](web.md)), so fetch first. Other changes leave that file alone: editing it starts a web build.
Lock with the uv version that CI uses (`scripts/bootstrap_ci.py`): another version can rewrite metadata of
unrelated packages. The `constraints` in `renovate.json` repeat that version and the one in `.python-version`; move them together.
The update bot proposes only security updates for Python packages, the ones that are only in `uv.lock`
included, and its branch renews `uv.lock`, `requirements.lock` and the inventory; a web update also renews `previous`.
The inventory includes every package version
in the uv and pnpm locks, including optional platform packages and package-manager dependencies.
`--manifest path.json` checks a synthetic license fixture without changing the inventory.
MPL-2.0 is allowed for build/check dependencies (pathspec and tooling); no MPL source is imported into
Weather. CC-BY-4.0 metadata remains attributed in the inventory. Binary OS/media licenses are covered
by image SBOMs and the FFmpeg distribution notes.

The API runs with `python -m weather.cli api`, HTTP on 8000 and metrics on 9000.
`PORT` and `METRICS_PORT` override these. `/healthz`, `/api/healthz` and `/readyz` are the health
checks. Metrics are isolated on their own listener and are never routed publicly.
The web image starts `node server.mjs`, HTTP on 3000 and metrics on 9000.
Both images run UID/GID 10001, need no service-account token, and support a read-only root filesystem.
Runtime assets and React scripts are served locally; no CDN or remote font is configured.

The Python and Node bases are digest-preserving mirrors listed in `mirrors.txt` (weather#223):
`build.yml` copies each upstream digest into `registry.vallery.net/jvallery/weather-python-base` and
`weather-node-base` with crane before any image build, so the `FROM` digests in `Dockerfile.app`,
`Dockerfile.web` and `Dockerfile.ci` equal the upstream digests. To move a base, change its
`mirrors.txt` line and the matching `FROM` lines in one PR, after the mirror line has merged once.

In `web/`, one TypeScript, 6.0.3, serves both `tsc --noEmit` (the typecheck) and ESLint's typescript-eslint,
whose supported range stops below 6.1; move to TypeScript 7 when typescript-eslint supports it.
The contract generator in `web/contract-tools/` has its own, 5.9.3: `openapi-typescript` 7 accepts only
TypeScript 5, so a rule in `renovate.json` holds it below 6 until a release accepts a newer one.

`mypy-extensions` 1.1.0 omits license metadata. Its distributed wheel LICENSE was reviewed as MIT;
SHA-256 of that LICENSE: `a50450da1d53cd777b80ced77c58ff96abe0ccd879706bd142c3ec20e245f0b4`.
The inventory generator has an exact name/version exception for this reviewed release.

The isolated Hatchling build backend and its complete dependency closure are pinned with uv build constraints
and included in the development lock and license inventory. Production requirements exclude build-only tools.

`hatchling` 1.29.0 also omits upstream metadata. Its wheel LICENSE.txt was reviewed as MIT;
SHA-256: `7f143a8127ad4873862d70854b5bd2abd0085aa73e64fd2b08704a3b9f5c07fc`.
The inventory generator restricts this exception to that exact release.

The image scan writes `artifacts/sbom-app.json` or `artifacts/sbom-web.json` and its SHA-256 sidecar.
The SBOM stays with that GitHub Actions run's artifacts; there is no separate scan workflow.
