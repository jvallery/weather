# Weather

Source for **[weather.vallery.net](https://weather.vallery.net)**: a public, observational weather archive built from three fixed cameras and one Tempest weather station. It archives station packets the receiver admits to its spool, turns camera snapshots into daily timelapses and keograms, and publishes both on one site. MIT licensed.

The service is live, runs on Kubernetes and is deployed from `main`. There are no versioned releases: what is pinned on `main` is what runs.

**Contents:** [Purpose and boundaries](#purpose-and-boundaries) · [Architecture](#architecture) · [Repository map](#repository-map) · [Set up and develop](#set-up-and-develop) · [Configuration](#configuration) · [Use the API](#use-the-api) · [Tests and CI](#tests-and-ci) · [Deploy, verify, roll back](#deploy-verify-roll-back) · [Monitoring and troubleshooting](#monitoring-and-troubleshooting) · [Data, backup and recovery](#data-backup-and-recovery) · [Privacy](#privacy) · [Ownership and contributing](#ownership-and-contributing)

## Purpose and boundaries

What visitors get:

- **Timelapses.** A daytime and an overnight video per camera (`skycam_east`, `skycam_west`, `frontyard_1`), split at civil twilight. The two halves of a cycle share exactly 7,200 frames at 60 fps, so a camera has at most 120 seconds per cycle. Each video has a native download, web and mobile renditions, and posters taken from real frames.
- **Keograms.** One image per segment that shows the sky over time.
- **Hourly stills.** One private native original per camera and local hour, kept 5 years, with sanitized public copies for comparison.
- **Previews.** A recent view of each camera, refreshed about once a minute and never less than ten minutes old.
- **Telemetry.** Current conditions refreshed about every 15 seconds, history, exports, and a local almanac: records, precipitation calendar, wind rose, sun and moon, comparisons.
- **Exploration.** Video linked to weather plots, event bookmarks, a daily strip, an event feed, and search that combines meaning with measured values.
- **AI descriptions.** Labeled as such. The model only classifies frames; fixed templates write every public sentence.
- **Embed.** A current-weather card for the vallery.net homepage.

A private editor adds corrections, tags, favorites and poster choice.

Out of scope: forecasts, radar and safety alerts; notifications; kiosk and offline modes; multi-tenancy; identifying people. An east/west composite video and a visual search index are ideas for later, not planned work.

[Required outcomes](docs/architecture.md#required-outcomes) R01–R38 and the [product scope decisions](docs/decisions/2026-10-23-product-scope.md) Q01–Q16 record what the service is for.

## Architecture

```mermaid
flowchart LR
  CAM[3 cameras] --> COL[collector, one per camera] --> ST[(NFS staging)]
  ST --> PIPE[pipeline, one per camera]
  PIPE --> MEDIA[(object storage: media)]
  PIPE --> ORIG[(object storage: private originals)]
  PIPE --> DB[(PostgreSQL)]
  HUB[Tempest hub, UDP] --> RX[tempest-receiver with local spool] --> DB
  SCHED[scheduler] <--> DB
  DB <--> INTEL[intel: AI descriptions]
  MAINT[media-maintenance] <--> DB
  MAINT --> MEDIA
  MAINT --> ORIG
  DB --> API[api]
  MEDIA --> API
  MEDIA --> INTEL
  ST -. delayed previews .-> PREV[weather-preview]
  API --> WEB[web, server-side rendering]
  WEB --> EDGE[public edge]
  API --> EDGE
  PREV --> EDGE
```

1. A **collector** requests a snapshot from its own camera on a timer and seals the frames in TAR chunks on the staging share. It can reach nothing but its camera.
2. The **pipeline** of that camera turns chunks into finished frames, keogram columns, hourly candidates and previews. At civil dawn or dusk it encodes, validates and publishes the segment: objects first, then the catalog row that makes them visible. It deletes staged frames only when every product that needs them is safe.
3. The **tempest-receiver** writes each UDP datagram to a SQLite spool and then to PostgreSQL, so a database outage loses nothing that fits in the spool.
4. The **scheduler** plans the segments from the sun, closes hour slots, derives weather events and hands out follow-up work through the job queue.
5. The **intel** worker describes new videos and builds the search documents. It adds its own description and search jobs to the same queue.
6. **media-maintenance** settles interrupted uploads and lists the media that would expire. It deletes nothing today.
7. The **api** serves JSON and media from the catalog; **weather-preview** serves only previews; **web** renders pages from the public API alone.

Every Python role is the same image, `weather-app`, with another command. The web role is the image `weather-web`. All times are UTC inside and America/Denver for calendar days; a segment includes its start and excludes its end.

[docs/architecture.md](docs/architecture.md) is the design and wins over any older record. It holds the storage and identity table, the time model and the design rules.

**Depends on** (kept outside this repository): the cameras, the Tempest hub, Kubernetes with Argo CD and the CloudNativePG operator, S3-compatible object storage, an NFS share, an OpenAI-compatible inference service, sign-in for the editor, and the public edge. **Used by:** visitors and the vallery.net homepage card. When inference is down, search falls back to keywords and descriptions wait; the rest is unaffected.

## Repository map

| Path | What is there |
|---|---|
| `app/weather/` | The Python package. Start at `cli/__init__.py`, which maps each role to its module |
| `app/weather/capture/`, `telemetry/` | Camera snapshots and the Tempest receiver |
| `app/weather/timemodel/` | Civil twilight segments, frame mapping, hour slots |
| `app/weather/pipeline/`, `products/`, `stills/`, `publish/` | Rendering, keograms, hourly stills, publication |
| `app/weather/api/`, `media/`, `preview/`, `search/`, `events/`, `editorial/` | Public API, media origin, previews, search, events, private editor |
| `app/weather/scheduler/`, `ai/`, `importer/` | Job queue and cleanup, AI descriptions, one-off history import |
| `app/weather/db/`, `app/migrations/` | SQLAlchemy models and Alembic migrations |
| `app/tests/` | pytest suites; those marked `integration` need PostgreSQL and object storage and run in CI |
| `web/` | React Router front end. `server.mjs` is the server, `app/routes/` the pages, `app/generated/` types generated from the API contract |
| `deploy/k8s/` | The Kustomize tree that is deployed; `kustomization.yaml` holds the image digests |
| `deploy/acceptance/`, `deploy/maintenance/` | Restore-drill objects, which `deploy/k8s` includes, and one-off Jobs, which it does not |
| `docs/` | [Architecture](docs/architecture.md), [runbooks](docs/runbooks/README.md), [contracts](docs/contracts), decisions, design and research records |
| `scripts/` | `ci.sh`, the one entry point for checks, and operating scripts |
| `ci/`, `.github/workflows/` | `images.tsv` (what is built, from which paths), manifest validation, workflows |
| `Dockerfile.app`, `Dockerfile.web`, `Dockerfile.ci`, `mirrors.txt` | Images and the copied base images |

## Set up and develop

You need the exact versions of Python, uv, Node.js, pnpm and gitleaks that [docs/operations/development.md](docs/operations/development.md) lists. Then, from the root:

```sh
uv sync --frozen
(cd web && pnpm install --frozen-lockfile --ignore-scripts)
scripts/ci.sh lint typecheck unit
```

That last line is the whole local check. Do not run integration tests, browser tests, image builds or renders locally; CI does.

After you change an API model, regenerate the contract and commit the result; lint fails when it is stale:

```sh
scripts/ci.sh contracts --write
```

A schema change is a new migration on the newest head in `app/migrations/versions/`. It must work with the application version that is still running (expand and contract), and a migration that has run is never edited.

The roles need a database, object storage or a camera, so there is no one-command local copy of the whole service. `uv run python -m weather.cli --help` lists the roles.

## Configuration

Roles read environment variables, most with the prefix `WEATHER_`, and mounted files. The API needs `WEATHER_PUBLIC_ORIGIN`; an unknown `WEATHER_*` key or an invalid value stops it at start, and the error names only the field. The deployed values are in the workload manifests under `deploy/k8s/`; each runbook explains those of its component. Values that must stay private are never in this repository.

| What | Where |
|---|---|
| API settings | `app/weather/config.py`, [api.md](docs/operations/api.md), [deploy.md](docs/operations/deploy.md#runtime-configuration) |
| Cameras: cadence, deadlines, limits | `deploy/k8s/capture/capture.json`, [capture.md](docs/operations/capture.md) |
| Telemetry | [tempest-ingest.md](docs/operations/tempest-ingest.md) |
| Rendering, publication, retention | [pipeline.md](docs/operations/pipeline.md), [media.md](docs/operations/media.md) |
| AI descriptions and search | [intelligence.md](docs/operations/intelligence.md), [search.md](docs/operations/search.md) |

## Use the API

The public API is read only and needs no key. (The same process serves the private editor's API behind the sign-in; its contract is [operator.openapi.json](docs/contracts/operator.openapi.json).) The public contract is [weather.openapi.json](docs/contracts/weather.openapi.json); [api-contract.md](docs/contracts/api-contract.md) says what the fields mean.

```sh
curl -fsS https://weather.vallery.net/api/healthz
curl -fsS 'https://weather.vallery.net/api/v1/timelapses?limit=2'
curl -fsS https://weather.vallery.net/api/v1/weather/current
```

Every measurement carries its own freshness, and a missing value is reported as missing, not as zero.

## Tests and CI

| Check on a pull request | What it runs |
|---|---|
| `workflow-lint / lint` | Workflow syntax and pins |
| `application / application` | Lint, type checks, unit tests, integration tests with PostgreSQL and object storage |
| `browser / browser` | Playwright in three engines, accessibility included |
| `manifests / manifests` | Renders and validates `deploy/k8s` and checks it against the namespace quota |

A change runs only the jobs its paths need; `main` runs everything once a night. The rules are in [AGENTS.md](AGENTS.md#build-test-deploy-verify). The runners are self-hosted and do not run pull requests from forks: a maintainer reviews the change and pushes it as a branch here.

## Deploy, verify, roll back

Argo CD renders `deploy/k8s` from `main`.

- **Manifest change:** merging it deploys it within minutes.
- **Code change:** after the merge, `build.yml` builds the images whose inputs changed and a bot opens a pull request with the new digests in `deploy/k8s/kustomization.yaml`. Merging that one is the release. Never edit those digests by hand.
- **Migrations** run as a Job before the workloads that use the database.
- **Documentation** in `README.md` and most of `docs/` deploys nothing. `LICENSE`, `THIRD_PARTY_NOTICES.md` and `docs/operations/ffmpeg.md` are inputs of an image and start a build.

After a release, `https://weather.vallery.net/api/healthz` must answer and the changed behavior must show on the site. [deploy.md](docs/operations/deploy.md#after-a-rollout) has the full list.

To roll back, revert the digest commit; with a migration in between, follow [this section](docs/operations/deploy.md#roll-back-across-a-migration). Before you change a workload, read the [hazards](AGENTS.md#hazards): one writer per camera, one scheduler, cameras never driven by visitors. Never delete the database, a volume or the namespace to make a deployment work.

## Monitoring and troubleshooting

Each role serves Prometheus metrics on its own port, which is not public. Alert rules and dashboards are kept outside this repository. When an alert fires, start at [telemetry.md](docs/operations/telemetry.md) or the runbook of the component; [logging.md](docs/operations/logging.md) describes the logs.

The [service objectives](docs/architecture.md#design-rules) cover publication time, freshness of current conditions, availability and the age of the off-site copy.

| Symptom | Look at |
|---|---|
| The site or the API does not answer | [deploy.md](docs/operations/deploy.md), [web.md](docs/operations/web.md), [api.md](docs/operations/api.md) |
| Current conditions are stale | [tempest-ingest.md](docs/operations/tempest-ingest.md) |
| A camera has gaps or no preview | [capture.md](docs/operations/capture.md), then [pipeline.md](docs/operations/pipeline.md) |
| A video, keogram or still is missing | [pipeline.md](docs/operations/pipeline.md), [media.md](docs/operations/media.md) |
| A description stays pending | [intelligence.md](docs/operations/intelligence.md) |
| Search finds only keywords | [search.md](docs/operations/search.md) |
| Database, archive or replica trouble | [database.md](docs/operations/database.md) |

## Data, backup and recovery

| Data | Kept | Way back |
|---|---|---|
| PostgreSQL: telemetry, catalog, editorial work | Without limit; working data such as raw model answers and finished jobs expires | Continuous archive and daily base backup with a 7-day window, copied off site: [database.md](docs/operations/database.md) |
| Published media | Videos 365 days, keograms and public stills 5 years by policy | Off-site copy: [recovery.md](docs/operations/recovery.md) |
| Private hourly originals | 5 years by policy | Off-site copy: [recovery.md](docs/operations/recovery.md) |
| Staged frames; previews | Until their products are safe; about an hour | None: they can be lost |

Automatic deletion of expired media is built but not switched on ([media.md](docs/operations/media.md)). Two weekly drills restore the database and a sample of the media from the off-site copies and check the result. For a real loss, follow the [recovery sequence](docs/operations/recovery.md#real-loss-recovery-sequence); its production cut-over is not rehearsed yet. Recorded telemetry cannot be collected again.

## Privacy

The cameras show a home. A public image is served only when it is at least 600 seconds old, checked at the time of the request; originals are never served. Exact coordinates, camera addresses, station serial numbers, private topology and raw logs never enter Git, issues or pull requests. Report a vulnerability through [private vulnerability reporting](https://github.com/jvallery/weather/security/advisories/new), not in a public issue; [SECURITY.md](SECURITY.md) has the scope.

## Ownership and contributing

Jason Vallery ([@jvallery](https://github.com/jvallery)) owns and runs the service. What surrounds the deployment (secrets, public routing, storage, alert rules, cameras) is kept outside this repository; you do not need it to build, test or contribute. To report a problem or propose a change, [open an issue](https://github.com/jvallery/weather/issues). [CONTRIBUTING.md](CONTRIBUTING.md) has the terms and [AGENTS.md](AGENTS.md) the working rules and hazards, for people and coding agents alike. The code is under the [MIT license](LICENSE); reused material is in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
