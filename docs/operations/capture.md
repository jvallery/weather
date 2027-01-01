# Snapshot collector operation

Three collectors (`collector-skycam-east`, `collector-skycam-west`, `collector-frontyard-1`)
write sealed chunks to the staging share on the NAS (`<staging-nas>`) (#4). They are the only input to the
renderer (#15), keograms, hourly stills and delayed previews. Public requests never
trigger camera access.

Names in angle brackets stand for values kept outside this repository; see [private names](../runbooks/README.md#private-names).

## Deployment

Source: `deploy/k8s/capture/`, rendered by Argo Application `weather`.

- The persistent volume claim `weather-staging` binds the storage owner's static volume (300 GiB hard quota, soft
  NFSv4.1 mount, Retain, `Prune=false,Delete=false`). Each collector mounts it once at
  `/staging`; `tmp/` and `sealed/` must stay on that one mount (a cross-mount seal rename
  fails with EXDEV).
- StatefulSets `collector-<camera>`, `replicas: 1`, image `weather-app` at the pinned digest,
  command `weather capture collect --camera <id>`. They run as UID 1025 / GID 100 (the share
  owner), read-only root FS, all capabilities dropped, seccomp RuntimeDefault, no SA token,
  priority `estate-production`, grace period 30 s.
- ConfigMap `collector-capture-<hash>` (from `capture/capture.json`) plus the Downward API
  `POD_UID` are projected read-only at `/etc/weather/capture`. The hash suffix rolls the
  three collectors on any change. `phase_ms` defaults per camera: 0, 333, 667 ms.
- Secret `weather-camera-<camera>` (bundle `<private-weather-bundle>`) is mounted as files at
  `/run/secrets/camera`, mode 0440.
- Network: namespace `default-deny`, NetworkPolicy `collector` (metrics ingress on 9000 from
  `observability` only, no egress), and `collector-<camera>-egress` from `<private-weather-bundle>`, which
  selects `app.kubernetes.io/name: collector-<camera>` and allows that camera's address and
  snapshot port only. No DNS, database, Garage or API access. The NFS mount is made by the
  kubelet, not the pod.
- Metrics: the `weather-app` scrape job keeps every `part-of=weather` pod with a `metrics`
  port, so the collectors are scraped without extra config.

## Placement and recovery

The collectors prefer different physical hosts using weight-100 pod anti-affinity
on `topology.vallery.net/proxmox-host`, matching the `app.kubernetes.io/part-of: weather`
and `app.kubernetes.io/component: collector` labels. This is a preference, not a
guarantee: capacity and other scheduling preferences can leave collectors together.
It stays soft because a Pending collector loses frames permanently. Keep one replica
per camera; a second collector would poll the same camera and race its writer.

- **Normal restart:** the last measurement was 12–13 seconds from scheduling to Ready,
  plus shutdown and scheduling time. The 30-second termination grace allows the old
  process to seal its current chunk.
- **Node loss with its physical host still reachable:** the collector tolerates an
  unreachable or NotReady node for 300 seconds. By itself it becomes eligible for the
  automatic node fence only after that eviction wait, about five minutes after the
  node is marked lost. The fence must confirm the old node is stopped before releasing
  its StatefulSet pod. Allow additional time for fencing, scheduling and mounting the
  shared staging volume: recovery takes several minutes, not the normal restart time.
  Collector-aware fencing is covered by unit tests; a collector-triggered node failure
  has not been measured live.
- **Whole-host loss:** when the host cannot be reached, automatic fencing cannot prove
  the writer stopped. Recovery waits for a person to confirm physical power-off and
  for the infrastructure operator to release the old pod safely. There is no bounded
  recovery time before that confirmation. Never force-delete an unfenced writer.

After a rollout or recovery, verify all three collectors are Ready and compare their
nodes' `topology.vallery.net/proxmox-host` labels: three different node names alone do
not prove host separation. Confirm that each new process seals new chunks; Ready
alone does not prove capture. If two share a host, inspect capacity, taints and the
admitted pods' scheduling preferences before attempting a move. Missed frames cannot
be collected later. To undo a placement change, revert its manifest commit and let
Argo CD apply it.

## Cadence (config epoch)

| Epoch | `cadence_ms` | Reason |
|---|---:|---|
| 2026-10-25 | 2000 (0.5 Hz) | Jason's decision: staging capacity before #19 cleanup exists. At the default 180° shutter rule the 60 fps timelapse loses no quality at 0.5 Hz. |

Staging cleanup now runs, and no change of cadence is planned: the timelapse uses far fewer
frames than 0.5 Hz captures. To change it, edit
`capture.json` and, in the same commit, `WEATHER_PIPELINE_CADENCE_MS` in
`deploy/k8s/pipeline/deployments.yaml` (the renderer rejects frames on any other grid as
`settings`), merge, and record the new epoch in this table. The change
alters `config_hash`, so chunks before and after are distinguishable.

## Staging occupancy plan

Only the pipeline pods' staging cleanup (#19,
[media operations](media.md#staging-cleanup-and-pressure)) removes sealed chunks, after
their rendering, keogram, hourly archive and preview obligations are satisfied. It is
enabled on all three pipelines. If cleanup stops, sealed input and mezzanines accumulate;
use the linked capacity projection and current free space to estimate the remaining runway.
Alert `WeatherStagingOccupancyHigh` (kept outside this repository, thresholds 70/85/90%) fires on
`weather_capture_staging_ratio`.
Watch `weather_capture_staging_ratio` (or `df` on `/staging` inside a collector). If it
approaches 0.70, scale all three collectors to 0 through Git (below) and leave them there
until cleanup runs again or you choose another bound. Do not delete anything to make room: sealed
chunks are renderer input, and other incarnations' tmp files are removed by the cleanup
after 6 h. At 0.90
the collector itself stops writing JPEG payloads (below).

## Collectors after a reverted release

The collectors are StatefulSets with `podManagementPolicy: OrderedReady`. When a release leaves a
collector pod that never becomes ready, reverting the release corrects the template, but the
controller can go on waiting for the broken pod and never replace it
([forced rollback](https://kubernetes.io/docs/concepts/workloads/controllers/statefulset/#forced-rollback)).
The camera then records nothing until somebody deletes the pod. This was not reproduced here; do
the check after every revert that changed a collector:

1. Wait until Argo CD has applied the revert, then check that each template has the reverted image,
   and note its update revision:

   ```sh
   kubectl --context <context> -n weather get statefulsets -l app.kubernetes.io/component=collector \
     -o custom-columns='NAME:.metadata.name,IMAGE:.spec.template.spec.containers[0].image,UPDATE:.status.updateRevision'
   ```

2. Compare each pod with it:

   ```sh
   kubectl --context <context> -n weather get pods -l app.kubernetes.io/component=collector \
     -L controller-revision-hash
   ```

3. Delete each pod that is **not ready and still has another revision** than its StatefulSet's
   update revision: `kubectl --context <context> -n weather delete pod <collector-pod>`. Use a normal
   delete, never `--force` or a grace period of zero: a second writer must not start beside the
   first. Leave a ready pod alone, the controller replaces it. When the pod's node is lost, follow
   [placement and recovery](#placement-and-recovery) instead.
4. Check that the pod is Ready at the update revision and that pictures are fresh:
   `weather_capture_last_good_frame_age_seconds` of each camera is not `-1` and stays small, and new
   chunks are sealed. Ready alone does not prove capture.

`KubeStatefulSetReplicasMismatch` and `WeatherCaptureFrameStale` warn after 15 to 20 minutes when
this step was missed.

## Runbook

- **Pause/resume one camera or all:** set `replicas: 0` (or back to 1) in
  `deploy/k8s/capture/<camera>.yaml`, merge, and let Argo sync. On SIGTERM the collector seals
  its current chunk within the grace period. Do not use `kubectl scale`: Argo CD puts the replica
  back within minutes, so it is no stop. When damage goes on and Git cannot be used, the one
  live stop is step 1 of the [recovery sequence](recovery.md#1-stop-the-writers-then-preserve-the-recovery-point),
  which holds Argo CD first.
- **Cadence change:** edit `capture.json` and the pipelines' `WEATHER_PIPELINE_CADENCE_MS`
  together, record the epoch above, merge.
- **Credential rotation (with Sentinel):** the camera credential is the Sentinel/Frigate
  default; rotate it with the sentinel owner, then update the `<private-weather-bundle>` bundle
  Secret. Restart each collector after the new Secret is live (projected files update, but the
  collector reads them once at start). Expect `authentication` results until both sides match.
- **NAS outage:** the soft mount returns errors; the collector abandons its own chunk, backs
  off and records `persist_failed` loss ranges. Gaps are explicit; nothing spills to node
  storage. Restore the NAS (storage owner); no collector action is needed.
- **Staging full:** see the occupancy plan. Do not delete sealed input.
- **Frigate regression:** if Frigate camera fps, skipped fps, errors or restarts regress for
  `skycam_east`, `skycam_west` or `frontyard_1`, scale all three collectors to 0 through Git
  immediately, then investigate with the sentinel owner.

## Collector behaviour

Run `weather capture collect --camera <id>` with a camera-specific read-only
`/etc/weather/capture` and `/run/secrets/camera` mount. Camera IDs are `skycam_east`,
`skycam_west`, `frontyard_1`. Only camera ID and mount paths belong in argv.
The Secret contains exactly the owner-provided `CAMERA_HOST`, `CAMERA_PORT`,
`CAMERA_USER`, `CAMERA_PASSWORD`. The host must be literal; DNS and arbitrary URLs
are unsupported. The only request path is channel-1 `/cgi-bin/snapshot.cgi`.
HTTPS uses system certificate validation; do not disable TLS verification.

`capture.json` contains `staging` (absolute mount path), `geometry` (commissioned
width/height), optional `cadence_ms` (default 1000), `phase_ms` (0/333/667 per
camera), `chunk_seconds` (60, maximum 300), timeout/body bounds and optional private
cache calibration revision/allowance. Mount `POD_UID` separately through the
Downward API. Do not mount writable configuration or inject credentials through
environment variables. The container needs writes only under its staging directory;
the image disables bytecode writes. Actual read-only-root-container qualification
is part of the commissioned workload check.

The metrics listener defaults to port 9000. `/livez` and `/readyz` fail after a
filesystem operation has remained blocked for more than 30 seconds, independently
of the collector event loop. Probe readiness does not imply fresh frames or a
healthy camera. `/metrics` exposes `camera` labels, plus a bounded `result`:

- `weather_capture_last_good_frame_age_seconds` (`-1` until the first frame seals)
- `weather_capture_attempts_total{camera,result}`, where `result` is one fixed value:
  `captured`, a failure class (`timeout`, `transport`, `protocol`, `authentication`,
  `redirect`, `http_status`, `content_type`, `oversized`, `truncated`, `jpeg_markers`,
  `geometry`), `overdue`, `backoff`, `staging_full`, `persist_failed` or `shutdown`.
  Every value starts at zero. A successful seal adds all its frames to `captured`.
  Frame age uses the last such frame's monotonic response completion time, so it
  normally climbs for one chunk interval between updates. Slow seals include the
  storage delay in that age. Metadata-only chunks leave it unchanged.
- `weather_capture_request_seconds`, `weather_capture_request_bytes`
- `weather_capture_seal_seconds`, `weather_capture_abandoned_chunks_total`,
  `weather_capture_seal_uncertain_total`
- `weather_capture_staging_ratio`

At 90% occupancy the collector records `staging_full` and stops JPEG payload writes.
Metadata continues within its bounded chunk buffer; writes resume only below 75%.
Do not delete unpublished input to clear pressure. Restore the storage dependency
or use the owning cleanup/recovery workflow. The collector never spills frames onto
worker root storage. Camera authentication failures require owner investigation;
the collector waits at least 60 seconds before another attempt.

A directory sync error after rename increments only `weather_capture_seal_uncertain_total`.
The next manifest references the renamed chunk for reconciliation. Check that chunk
for prior loss ranges and earlier uncertainty references. When those ranges exist,
the reference also summarizes their slot count and first and last timestamps in
case a file disappears. Never add that count to the loss totals. Its frames stay out of
both `captured` and definite loss until reconciliation, which does not backfill
collector counters. Repeated failures leave frame age stale.

A storage error before rename (for example ENOSPC, EDQUOT, ESTALE or EIO on write)
increments `weather_capture_abandoned_chunks_total` for an open chunk, counts
its buffered frames as `persist_failed`, unlinks that collector's own tmp file and backs off
1/2/4/8/16/30 seconds. During the backoff the collector makes no camera request and
no NFS call; each slot is counted as `persist_failed` and summarized in the next
sealed chunk's `loss_range`. The backoff resets after the next successful seal. A
steady `persist_failed` rate with an empty tmp directory therefore means the share
is refusing writes: check the PV quota and the NAS, not the collector.

A camera-controlled status line outside 100-599, or a malformed header block, is
recorded as `protocol` and the loop continues. Repeated response headers are
combined; only a repeated `Content-Length` or `Transfer-Encoding` is a `protocol`
failure. A 401 may offer several challenges; only the Digest challenge is used.
Exit status 2 with "Invalid mounted capture configuration" means only that the
mounted configuration or Secret failed to load.

On SIGTERM the current HTTP exchange is cancelled, its attempt is recorded and the
current complete chunk is sealed if storage permits. If storage cannot retain a
ledger, later successful chunks carry explicit persistence-loss ranges. A hard-killed
writer leaves its tmp file and uncertain filename-window evidence, not an eligible
sealed product; the pipeline pod's staging cleanup removes it after 6 h (#19). See the [v2 contract](../contracts/capture-contract.md) for the
reconciliation rule and post-rename fsync uncertainty. Never adopt, modify or remove
another incarnation's file from a collector.

Stop/recover a single camera by scaling its exact commissioned StatefulSet only;
retain sealed and uncertain tmp input for scheduler reconciliation. Restart does not
require database or camera management access. Camera egress rules and private
addresses stay in the encrypted owner overlay. Rule/probe extension is tracked with
commissioning; no alert delivery is claimed by this file.

Validation: `scripts/ci.sh lint typecheck unit` covers small pure checks. The
`integration` mode requires `WEATHER_CI_IN_CLUSTER=1` and runs the fake-camera
Digest, five-second trickle, nonoverlap, malformed-response and body-cap cases.
Never run those HTTP/latency tests or image builds on a workstation.

The collector does not decode frames. It checks size, `Content-Type: image/jpeg`,
SOI/EOI markers and that the SOF geometry equals the mounted native geometry, then
stores the original bytes unchanged. The commissioned cameras write a COM segment whose
length undercounts its payload; like libjpeg and FFmpeg, the marker walk skips the
extraneous bytes to the next marker instead of rejecting the frame. The renderer decodes every frame with FFmpeg
and records a decode failure as a reject for that slot
([#15](https://github.com/jvallery/weather/issues/15) acceptance).

### Timer, pacing and missed slots (#145)

- **Only the camera request is on the capture timer.** Chunk appends, seals and the staging
  statvfs run in order on one I/O thread, with a backlog of at most 32 operations. A slow
  NFS write or a 1–5 s seal no longer delays the next request.
- **Polls are paced from their start.** Polls stay at least one cadence apart, and the Digest
  retry inside a poll is immediate. Pacing used to restart at the authorized retry, so every
  poll started late by the 401 round trip.
- **A slot is skipped as `overdue` only when it is more than three quarters of a period
  late** (1.5 s at 0.5 Hz). A late capture keeps its slot key and records its true request
  time, which the renderer uses.
- **Watch** `weather_capture_attempts_total{result="overdue"}` against `captured`. The target
  is under 1% of slots per camera over 24 h. Before #145 it was 8–9%.

- **The 82-frame gap at the 2026-10-25 daytime start** (frames 0–82, about 16 minutes) was a
  one-off. The segment began at 12:54Z, and the pacing fix (#119, "pace polls, not the Digest
  retry inside one poll") reached the collectors in the 13:04Z deploy; until then polls ran
  late. No later segment starts with a gap except 2026-10-26 daytime, whose leading run is the
  staging-full outage. The cameras invalidate every Digest nonce, so each poll is two round
  trips: request p90 is about 2.4–2.6 s, the accepted floor (Jason, 2026-10-27).
