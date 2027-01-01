# Deploying Weather

The release steps (merge, pin pull request, migration hook) and the required checks are in
[AGENTS.md](../../AGENTS.md). This page holds what AGENTS.md does not: how the build works, the
checks after a rollout, runtime configuration, the capacity envelope and rollback detail.

## Build

`.github/workflows/build.yml` (weather#223) builds the images in `ci/images.tsv` whose inputs
changed. On a pull request each one builds with `push: false` on the credential-free
`weather-buildcheck` runner set, and `mirrors.txt` is checked. On `main`, `mirrors.txt` is copied
into the registry first (the `weather-python-base` and `weather-node-base` bases are
digest-preserving mirrors of the upstream images), then the images build on `weather-build` and are
pushed by digest. The pipeline `WEATHER_IMAGE_DIGEST` env follows the `weather-app` pin through the
kustomization's `replacements`, so it needs no edit. Image builds, integration tests, browser suites
and SBOM generation run only in CI, never on a workstation.

## Before a rollout

A change to `deploy/k8s/kustomization.yaml` runs the full suite and both image health checks.
The latter also run on smoke check changes, dispatch and nightly runs. Each uses a disposable
no-push Kaniko stage based on one exact digest. It starts the deployed command under the image
user in the image working directory. The API uses synthetic input and an offline database URL.
Allow 60 seconds for its initial connection attempt. Both services must return their own
`/healthz` response within 90 attempts or the required application check fails. This exercises
the packaged programs. Container scheduling and readiness against live dependencies still need
the rollout checks below.

### Shutdown and probe budgets

The API pauses for 10 seconds in `preStop`, continuing to serve while ingress withdraws
the terminating endpoint. Its 120-second termination grace includes that pause, leaving
110 seconds after SIGTERM for both listeners to drain media and clean up. A synthetic
stream took 26 seconds to drain after SIGTERM, exceeding the 20 seconds that the old
30-second grace would leave with this pause. Media permits a 60-second blocked client
write and a 30-second upstream operation; the new budget leaves room for those waits
and cleanup. These per-operation timeouts do not bound server shutdown: in a synthetic
stalled-client check the media write timed out, but the server was still running 75 seconds
after SIGTERM. It is not a whole-transfer deadline: a progressing download can last longer,
and Kubernetes can still terminate it at the end of grace. Byte-range requests can resume
an interrupted transfer. Re-measure when changing stream timeouts or shutdown handling.

Preview and receiver readiness probes explicitly allow 3 seconds per attempt, and their
liveness probes allow 5 seconds, rather than the 1-second default that can mistake CPU
contention for failure. Their probe periods remain 10 and 20 seconds respectively.
The public preview readers use the same production priority as the API and web.

Check public root, API health, media and preview responses at a low steady rate through
the rollout, including complete response bodies. Compare ingress 502 counters per ingress
instance before and after, allowing a scrape after the last replacement; include newly
created series and counter resets. A quiet alert alone does not prove an error-free rollout.
When adding a shutdown hook, the first rollout terminates pods with the old template;
exercise a subsequent API rolling update to verify the hook itself. The receiver is a
single writer with `Recreate`: combine its changes into one release because broadcasts
during its restart gap cannot be recovered.

## After a rollout

The Argo CD Application `weather` must report the release's merge commit as its sync revision,
`Synced` and `Healthy`. The API, web and delayed-preview Deployments must each have two available replicas.
Check the preview EndpointSlice for endpoints on separate hosts. Every running container's image ID must match its pinned digest. A merged commit or a completed build
alone does not prove a deployment.

Thirty minutes after a release that replaces the pipelines, check that each camera is rendered again.
Each of the three new `pipeline-<camera>` pods must be Ready, and
`weather_pipeline_output_frames_total{result="rendered"}` must have increased on that pod: frames of a
pod from before the release do not count. At most two of the three pods may share a node.

Probe the public root and `/api/healthz`, including HSTS. Public `/metrics` must return 404. From
the monitoring namespace, API and web port 9000 return Prometheus text and the API Service on port
80 serves `/readyz` (container port 8000). The web Service also exposes HTTP port 80, targeting
container port 3000, matching its forward-auth provider's internal address. Check that Pod Security
admission rejects a root pod and that application pods are tokenless. The CNPG instances
and database restore-drill runner mount Kubernetes API tokens for their declared duties;
the media drill is tokenless. Check that the label-restricted network paths deny an
unrelated pod access to the API and deny API internet egress. Run probes as disposable,
bounded Jobs and remove them afterwards.

Cloudflare browser-integrity checking rejects the default Python client signature with error 1010,
while curl and the Blackbox Exporter pass. Compare those paths when diagnosing an edge denial. In an
API egress check, kube-router's ICMP policy rejection returns ECONNREFUSED, which must not be
described as a timeout.

The web route has priority 10, above the shared catch-all at 1 and below the API route at 100.
Equal priorities once made one Traefik replica select the static 404 backend and caused intermittent
public 404s; after changing a priority, check every ingress replica.

## Runtime configuration

API and web disable Kubernetes Service environment injection with `enableServiceLinks: false`. This
keeps `WEATHER_PG_*` service variables out of the strict `WEATHER_*` application settings; clients
use Service DNS.

The API requires `WEATHER_PUBLIC_ORIGIN=https://weather.vallery.net`; `PORT` and `METRICS_PORT`
default to 8000 and 9000 and must differ. Unknown `WEATHER_*` runtime configuration keys, missing
origins, placeholder origins and invalid ports fail before either server binds. Startup errors name
only the fields; do not print Pydantic's raw validation errors or environment. The `WEATHER_CI_`
prefix is reserved for the check runner and its pinned tools.

## Capacity envelope

Quota is an admission ceiling, not a reservation or permission to consume unused resources. Before
enabling a workload or running a drill, inspect current node allocatable resources, scheduled
requests and limits, working sets, quotas and pressure. Do not alter node labels or tolerations to
force placement.

The quota and the container defaults are in `deploy/k8s/guardrails.yaml`. The `manifests` check fails
a change whose steady pods, one run of each Job and CronJob and the largest rollout surge exceed the
quota. The namespace sets no CPU limit in its quota or defaults: a limit throttles the pipelines
while the node has idle cores (#434). CPU requests set each pod's share under contention.

Pipeline memory requests reserve the larger of the median working set and half the peak basis,
rounded up to 64Mi. Use 5-minute maxima over 14 days, with at least 7 days of samples for the
median; the peak basis includes any recorded OOM level. The pipelines may burst above their
requests and are earlier eviction candidates under memory pressure. Check existing limits against
1.15 times both peak anonymous memory (RSS) and the recorded OOM level, and investigate any
recent OOM kill. Working-set proximity alone does not prove a limit is too low: reclaimable file
cache counts in the working set. A request reduction must leave a limit of at least the peak
basis times 1.15, rounded up to 64Mi.

Release pipeline request increases one Deployment at a time, outside film finalization. Immediately
before each step, verify that node allocatable memory minus all non-terminated pod requests covers
the increase for its `Recreate` rollout. Never displace another service to make room. After each
step, check the new pod is Ready without restarts, preview capture timestamps advance, collectors
are undisturbed, and no service was preempted or evicted. Revert that step if the writer stays Pending.

The three production database volumes request 60 GiB, the receiver spool 1 GiB,
and the static NFS staging claim 300 GiB: 361 GiB of PVC requests. The database
drill adds one 20 GiB claim, for 381 GiB against the 500 GiB quota, leaving 119 GiB.
The media drill uses pod-local `emptyDir` volumes, not a Garage PVC: its disk-backed
volume limits total 37 GiB (20 database, 12 Garage, 4 work and 1 temporary), plus
16 MiB of memory-backed keys. These limits are not node-disk reservations; check
node ephemeral-storage headroom separately. Static NFS claims still count against
the namespace PVC-request quota; physical NFS usage has its own storage quota.
Run one restore drill at a time and keep production and shared volumes throughout cleanup.

## Rollback and recovery

For a manifest-only release, revert its change commit and repeat the rollout checks after
Argo CD applies it. A rollback of receiver probe settings also restarts that receiver.

Note the previous pin commit and both digests before a release. Then look whether a migration lies
between the two versions: compare `app/migrations/versions/` at the two source commits that the
pin commits name.

- **The same newest revision in both:** revert only the pin commit, let Argo CD apply it, then
  repeat the revision, image-ID and public probes.
- **The newer version has a revision that the older one lacks:** a revert of the pin alone stops
  halfway. Follow [Roll back across a migration](#roll-back-across-a-migration).

Do not delete the
namespace, database, PVCs, PVs or buckets to redeploy. Then check the three collectors: a
StatefulSet does not always replace a pod that never became ready, also after its template is
reverted, and pictures that were not taken cannot be taken later. Follow
[collectors after a reverted release](capture.md#collectors-after-a-reverted-release). Database changes use expand and contract
migrations; restoring data is in [database.md](database.md) and [recovery.md](recovery.md).

### Roll back across a migration

**Why the revert alone fails.** The hook `weather-migrate` runs at wave 1 with the same image as the
application. An older image does not know the newer revision, so its hook ends with
`Can't locate revision identified by '<revision>'`, and Argo CD never reaches the workloads at wave
2. Nothing is damaged: the database keeps its revision, and the newer version keeps running.

**The way back:** the application goes to the older image and the hook stays on the newer one. That
hook finds the database at its own head and has nothing to do. `test_rollback_integration.py` runs
both cases, the refusal and this way back, with the older application reading and writing beside a
newer schema.

1. Check that the older application can live with the newer schema and data. Read every migration
   between the two versions. If one removes, renames or narrows something that the older version
   uses, or rewrites stored data, do **not** go back: repair forward with a new release. Read the
   component's own rollback limits as well: [keograms](pipeline.md#retained-keogram-recovery),
   [stale cleanup](media.md#staging-cleanup-and-pressure), [object deletion](media.md#unresolved-object-deletion).
2. Did the migration itself fail? Then the database is still at the older revision, because all
   revisions run in one transaction. Revert the pin alone. To tell, read
   `SELECT version_num FROM public.alembic_version;`.
3. In **one** pull request:
   - in `deploy/k8s/kustomization.yaml`, revert the pin commit, so that `weather-app` has the older
     digest again (here the revert changes the digests; nobody types them);
   - in `deploy/k8s/migrate/migrate.yaml`, give the hook the newer digest in full and name the older
     one beside it:

     ```yaml
     metadata:
       annotations:
         weather.vallery.net/rolled-back-to: sha256:<older digest>
     # and in the container:
         image: registry.vallery.net/jvallery/weather-app@sha256:<newer digest>
     ```

   The newer image has to be one that can still be pulled. If it is the one that cannot, any later
   image that knows the revision will do; without one, repair forward.
4. Merge. A plain revert that is already merged and stuck does no harm: add the change of
   `migrate.yaml` in a second pull request. If the sync of the broken release still waits for a
   workload, see [placement](pipeline.md#placement) for what holds it.
5. Check that the Job `weather-migrate` completed with the newer digest, that every other container
   has the older one, and then everything under [After a rollout](#after-a-rollout).

**End it with the next release.** While the annotation is there, the required checks refuse a pin to
any other digest, because that release would run without its own migration. In the pin pull request
of the repaired version, set the hook's image back to `weather-app` and remove the annotation. Never
downgrade the database, skip the hook or edit `alembic_version`.

If the Application is Degraded on a missing prerequisite, leave the new workload disabled and say
which prerequisite is missing in its task or pull request. Investigate crash loops with sanitized logs;
configuration failures may identify a field but must never print its value. No startup path may
download packages, scripts or fonts.
