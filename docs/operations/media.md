# Media publication

`app/weather/publish/` turns validated product files into immutable,
content-addressed Garage objects and commits them to the catalog in one CNPG
transaction (#18). Migration `0003_publication` introduced the publication tables
and views; later migrations extend them. The three pipeline Deployments publish
media, and the enabled `media-maintenance` Deployment recovers upload intents and
inventories expiry and GC candidates ([scheduled maintenance](#scheduled-media-maintenance)).

## Buckets, keys and identities

| Bucket | Classes | Writers | Readers |
|---|---|---|---|
| `weather-media` | `video`, `poster`, `keogram`, `still`, `sidecar` | pipeline, media-maintenance (media key) | api, intel (read-only key, #20) |
| `weather-originals` | `original` | pipeline, media-maintenance (`weather-originals-s3-writer-v2`, the bucket's only key in the service) | none online; custody only |

Object keys are `<class>/<sha256>.<ext>`, where the hash is computed locally
from the bytes, never taken from an ETag. Public URLs are same-origin
`/media/{asset_id}` (see [Serve](#serve)); no bucket name or key leaves the service.

Each bucket has its own key. The pipelines and `media-maintenance` read them from
`$GARAGE_CREDENTIAL_DIRECTORY/<bucket>/access_key_id` and `secret_access_key`
(default `/var/run/weather-garage`). `GARAGE_ENDPOINT` defaults to
`https://s3.vallery.net` and `GARAGE_REGION` to `garage`. Never print or
log a key, request header or signed URL.

## How a publish works

1. **Hash locally.** Each file is hashed; the hash names the object.
2. **Intent.** An `upload_intent` row records the whole manifest with a new
   fencing token from `weather.publication_fence`, the expected product
   revision and a deadline. The deadline is immutable (trigger), so a retry
   can never extend it, and at most two days after the intent (CHECK).
3. **Conditional create.** HEAD each key. If the key exists, its size and
   stored `x-amz-meta-sha256` must match, or the publish fails with
   `ObjectConflict` and the object is never overwritten. Otherwise PUT with
   `If-None-Match: *` and the signed payload hash, so the store rejects bytes
   that don't match. Garage v2.3.0 ignores `If-None-Match` (CI shows a
   second PUT succeeding), so a race between two writers can only rewrite a key
   with the same bytes: the signed hash must equal the key's hash. Files over 64 MiB use 16 MiB multipart parts, hashed as
   they stream; the upload completes with `If-None-Match: *` only if the whole
   matches the key. Any failure, cancellation, mismatch or lost race aborts it.
   A `weather.object_put` attempt commits before the one request that can create the
   object (the PUT, or the multipart completion), and only that request's terminal answer
   settles it. See [unresolved object uploads](#unresolved-object-uploads).
4. **Readback.** HEAD (size and stored hash), then GET and hash every byte.
5. **Commit**, in one transaction under a per-product advisory lock:
   - the intent must be pending, the newest fence for the product and before
     its deadline;
   - the product must not be withdrawn (no `product_tombstone`), nor any of
     the bytes;
   - a sidecar must not contain the sha256 of any archived original;
   - the product revision must equal the expected revision (CAS);
   - then it writes the `media_asset` rows, a `publication` revision with its
     `publication_asset` roles, the `video` state for videos, marks the intent
     committed, and appends an outbox `media.published` event that is not due
     before the product's `public_not_before`, so consumers never see an
     embargoed product.

A retry after an unacknowledged commit (same objects, state and timing) is a
no-op that returns the committed revision. A commit from an older attempt
fails with `StaleFence`. A withdrawn product, or withdrawn bytes, fail with
`Withdrawn`, whether retried or re-rendered.

A video can also be committed with no assets at all, only when its state is
`unavailable`: the renderer's deadline path (#15) records a camera that missed
its boundary this way, so the catalog says so without uploading anything.

Stills and keograms publish without a video. Originals commit only to a still,
under the `original` role, to the private `weather-originals` bucket with no
embargo and no publication time. The database enforces this as well as the
code.

A sidecar revision (`Publisher.publish_sidecar`) keeps every other role and
replaces only the sidecar, so revision N+1 serves the same media hashes.
Sidecars are checked before upload: no `bucket`, `object_key`, `config_hash`,
`original*` field, originals bucket name or originals key. At commit, a
sidecar containing the sha256 of an already archived original is refused
(`private_reference`); originals are archived within 30 minutes of their hour,
before the segment's video publishes. Sidecar bytes are also kept inline in
`media_asset.sidecar`.

## Catalog and privacy rules

| Relation | Purpose |
|---|---|
| `upload_intent` | One row per publish attempt: manifest, fence, expected revision, immutable deadline, `pending` / `committed` / `orphan` |
| `media_asset` | One row per object. CHECKs: `original_private` (originals only, and only originals, are private in `weather-originals`), `embargo` (every public class has `public_not_before` and `published_at`; originals have neither), `content_address`, inline sidecar hash |
| `publication`, `publication_asset` | Append-only revision log of every product (video, keogram, still) with its roles; `publication.public_not_before >= source_end + 630 s` |
| `keogram`, `keogram_bin`, `public_api.keograms` | Keogram status, streamed bins and the public view (0008, #37; [pipeline](pipeline.md#keograms)) |
| `video` | Current state of each (camera, cycle date, segment); `public_not_before >= ends_at + 630 s`; withdrawal tombstone |
| `withdrawal`, `product_tombstone` | Append-only audit of withdrawals, and the withdrawn products every later commit is checked against |
| `public_api.assets` | Security barrier: public classes in `weather-media`, available, not withdrawn, past embargo; a still image only through an active, untombstoned selection (0009); no file of a withdrawn keogram (0008) |
| `public_api.videos` | Security barrier: past `public_not_before` and `ends_at + 630 s`; renditions only when all four are public; a withdrawn video lists with no media |

The pipeline uses the `weather_worker` role, with UPDATE only on the columns
the code writes (asset state and withdrawal; intent state; the video's current
revision). A trigger makes withdrawal one-way, fixes an asset's embargo and
lets a video's embargo only move later. The API reads only the two views.

## Keogram regions

`app/weather/pipeline/keogram-regions.json` contains the regions for native 4096×1856 frames
([pipeline](pipeline.md#keogram-regions)). Version `calibrated-20261227-1` was checked against
one daytime and one overnight frame per camera. The bounds are half-open pixels; all three
regions are 128 px wide, vertical, with `mask: none`.

| Camera | x | y | Calibration |
| --- | --- | --- | --- |
| `skycam_east` | `[1984, 2112]` | `[0, 1088]` | Measured vertical extent |
| `skycam_west` | `[1984, 2112]` | `[0, 1088]` | Measured vertical extent |
| `frontyard_1` | `[1408, 1536]` | `[0, 1856]` | Camera-specific placement |

To check or change a region:

1. Read one recent sealed daytime and one overnight frame per camera. If staging cleanup
   has already removed an hour, its archived hourly original is the sealed member's exact
   bytes and is suitable. Never fetch from a camera for this check. View each at native
   geometry with the current and proposed regions drawn over it. Use a temporary private
   directory (mode 0700) and delete the copies and overlays afterwards. Images never
   belong in Git, pull requests or CI artifacts. Keep per-camera
   observations in the private operational tracker; publish only bounds and a neutral reason.
2. Sky cameras: a vertical band through the zenith-most open sky, horizon to top, 64–256 px
   wide, clear of fixed obstructions (eaves, masts, the housing). Front yard: its own band
   through the area whose light changes matter (sky above the street, then the yard), not an
   assumed sky strip.
3. Record `x`, `y` (half-open pixels), `orientation` and `mask: none` under a new `version`,
   and check that `RegionConfig` validates (`app/tests/test_keogram.py`).
4. Give each change a new version. Follow the [pipeline checks](pipeline.md#keogram-regions)
   before and after release. The first block pins the region even if it stores no bins.
   Verify that unfinished segments retain that region and each camera adopts the new one
   on its next unpinned segment. To roll back, restore only the previous region file and
   release it with the compatible reader. An older binary can fail segments already started
   with the new version.
5. Keograms already published keep the region recorded in their sidecar. Do not rebuild them
   as part of calibration; record any proposed historical rebuild and its source availability
   separately in the operational tracker.

## Gap fill in published renditions (#144)

A captured video never shows a flat dark frame. An output frame below its recipe's exposure threshold (0.90 in v1, 0.25 in v2) is still a
slate in the mezzanine, and
`coverage.exposure.gaps` still lists it, so the coverage label stays honest. When finalize
builds the renditions, it streams the mezzanine through `pipeline/gapfill.py` (`gap-fill/v1`):

- **Short runs.** A run of at most 12 slate frames between two rendered frames becomes a
  linear cross-fade between them. The arithmetic is integer, so a re-render gives the same bytes.
- **Long or edge runs.** A longer run, or a run at either end of the segment, holds the
  nearest rendered frame with a burned-in "Capture gap HH:MM–HH:MM" label in America/Denver
  local time.

`coverage.exposure.fill` and `.filled` in the sidecar and RenderResult list every filled range
and its mode, and `weather_pipeline_output_frames_total{camera,result}` (`interpolated`, `held`) counts them. A
segment with no gap keeps the original single-pass encode. Motion-compensated interpolation
is #16's A/B against this cross-fade.

## Exposure recipe v2 (#144)

New segments render under `observed-exposure/v2` (`ox2-t180`). Any output frame with at least
25% exposure coverage is rendered from its weight-normalized accumulation, so a single missed
capture gives a correct, slightly noisier frame instead of a gap. A segment with a release
point finishes under the recipe its blocks used: `Recipe.from_id` rebuilds it from
`segment.mezzanine_recipe`. A stored id that does not parse is refused by the release guard.
v1 segments are never re-rendered (Jason, 2026-10-26: forward only).

## Early publication response

Treat media served less than ten minutes after capture as a privacy incident.
Record the product, camera and time without copying or sharing the image.
For a preview age warning, check whether the preview was public: the producer's
timestamp alone does not prove anyone fetched it.

1. Identify the affected preview or published asset. Have the operator stop
   public display of the affected item. For a catalog asset, confirm the exact
   ID before following [Withdraw](#withdraw); withdrawal is irreversible.
2. Check the capture time, [clock offset](#clock-offset) and publication time.
   A preview and a published video can have different paths to the reader.
3. Verify that the public URL no longer serves the early item and that replacement
   media respects the full delay. Check for new increments of
   `weather_embargo_served_before_total` before declaring recovery.

## Withdraw

```sh
kubectl --context vallery -n weather exec deploy/scheduler -- \
  weather media withdraw <video_id|asset_id> --reason "<why>" [--actor <name>]
```

One transaction writes the tombstones, a `withdrawal` audit row and a
`media.withdrawn` outbox event:

- **Video:** the video and its segment's keogram are tombstoned, so neither
  publishes again, re-rendered or not. Every asset either ever published is
  withdrawn, except bytes another product also publishes (assets are
  content-addressed, so byte-identical files share one row; those stay public
  through the other product).
- **Asset:** that file is withdrawn wherever it is used, and any keogram or
  still that published it is tombstoned. A video asset withdrawn this way
  stops only that file; withdraw the video to stop the video.

The API then lists the video with `withdrawn: true`, no media URLs and
`keogram_state: withdrawn`. The bytes remain in Garage; to remove them see [hard purge](#hard-purge).
Withdrawing again is a no-op. There is no un-withdraw: the database refuses it.

## Public page or media unavailable

Open the public page and try a published image. Compare the page and media
probe results. If the page fails, check the web service and its route first.
If the page loads but the image fails, check the API and compare the response
with the [media troubleshooting table](#serve). Keep the embargo in force.
If both work but the probes are missing, check the probe targets and scrape
health. Confirm both the page and the configured media checks recover.

## Serve

The `api` streams published media itself (#20); code in `app/weather/media/`
(`origin.py` is shared with #39's `weather-preview`). Contract:
[api-contract](../contracts/api-contract.md#media-origin-implemented-20).

- **Routes.** `/media/{asset_id}` serves any row of `public_api.assets`;
  `/downloads/{video_id}/native` serves a listed video's native rendition as
  an attachment named `weather-<camera>-<cycle-date>-<segment>-native.mp4`.
  The externally maintained live edge sends both prefixes to `api` with the per-visitor
  rate limit and a media in-flight limit of 40 open requests per visitor (a page of images loads at once; 6 refused most of the Now page and the calendar, 2026-10-27).
  The browser fixture simulates these limits from `web/e2e/ingress-contract.yaml`;
  live routing and limit checks belong to the external edge configuration.
- **Fair use.** A pod serves 48 streams, at most 32 of them to one visitor (`Cf-Connecting-Ip`; more is a 429, `weather_media_denials_total{reason="client_limit"}`). A client that takes less than 16 KiB/s over 60 s of waiting for it is cut off (`weather_media_cancels_total{reason="slow"}`), like one that stops reading for 60 s (`stalled`); a player continues with a new range. `overload` denials mean that several visitors filled the pod.
- **Sidecars.** The api reads a sidecar whole (at most 1 MiB) before it answers. One on the
  [public schedule](time-model.md#public-schedule) is served as stored. An older one is rewritten
  in memory with the public interval and time map, without slot counts, weather summary or capture
  times; its ETag is that of the bytes served, and `bytes` in the API is an upper bound. One that
  cannot be read this way is a 404. The stored object never changes.
- **Probe target (#49).** `/media/latest/{video,poster,keogram,still}` serves
  the newest asset of that kind (the web rendition for `video`) whose source
  ended in the last 14 days (2 days for stills), chosen from `public_api.videos` or
  `public_api.stills`, so every embargo and withdrawal rule applies. It is
  re-resolved on every request, `no-store`, HEAD-able and ranged like any
  asset, and answers 404 while nothing qualifies. It never reaches a camera.
  Blackbox probes it as `component: media` (the probe `weather-probes` in `<private-monitoring-repository>`).
- **Breach detector.** Just before a response's first body bytes are sent, if
  they are less than 600 s past the capture upper bound (by the database clock
  that authorized them), `weather_embargo_served_before_total{product}`
  increments. That should be impossible and pages. It covers previews and
  `/media/latest/` only. `/media/{asset_id}` is not checked yet, because
  `public_api.assets` exposes no capture bound to the api role.
- **Eligibility.** Checked on every GET and HEAD against the primary with the
  database clock, never cached. A withdrawal (above) answers 404 from the
  next request. Every denial is the same 404 with no ETag.
- **Bytes.** The object key is rebuilt from the row's content address and read
  from `weather-media` with the read-only key, Secret `weather-media-s3-reader-v2`,
  mounted optionally at `/var/run/weather-garage/weather-media`. Egress is
  NetworkPolicy `api-garage-egress`. Without the Secret the api still starts,
  HEAD answers from the catalog and GET answers 503; restart `deploy/api` after
  the Secret appears.
- **Limits.** 48 streams per pod (503 before any body beyond that), one 64 KiB
  upstream chunk in flight per stream, a client that stops reading for 60 s is
  cut off, and a disconnect closes the Garage read at once. A Garage error
  before the headers is 503 `Retry-After: 5`; after them the connection is cut
  short of its Content-Length, and uvicorn logs one line, "ASGI callable
  returned without completing response." (also for stalled clients).

```sh
id=<asset_id>
curl -sI "https://weather.vallery.net/media/$id" \
  | grep -iE '^(HTTP|etag|content-(type|length)|cache-control|accept-ranges)'
curl -s -o /dev/null -w '%{http_code} %{size_download}\n' -H 'Range: bytes=0-1' \
  "https://weather.vallery.net/media/$id"
kubectl --context vallery -n weather exec deploy/api -- python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9000/metrics').read().decode())" \
  | grep -E '^weather_media_'
```

| Metric | Meaning and action |
|---|---|
| `weather_media_requests_total{route,method,status}` | Responses by route (`media`, `download`, `latest`) |
| `weather_media_streams{route}` | Requests in progress; near 48 per pod means saturation (503s, `overload`). One visitor holds at most 32 of them |
| `weather_media_bytes_total{route}` | Body bytes written |
| `weather_media_denials_total{route,reason}` | `ineligible` (unknown, embargoed, withdrawn, original), `path`, `method`, `range` (400), `unsatisfiable` (416), `client_limit` (429, one visitor has 32 requests open), `overload` (503) |
| `weather_media_upstream_errors_total{route,source,phase}` | `catalog` or `store` failures before (`open`, a 503) or after (`stream`, a cut connection) the headers. Counts failed requests, not individual attempts. Check `weather-pg`, then Garage and `api-garage-egress` |
| `weather_media_cancels_total{route,reason}` | `disconnect`, `stalled` (no progress for 60 s) or `slow` (under 16 KiB/s on average over 60 s) clients |
| `weather_media_ttfb_seconds{route}` | Request start to first body byte |
| `weather_embargo_served_before_total{product}` | Bytes served less than 600 s after capture, from previews and `/media/latest/` (not `/media/{asset_id}`); always 0. Any increment is a privacy breach: withdraw the product, then find which check let it through |

### Transient media reads and failure logs

The media reader retries a GET open once, before sending response headers, for a
connection/open transport failure, timeout, or upstream status 408, 429, 500, 502,
503 or 504. Both attempts use the same object and byte range. A 50–150 ms jittered
delay follows the failed response's close. One **five-second total open deadline**
includes both attempts and the delay, bounding even the first attempt despite the
client's longer streaming read timeout. A first attempt that exhausts the deadline
leaves no time for a retry. This fits within the ten-second poster probe's budget
but does not bridge a 30-second store restart.

A disconnect cancels catalog/open/backoff work as well as streaming. Cancellation
stops retries immediately; upstream close runs shielded to completion, even if the
request's deadline expires while waiting for close.
Only a disconnect before the final response body is successfully sent counts in
`weather_media_cancels_total{reason="disconnect"}`. ASGI also reports disconnect
after a completed response; that notification neither increments the counter nor
cancels upstream cleanup. This applies to full and ranged GETs, HEAD and error
responses. Compare the disconnect counter with `weather_media_ttfb_seconds_count`
(responses that sent media bytes) over the same interval and route: normal completed
traffic must not produce one disconnect per response.

403, 404, unexpected statuses, invalid length/range/encoding and integrity failures
are never retried. HEAD still uses only the catalog. Once headers have been sent,
a body failure cuts the connection short; no retry or error document is appended.
The retry policy applies only to media GET opens, never writes or deletes.

A failed request produces the structured event `media_read_failed`, with `route`,
`source`, `phase` and `reason`. Logging is limited to one line per combination per
30 seconds per origin process; the upstream-error counter still counts every failed
request. A recovered first attempt does not count as a failed request.

| Reason | Meaning |
| --- | --- |
| `catalog` | Catalog lookup failed, before opening bytes |
| `connect`, `open`, `timeout` | Connection, open transport failure, or open deadline/timeout |
| `status`, `headers` | Upstream HTTP status rejected, or length/range/encoding check failed |
| `integrity`, `stream` | Body byte count mismatch, or body transport failure |
| `disabled`, `other` | No configured body reader, or an unclassified failure |

`phase=open` precedes response headers; `phase=stream` follows them. Log fields
contain only fixed classifications and configured route labels, never object
locators, URLs, exception text or response content. Diagnose using the event and
counter together. Tests exercise faults with disposable upstreams; do not interrupt
the production store to validate logging. Roll back a release by reverting its
generated image-pin commit.

| Symptom | Likely cause | Action |
|---|---|---|
| Every GET 503, HEAD 200 | Reader Secret absent, or Garage unreachable | `kubectl --context vallery -n weather get secret weather-media-s3-reader-v2` (metadata only); check `store` upstream errors and the traefik-apps route to `s3.vallery.net` |
| GET and HEAD 503 | `weather-pg` unreachable or slow | `kubectl --context vallery -n weather get clusters.postgresql.cnpg.io weather-pg` |
| 404 for a listed asset | Embargo not yet over, or withdrawn | Compare `public_not_before` and `withdrawn` in `weather.media_asset` |

## Camera publication ownership

The regular `weather pipeline run --camera <id>` includes the renderer, staging cleanup,
delayed previews and hourly stills. The separate `weather pipeline camera-outputs --camera <id>`
command runs the existing preview and hourly archive producers only. Give that process the
camera's sealed input read-only, its own per-camera preview output read-write, and the same
capture settings, archive access and worker database role used for those two products. It
does not collect frames, render, advance release points or remove sealed input. Its preview
cleanup expires only derivative rows and bytes. Accumulating sealed data still needs free
space until the ordinary renderer completes. The two-hour timelapse deadline still depends
on rendering and a playable commit. This release defines no recovery workload or automatic
takeover.

Migration `0020_camera_output_grant` gives each camera an owner and a monotonically increasing
epoch. At first use, ordinary writers use `ordinary` at epoch zero. Later starts require both
`WEATHER_CAMERA_OUTPUT_OWNER` and `WEATHER_CAMERA_OUTPUT_EPOCH`. The process captures these
values at startup. Each transaction that publishes a preview or selects, revises or marks a
still missing must bind its grant on the primary. A stale claim fails with SQLSTATE `WX001`.
Read-only preview serving, privacy withdrawals and the normal object reconciler retain their
existing roles.

Before a transfer, verify the authoritative writable database, both compatible preview readers,
and the upgraded ordinary writer. Allow every legacy flat-path preview URL to reach expiry.
Record the existing grant and last visible capture bounds, preview hashes, and active hourly
selection before switching. Confirm sealed input, same capture geometry/cadence, archive
access, capacity and the available staging runway on the receiving worker.

1. A confirmed process exit is a clean stop. An unreachable host, missing heartbeat or removed
   Pod object is ambiguous. The database grant must transfer in either case. If an outgoing
   transaction still holds the row, the transfer waits. Use a bounded transaction lock timeout,
   abort on timeout, and establish the fate of the old database session before proceeding.
2. In one transaction as the database owner, call
   `weather.transfer_camera_output(camera, expected_owner, expected_epoch, 'recovery')`.
   Commit and read the authoritative row back. Start the recovery process with that exact epoch.
   An ambiguous commit requires a fresh read of the row. The worker role cannot grant itself a
   new epoch. Returning ordinary processes keep their old claim.
3. Verify both preview sizes against their immutable bytes, capture bounds and embargo. Verify
   one active hourly selection, its original hash in the private archive and readable public
   derivatives. Monitor freshness, pinned sealed input and staging space until rendering resumes.
4. Before starting a full ordinary pipeline, verify the previous full renderer and its staging
   cleanup process have exited, or independently fence their access to those files. The camera
   output grant covers previews and hourly stills. A renderer already running can still write
   mezzanine blocks, keograms and release points. If its fate is unknown, continue the
   lightweight service and track the timelapse deadline while establishing a single renderer.
   Then stop the recovery process, compare-and-swap its exact grant to `ordinary`, commit,
   verify the new epoch and start the ordinary pipeline with it. Check recent generations,
   the hourly catalog, the existing renderer release point and real render progress. Repeat the
   product checks. Every later return or rollback takes another epoch.

A database restore can restore an earlier grant. After a restore or primary fork, first
establish which database is authoritative and positively stop or isolate previous writers and
their sessions. Reconcile output pointers and immutable bytes there before another grant or
process start. Keep readers that understand generation directories until their last row expires.

## Previews

Delayed current previews (#39), [policy](../contracts/preview-policy-contract.md). Not in
Garage or custody: disposable files on the staging share plus `camera_preview` pointer rows
(migration `0007_previews`).

- **Producer.** Each `pipeline-<camera>` runs `app/weather/preview/producer.py` beside its
  renderer. Every 15 s it lists `sealed/<camera>/` for the current and previous UTC hour (never
  `tmp/`), reads new sealed chunks once, and in each UTC minute publishes the newest frame
  whose `capture_upper_bound + 600 s + skew_margin` has passed, if it is newer than the last
  one. Repeats of the same camera bytes (`duplicate_hash`, or the last published source hash)
  are skipped, so a frozen camera's preview goes stale, then `too_old`. Derivatives `large` (≤1280 px) and `small` (≤480 px) are decoded, resized and
  re-encoded with no EXIF, XMP, GPS, ICC or comment. The producer writes and fsyncs both
  sizes in a unique temporary directory, then renames it to `previews/<camera>/<generation>/`.
  A populated generation is immutable. A retry can reuse a byte-identical pair. If a different
  pair was installed before a lost catalog transaction, the producer skips that minute and
  can publish the next eligible one. Both rows commit together with
  `first_published_at` from the database clock. Rows are deleted at `expires_at`
  (capture + 3,600 s), files about 65 minutes after their generation.
- **Serving.** Two `weather-preview` readers serve delayed previews from separate hosts and
  power circuits. Each queries `public_api.previews` as `weather_api` and mounts only
  the read-only `previews/` subdirectory at `/previews`. A rolling update replaces one
  reader at a time. The new reader must stay Ready for 10 seconds before the next replacement.
  A terminating reader serves for 10 seconds while ingress withdraws its endpoint.
  Both use the same catalog eligibility checks. Readers accept the original
  `<generation>-<variant>.jpg` and the generation directory `<generation>/<variant>.jpg`.
  Confirm both running readers support the directory form before enabling a producer that
  records it. Retain a compatible reader while any such rows are eligible. The externally maintained
  live edge sends `/api/v1/cameras/<camera>/preview` and `/media/previews/` to the readers
  (priority 110). Bytes reuse
  `origin.py`: every denial is the identical 404, responses are `no-store`, no 304.
  `api` has no NFS volume and never imports the preview routes, so a NAS outage cannot touch
  `/api/v1/weather/current`.
- **Health.** `/healthz` touches neither the database nor the share; the pod stays ready and
  answers `unavailable` honestly. File reads run on 4 threads with a 2 s deadline; once all
  are stuck on a stalled mount, requests answer at once.
- **First deploy.** The `previews` subPath must exist before the pod starts (kubelet would
  otherwise create it root-owned). It was created as UID 1025 / GID 100, mode 2775, with the
  first rollout; the producer creates the per-camera directories.

| Symptom | Likely cause | Action |
|---|---|---|
| Pointer `no_preview` for every camera | Pipelines stopped, no sealed input, or every frame's timing unknown | `kubectl --context vallery -n weather get deploy -l app.kubernetes.io/component=pipeline`; `weather_preview_failures_total`; collector metrics |
| Pointer `too_old` | No new eligible frame for 30 min: collectors paused, NAS writes refused, or clock offset | [capture runbook](capture.md); [clock offset](#clock-offset) |
| Pointer `media_unavailable` | `previews/` missing, stalled, or a file differs from its row | `weather_preview_file_failures_total{reason}`; check the NAS (the storage owner); the next generation recovers by itself |
| 503 on the pointer | No Ready preview reader or an unavailable catalog | Check the `weather-preview` EndpointSlice and `kubectl --context vallery -n weather get clusters.postgresql.cnpg.io weather-pg`. |
| `weather_preview_failures_total{stage="catalog"}` rising | Catalog load/commit, ownership grant or file installation failed; a clock mismatch can refuse rows | Check the fixed exception type, [ownership](#camera-publication-ownership), share health and [clock offset](#clock-offset) |
| `weather_preview_failures_total{stage="write"}` rising | An immutable generation already contains different bytes | Preserve that generation; the producer skips it and tries the next eligible minute |

For SQL inspection, select the current primary and use its `postgres` container's
local `psql`; no `kubectl cnpg` plugin is required. Cluster access must permit pod exec.
Re-select the primary after a failover. This check reads only catalog metadata:

```sh
PRIMARY=$(kubectl --context vallery -n weather get clusters.postgresql.cnpg.io weather-pg -o jsonpath='{.status.currentPrimary}')
[ -n "$PRIMARY" ] && kubectl --context vallery -n weather exec "$PRIMARY" -c postgres -- \
  psql -X -U postgres -d weather -v ON_ERROR_STOP=1 \
  -c 'BEGIN READ ONLY; SET LOCAL ROLE weather_migrator; SELECT pg_is_in_recovery(), count(*) AS preview_rows FROM weather.camera_preview; COMMIT;'
```

`pg_is_in_recovery()` must be false. **Withdraw** a preview immediately (it would
expire within the hour anyway) only after confirming the camera and first generation.
Using the same selected primary and `psql` invocation, replace the read-only `-c`
argument with this transaction, substituting the exact values:

```sql
BEGIN;
SET LOCAL ROLE weather_migrator;
UPDATE weather.camera_preview SET withdrawn_at = clock_timestamp()
WHERE camera_id = '<camera>' AND generation >= <first>;
COMMIT;
```

The view denies withdrawn generations on the next request; their bytes answer 404.
The pointer answers `no_preview` if no eligible generation remains.

### Clock offset

The embargo depends on two clocks: the collector's (capture bounds) and the database's
(`first_published_at`, request-time eligibility). Node clocks are set in
`<private-node-repository>` and watched by the alert `WeatherNodeClockOffset`; there is no clock adapter.

- `skew_margin` is 30 s by default (`WEATHER_PREVIEW_SKEW_SECONDS` on the pipelines, ≥ 30). The
  database floor is fixed at 630 s; raising the margin only delays publication.
- **Collector clock ahead** of true time: capture bounds are later than reality, so frames
  publish later than needed. Safe; previews age toward stale.
- **Collector clock behind** true time: capture bounds are earlier than reality. The 30 s
  margin absorbs that much, so 600 s of real delay still holds. Beyond it the real delay
  shortens by the excess, because both the producer and the database judge eligibility from
  the collector's bounds. When `WeatherNodeClockOffset` fires for a collector node, raise
  `WEATHER_PREVIEW_SKEW_SECONDS` to at least the offset (Git, then Argo sync), or scale
  the pipelines to 0 until the node is fixed.
- **Database clock behind**: inserts fail the CHECK (`stage="catalog"` failures) and previews
  go `too_old`; nothing is published early.
- Future, reversed, unknown (`clock_discontinuity`) or wider-than-300 s bounds are never
  eligible.

| Metric | Meaning |
|---|---|
| `weather_preview_age_seconds{camera}` | Step-entry time minus the capture lower bound of the newest published preview, updated near the end of each step (`-1` until first loaded or published); healthy about 11–12 min. Retained for existing consumers; can freeze if the producer stalls |
| `weather_preview_capture_timestamp_seconds{camera}` | Unix seconds of the capture lower bound of the newest published preview, set after catalog commit or when loading the persisted generation. `-1` until a published generation is loaded or committed, including startup and never-published cameras. Only the bounded `camera` label; no generation or path labels |
| `weather_preview_generations_total{camera}` | Generations published (about one a minute) |
| `weather_preview_failures_total{camera,stage}` | `scan`, `derive`, `write` (immutable generation conflict), `catalog` (also exceptions while installing files), `cleanup` |
| `weather_preview_pointer_total{camera,state}` | Pointer responses by state |
| `weather_preview_embargo_violations_total{route}` | Rows the view admitted that the request-time re-check refused; always denied, so nothing is served before its embargo. A rare increment at an exact boundary is the two clock reads differing by microseconds; a steady rate means the view and `policy.py` disagree: investigate |
| `weather_preview_file_failures_total{reason}` | `missing`, `mismatch`, `timeout`, `busy`, `error` |
| `weather_media_*{route="preview"}` | The shared origin metrics for preview bytes |

Alert rules and the scrape are in `<private-monitoring-repository>` (#49).

### Detecting a stalled preview producer

The metrics server runs in its own thread. A producer awaiting a database or filesystem
operation can stop progressing while `/metrics` still answers and
`weather_preview_age_seconds` keeps its last healthy value. Use the monitoring clock and
the exported capture timestamp for independently ageing evidence:

```promql
(time() - weather_preview_capture_timestamp_seconds > 1800)
  and (weather_preview_capture_timestamp_seconds >= 0)
```

Healthy capture age is about 11–12 minutes; 1800 seconds matches the pointer's unavailable
boundary. Handle negative values (unknown or never published) and absent series separately,
with a startup allowance. The timestamp is capture time, not publication, scrape or loop time.
It stays fixed when publication stops, including while cleanup is stalled; a refused or failed
publication cannot advance it. On process restart it begins at `-1`, then reloads the persisted
capture bound even if that capture is already stale. If no catalog row remains, it stays `-1`
until a successful publication. Within one process, cleanup does not erase the last known
capture time. This is publication freshness, not proof that the files are readable or the
preview is still eligible; retain pointer, file-failure and scrape-availability monitoring.

When this evidence ages while the old age gauge stays fixed, check the affected pipeline's
producer failures, catalog access and staging-share health. Prove the failure synthetically;
do not stop live previews to exercise an alert. Release through the generated application
image pin, then check a bounded scrape for every configured camera. Roll back
[as for any image](deploy.md#rollback-and-recovery); the previous age gauge remains available, but timestamp-based rules must
account for the new metric becoming absent on rollback.

### A stalled database connection

A database server that disappears without closing its connections leaves them open on the pipeline's
side. An answer that never comes then holds a pooled connection, and the part of the pipeline that
waits for it (rendering, previews or staging cleanup, each on its own) stops while the others go on and
`/metrics` still answers. One healthy signal therefore says nothing about the other two.

The pipelines, the API and its editor, the `scheduler` and `intel` limit this themselves (`command_timeout`
in `app/weather/db/connection.py`). The receiver and one-off commands keep the defaults, and so do two
more, which have outer deadlines of their own instead: each stage and each cycle of
[`media-maintenance`](#maintenance-results-and-deadlines) has a time budget, and `weather-preview`
gives each catalog read 2.5 seconds. For the services with this limit:

- TCP keepalive ends a wait on a server that is gone after about a minute. The server does the same for a
  client that is gone, so its session does not keep the cleanup lock.
- A single answer may take at most 60 s in the pipelines and the `scheduler`, 70 s in `intel` and 15 s in the
  API, each above that service's own statement timeout (`DATABASE_ANSWER_SECONDS`). The connection is then closed, and
  the pool replaces every older connection before its next use. The step fails, is counted and logged as
  `TimeoutError`, and is tried again by its normal loop. A commit whose answer was lost is treated as
  after any lost connection.

Encodes and share reads run between statements and are not limited, and a pipeline is not restarted. The
`scheduler` and `intel` also have a liveness probe on their loop's heartbeat.
After a failover each part should advance again within a few minutes. Check all three for every camera:

```promql
time() - weather_pipeline_rendered_through_timestamp_seconds
time() - weather_preview_capture_timestamp_seconds
time() - weather_staging_cleanup_last_success_timestamp_seconds
```

Healthy values are below about 20, 13 and 6 minutes. If one keeps growing while the database is healthy,
compare the pipeline's open database sockets with the server's sessions, then restart only that camera's
Deployment (`Recreate`, so there is never a second writer). Sealed input stays on staging until it is
rendered; never delete it by hand.

## Reconcile

```sh
weather media reconcile
```

Run it from a pod with both bucket keys and Garage egress, such as a pipeline pod.
It is idempotent and prints counts:

- `committed`: a pending intent older than 10 minutes that is still valid (its
  objects read back, it holds the newest fence, its deadline hasn't passed and
  the revision still matches) is committed through the same fenced commit.
  Younger intents are left to their publishers. Ten minutes leaves recovery time before
  the poster publisher's 20-minute deadline and the video, hourly and keogram publishers'
  one-hour deadlines. A stalled publisher may race recovery; the normal fence and revision
  checks still apply. Stills are never committed without their selection row.
- `orphaned`: any other stale intent is marked `orphan` with a fixed reason:
  `superseded`, `deadline`, `revision_conflict`, `withdrawn`,
  `private_reference`, `missing_object` (absent), `object_mismatch` (present
  with other bytes) or `still_selection` (a still commits only with its selection, #38). Orphans are reported, never deleted here. #19's GC may
  delete an orphan's object only after the grace period, and only when no
  `media_asset` row **and no pending intent's manifest** references the key:
  a retry can share a key with an orphaned attempt and commit it later.
- `sidecars_restored`: the current sidecar of any video or keogram that is
  missing from `weather-media` is re-uploaded from its inline catalog copy and
  read back, only while its asset is `available` and not withdrawn. Candidates are
  read in keyset pages. Immediately before PUT, repair takes the publisher's object-key
  lock, checks durable delete fences, rechecks eligibility under an asset row lock, and
  commits a durable `object_put` attempt in that same transaction. No lock is held during
  the PUT. An expiry or withdrawal that lands meanwhile only marks the row; GC and purge
  refuse the key until the PUT is answered. Expired, collected,
  unavailable and withdrawn assets are not revived from stale inline copies. Busy
  keys, unresolved deletes and permanent purge fences skip repair and increment
  `weather_publish_delete_blocked_total`; repair never clears a delete fence.
- `multipart_aborted`: incomplete multipart uploads older than 6 hours are
  aborted in both buckets. Counted only after an acknowledged 200/204 response or
  404 (already absent). A timeout or rejected abort is never counted as success.
- `errors`: failed intent readbacks, sidecar repairs (including a corrupt inline copy),
  multipart listings or aborts. Each isolated failure increments
  `weather_publish_reconcile_errors_total{stage}` with the fixed stage `intent`,
  `sidecar`, `multipart_list` or `multipart_abort`; independent items and buckets continue.

If Garage is unreachable, the reconciler decides nothing for the affected item and
retries on the next run. An abort retry names the same upload ID and cannot delete a
completed object or another upload. Publisher cleanup uses the same best-effort abort;
its failure does not replace the original upload exception or cancellation. Expected
orphan outcomes, such as an expired intent, are not operational errors.

### Maintenance results and deadlines

`weather media reconcile` and `weather media gc` print their complete JSON counts to
stdout, including partial successes, then exit **2** when `errors` is nonzero, with a
short explanation on stderr. Clean results and successful dry runs exit **0**; a GC or
purge safety refusal still exits **3**. Store/database failures that abort the command
can exit without a result; missing JSON is not a successful empty pass.

A runner must retain the counts even on failure, propagate nonzero exit status (also
through logging pipelines), and mark a pass failed when a directly called function
returns nonzero `errors`. Only a complete error-free pass updates last-success time.
Metrics here live in the calling process. The scheduled media-maintenance process below
keeps its metrics server running between passes; short-lived CLI metrics cannot be scraped
after exit.

Give each pass an outer deadline and record timeout/cancellation as failure, not success
or zero candidates. Object-store calls have a 10-second connect and 60-second operation
timeout; these are per network operation, not a whole-pass bound. Choose the runner's
bound to fit its batch and cadence, leaving time to reconcile intents between their
10-minute grace and the shortest 20-minute publication deadline. Cancellation propagates;
do not extend intent deadlines or shorten grace to hide a backlog.

Later passes may retry stale multipart aborts. An uncertain **object DELETE** is different:
its durable fence survives timeout/cancellation and must never be cleared or retried to
infer completion. Check `weather_object_delete_unresolved` as well as each pass's errors;
a later pass can report zero new errors while an earlier delete remains quarantined.
See [unresolved object deletion](#unresolved-object-deletion). The scheduled workload runs
intent recovery and explicit previews; retention expiry and destructive GC remain disabled.

### Scheduled media maintenance

`python -m weather.publish.maintenance` is a long-lived process separate from the camera
pipelines and job scheduler. `deploy/k8s/media-maintenance/` declares its Deployment,
ServiceAccount and NetworkPolicy. It runs **one replica with `Recreate`**, so old and new
processes cannot overlap during rollout. It was staged at zero replicas until the app image
contained the entry point; zero replicas remains the way to stop maintenance.
It mounts the worker database credentials, CA and the same two per-bucket writer keys as
the pipelines, plus a 64 MiB temporary directory. It has no staging volume or camera access.
Resource requests are 100m CPU / 128 MiB, with limits 500m / 256 MiB.

Each cycle runs intent-only reconciliation, then calls expiry and GC for `weather-media`
and `weather-originals` with explicit `dry_run=True`, and finally samples the oldest
pending-intent age. Cycles run sequentially on a 120-second start-to-start cadence, with
no overlapping passes. The 90-second pass budget reserves 60 seconds for reconciliation
and 7.5 seconds each for expiry, each bucket's GC inventory and pending-age observation.
A stage failure or timeout leaves the later stages their own budgets. Database statements
have a 5-second timeout. An enclosing 90-second cycle deadline also bounds total work;
timeout cancellation unwinds the active operation before another cycle can begin. A cycle
is successful only if all five stages complete without errors. Intent recovery uses the same
readback, immutable deadline, fencing and
still-selection checks as the CLI. It can commit recoverable intents or mark stale ones
orphan; it does not extend their deadlines. This scheduled mode skips the full sidecar
scan/repair and all multipart listing/abort work. Full `weather media reconcile` remains
an operator command with the broader behavior described above.

The deployment explicitly keeps `WEATHER_RETENTION_ENABLED`,
`WEATHER_HOURLY_ARCHIVE_DELETION_ENABLED` and `WEATHER_GC_ENABLED` at `false`. The runner's
explicit dry runs provide an additional bound: changing those flags alone does not enable
expiry or deletion in this process. GC candidate counts are inventories, not deletion
authorization. Explicit GC dry runs skip the recovery-window guard because they cannot
write; every write-capable GC invocation still requires configured recovery windows, even
when its feature flags are false.
The existing GC candidate queries still exclude class `original` while the hourly archive
deletion flag is false: a zero count for `weather-originals` is not proof of an empty
bucket or of no aged originals.

| Configuration | Manifest value | Purpose |
|---|---|---|
| `WEATHER_MEDIA_MAINTENANCE_INTERVAL_SECONDS` | 120 | Start-to-start cycle cadence; at most 300 seconds |
| `WEATHER_MEDIA_MAINTENANCE_PASS_TIMEOUT_SECONDS` | 90 | Total stage budget: two-thirds for reconciliation, one-twelfth for each of four read-only stages; must be positive and less than the interval |
| `METRICS_PORT` | 9000 | Long-lived `/metrics` listener |
| `WEATHER_RECOVERY_PITR_WINDOW_DAYS` | ConfigMap `weather-database-policy`, `recovery.pitr_window_days` | Declared database recovery window |
| `WEATHER_GC_GRACE_DAYS` | Same ConfigMap, `recovery.media_gc_grace_days` | GC candidate grace period |
| `WEATHER_RECOVERY_B2_VERSION_RETENTION_DAYS` | Unset | Actual custody version-retention window must be verified and configured before write-capable GC |

The ConfigMap does not supply the B2 version-retention value. An off-site copy's freshness
target is not a version-retention guarantee, and must not be substituted for one. The dry-run
workload can run without this value; that says nothing about readiness to delete media.

**Re-enablement after a pause:** the workload is enabled at one replica in the root
kustomization. Before restoring that replica through Git, verify image/schema compatibility,
required mounts, database and Garage connectivity, and the external monitoring scrape and
failure/freshness alerts. The NetworkPolicy admits metrics from `observability`, DNS, CNPG
and the existing Garage HTTPS route only. No scrape or alert rule is installed by this
manifest. Retain all three false flags. This adds no media product, capture cadence or
retained media bytes.

**Verify:** inspect the running image and replica count, then scrape `/metrics` from the
running process. Readiness checks only that listener, not maintenance success. Observe
successive completed cycles, oldest pending-intent age, per-stage results and candidate
counts for both buckets. Confirm no expiry or deletion results increase. A failure or
timeout must not advance the affected stage's last-success timestamp; a healthy listener
alone is insufficient.

| Metric | Meaning and action |
|---|---|
| `weather_media_maintenance_passes_total{stage,result}` | Stage outcomes: `success`, `error`, `timeout`, `cancelled`; failures/timeouts require investigation even when the pod is Ready |
| `weather_media_maintenance_last_attempt_timestamp_seconds{stage}` | Last attempt; stale values mean the loop is not advancing |
| `weather_media_maintenance_last_success_timestamp_seconds{stage}` | Last fully successful stage; partial results are not success |
| `weather_media_maintenance_duration_seconds{stage}` | Stage runtime; investigate repeated deadline exhaustion before pending intents lose their recovery window |

Stages are `reconcile`, `expire`, `gc_media`, `gc_originals` and `pending`, plus `cycle` for
the enclosing deadline and overall result. The process also
exposes the existing publication and lifecycle metrics, including candidate inventories,
unresolved deletion fences and unresolved uploads. A failed pending-age observation removes the age sample rather
than presenting a stale value as current. Check logs for stage failures without copying object keys or
private operational details into public reports.

**Rollback:** set the Deployment back to zero replicas through Git and confirm its pod
exits. Preserve catalog rows, media and unresolved deletion fences. No database downgrade
or storage cleanup is part of disabling this runner. Investigate failures before restarting;
keep every publisher compatible with the durable deletion fence.

## Hourly originals and comparison stills

#38. Code: `app/weather/stills/` (policy, sanitizer, catalog) and the pipeline's hourly pass
`app/weather/pipeline/hourly.py`; schema `0009_stills`; API `/api/v1/stills`; web `/stills/`
and the day page.

- **Selection** (`nearest-half-hour/v1`). Per camera and UTC hour slot, among the hour's
  eligible captures (known timing, native geometry, commissioned settings, then a clean decode
  by the pinned FFmpeg of bytes that still match the sealed manifest), the source time nearest
  `slot start + 30 min` wins; ties go to the earlier source time, then the attempt ID. Within
  60 s is `on_target`, otherwise the hour's nearest is `off_target` with its exact offset
  (`offset_us`). No eligible capture is `missing` (`no_capture` or `no_eligible_capture`,
  with per-reason rejection counts). Only source time decides membership: a capture never
  fills another hour.
- **When.** Each pipeline loop selects up to two slots of the last 12 h, oldest first, that
  ended at least `max_lag + chunk_seconds + 60 s` ago (about 2 min) and have no active
  selection, re-reading the sealed chunks, so a restart selects the same capture. A chunk that
  fails to read, an FFmpeg timeout or a decode that exits cleanly but reports errors defers the
  slot (only a failed decode is a persisted `decode` reject). A slot still unselected after
  12 h is recorded `missing`/`selection_expired` (while it is under 48 h old); older unselected
  slots the API reports as `missing`/`not_selected`. Backlog (#19): with budget left in a loop,
  slots older than 12 h (and under 14 days) for which a sealed hour directory is still on
  staging (that hour, or the one before: its chunks can hold the next hour's captures) and
  that have no row or only `selection_expired` are selected again, oldest first (a correction
  retires the expired revision; `withdrawn` and real outcomes are final), so an outage longer
  than 12 h never pins their input forever. A slot no current segment covers is recorded
  `missing`/`no_segment` before any decode (terminal: nothing could bind it).
  `weather_stills_backlog_slots{camera}` counts the rest every loop (-1 if the share cannot be
  listed).
- **Archive.** One still product (`<camera>`, `YYYY-MM-DDTHH:00Z`) through the publisher:
  role `original` is the TAR member's exact bytes (EXIF included) in private
  `weather-originals`, roles `still`, `still_960`, `still_480`, `still_webp`, `still_webp960`,
  `still_webp480` are the sanitized derivatives in `weather-media`. The `archival_still` row
  (source chunk and member, source time and capture upper bound, segment and solar cycle,
  size, SHA-256, geometry, policy, retain-until date) commits in the same transaction as the
  publication. A crash before that commit leaves only a pending intent and content-addressed
  objects; the reconciler never commits a still intent bare (it orphans it, `superseded` or
  `still_selection`), and the rerun commits exactly one active selection. A missing slot is a
  database-only row.
- **Dusk.** The winner binds to the current #15 segment that contains its source time, so an
  hour straddling civil twilight may archive a daytime or an overnight capture. No segment yet
  (schedule not frozen) retries (`stage="bind"`).
- **Derivatives** (`sanitized-still/v1`, mask policy `none/v1`): re-encoded from the decoded
  pixels, full view, JPEG and WebP at 1920, 960 and 480 px wide (never upscaled), the poster
  encoder settings. Each is scanned before upload: any EXIF, XMP, IPTC, ICC, comment, GPS or
  unknown segment refuses the still.
- **Embargo.** `public_not_before = capture upper bound + 630 s` on the publication and every
  derivative; `public_api.stills` also requires `source_ts + 630 s` and `capture_upper + 630 s`
  to have passed. A late fallback captured in an hour's last 10 minutes appears only then.
- **Corrections.** `weather.stills.catalog.record` with a different outcome retires the active
  revision (`active=false`, `retired_at`) and its derivatives (`retired`) and adds the next
  revision; retirement is one-way (trigger). The retired original stays archived.
- **Retention.** Five years (`retain_until`, `RETENTION_YEARS`), independent of video. Video
  expiry or withdrawal never touches a still: no still FK points at a video, and a video
  withdrawal withdraws only video and keogram assets. No deletion job is enabled.
- **Withdraw.** `weather media withdraw <asset_id>` on a derivative tombstones that hour's still
  product: the API lists the slot as `withdrawn` with no images, and it is never republished.
- **Media origin gate.** `0009_stills` redefines `public_api.assets` so a `still` image is
  served only while its derivative row is `published`, its selection is active and its still
  is not tombstoned. Withdrawing one image therefore removes all six, and a correction removes
  the retired images, from the next request on.

| Metric | Meaning and action |
|---|---|
| `weather_stills_slots_total{camera,state}` | Slots finalized as `on_target`, `off_target` or `missing` |
| `weather_stills_archived_total{camera}` | Originals archived, read back and committed with their derivatives |
| `weather_stills_pending_slots{camera}` | Closed slots of the last 12 h without a selection; expected slots = finalized + pending |
| `weather_stills_oldest_pending_seconds{camera}` | Above 30 min: check `weather_stills_failures_total` and the pipeline log |
| `weather_stills_failures_total{camera,stage}` | `select` (unreadable chunk, decode), `bind` (no segment), `archive` (Garage, commit), `catalog` (database); the slot retries with backoff |

```sql
-- As weather_worker: one camera's selections for a calendar day.
SELECT slot_starts_at,revision,state,reason,offset_us,segment_kind FROM weather.archival_still
 WHERE camera_id='skycam_east' AND active AND local_date='2026-11-01' ORDER BY slot_starts_at;
```

```sh
curl -s 'https://weather.vallery.net/api/v1/stills?date=2026-11-01&camera=skycam_east' \
  | jq '.items[] | {slot_id, local_label, state, reason, offset_seconds, images: (.images|length)}'
```

## Sealed-chunk validation retries

The chunk index treats its first validation failure as provisional. Rendering and hourly
selection defer through the existing unreadable-input path until a later refresh rereads
the chunk. Retrying on the next refresh, rather than immediately, gives a transient read or
client cache a chance to recover; it does not guarantee a cache refresh. A successful read
clears the provisional failure. I/O errors remain retryable and do not consume the validation
retry. A second validation failure makes the rejection final for that index's lifetime, so
a damaged chunk cannot indefinitely block rendering. Restarting the process rebuilds the index.

| Metric | Meaning |
| --- | --- |
| `weather_pipeline_invalid_chunks_total{camera}` | Chunks finally rejected after two validation failures on separate refreshes, counted once per index lifetime. Initialized to zero at pipeline startup; a restart can count a retained damaged chunk again. An increase means input was omitted: investigate the staging reads and chunk validation. |

A final rejection does not quarantine the input or change cleanup eligibility. Cleanup
independently inventories chunk headers and manifests and checks the catalog release
conditions. If it can read that chunk successfully, it may eventually delete it after those
conditions pass even though the renderer omitted its frames. Invalid input that cleanup
cannot inventory is handled by the existing unindexed/orphan rules below.

### Frames that fail verification

`read_frame` checks each frame's length and SHA-256 against the sealed manifest when a film
block or an hourly choice uses it. A mismatch, or a missing or unreadable member, is not a
verdict at once, because neither decision is made again:

1. The frame is read a second time immediately, after this node's cached pages of the chunk
   are dropped, so that the bytes come from the share.
2. If that fails too, the block or the hourly choice is deferred to a later loop through the
   usual backoff (`error=FrameDeferred`, `detail=frame_verify` in a segment's retry event).
   The same pass also reads the block's other frames, or the captures before the hourly
   fallback, so that all the damaged ones known by then share one deferral.
3. If the next pass fails its two reads as well, the verdict `changed` is final: the film goes
   on without the frame, and the hourly choice takes the next capture or records the slot
   missing.

Films and stills count their passes separately. An I/O error always defers and uses up no
pass. A frame defers each product at most once per process, and a segment's backoff starts
again after every durable block, so damage cannot block a segment or a slot for ever; a restart forgets the failed passes and allows one more deferral.
Previews do not use this retry: they choose a new capture on their next tick.

| Metric | Meaning and action |
| --- | --- |
| `weather_pipeline_frame_verify_failures_total{camera,product}` | Reads that failed the check, `product` `film` or `still`. An increase while the next metric stays flat is a transient fault that the retry repaired; one that keeps rising points at the node's memory, its network path or the share. |
| `weather_pipeline_frames_lost_total{camera,product}` | Final losses, counted once per decision, when the block is durable or the hourly selection is recorded. For a film it counts the segment's own slots with the verdict `changed`, those judged only by its last block included. A frame captured just after a segment boundary can therefore count once in each of the two films. |

**After a final loss.** A durable block and a recorded selection are not made again, so the
frame stays out. The rest of the film is unaffected: the slot counts as rejected `changed` in
the render result and lowers slot coverage. The chunk is not quarantined, and cleanup deletes
it under the usual conditions. Look for the cause, not the frame: compare the time with
`weather_pipeline_block_readback_failures_total`, `weather_pipeline_invalid_chunks_total` and
the other cameras. Losses on one camera only point at its chunks or its pipeline's node;
losses on all three point at the share.

## Staging cleanup and pressure

`app/weather/scheduler/cleanup.py` (#19) runs inside each `pipeline-<camera>` pod
(as UID 1025 / GID 100, the share owner). Each pipeline pod mounts only its own camera's
`sealed/`, `tmp/`, `render/` and `previews/` subPaths. Preview readers mount only `previews/`
read-only ([previews](#previews)); collectors also mount staging. The
scheduler and the api never mount NFS. Each pass works on its own camera only, holds a
per-camera advisory lock, and takes every age from the database clock.

### Capacity projection

Measured 2026-10-26 on the 300 GiB `weather-staging` share (NAS Volume 2), three cameras at 0.5 Hz:

| Input | Measured | Per day, three cameras |
|---|---|---|
| Raw sealed chunks | 50.0 GiB in 2,336 one-minute chunks for skycam_east, so about 21.9 MiB per chunk and 0.73 MiB per frame | about 95 GiB (31.5 GiB per camera) |
| Mezzanines (`render/`) | 2026-10-25 daytime 19.9–36.2 GiB per camera, overnight 8.2–9.6 GiB per camera | about 105–135 GiB |
| Previews, `tmp/` | under 0.1 GiB | negligible |

- **Without cleanup:** about 200–230 GiB a day. The share went from 0% to 90% in about 36 hours, and at 90% the collectors refuse every capture until it falls below 75% (2026-10-26 08:50–16:30Z, no frames).
- **With cleanup:** a raw chunk goes once its slot window is in a durable mezzanine block, its hour's still is archived, its preview window has passed and its keogram bins are committed. That is usually under 3 hours behind capture, so about 12 GiB of raw input. A render directory goes once its segment publishes and reads back.
  - The peak comes as a daytime segment ends: its full mezzanine (up to about 36 GiB per camera, about 110 GiB for three) plus the overnight segment rendering behind it plus raw input. That is about 150–160 GiB, or 50–55% of the share.
  - That leaves 65–110 GiB before the 75% and 90% marks, which is 8–13 hours of growth with no cleanup. `WeatherStagingCleanupStale` (30 minutes) fires long before that.
- **NAS Volume 2:** the share oscillates between about 20 and 160 GiB a day instead of filling to its 300 GiB quota. Its worst case is about 140 GiB less than the 2026-10-26 incident (270 GiB).

**Restarts and pass scheduling (#146).**
- **The chunk index reads headers and the manifest only** (`read_chunk(hash_frames=False)`).
  `read_frame` re-verifies each frame's SHA-256 when it uses it, so a corrupt body becomes a
  per-slot `changed` reject, after [a bounded retry](#frames-that-fail-verification), instead
  of rejecting its whole chunk. Before, a restart re-hashed
  every staged frame (about one hour-directory a minute over NFS, about 40 minutes for 41 h
  of backlog), and rendering and cleanup waited the whole time.
- **A due cleanup pass runs as a background task,** one at a time. The render loop only
  checks pressure (the 97% render stop) and never waits for an inventory or deletion pass.
- **Cleanup and the pressure level tick on their own loop** (every 10 s, beside the render
  loop and the preview producer). A segment finalize encodes inside one render-loop step for
  up to about 80 minutes; when housekeeping ticked from that loop, no pass ran for the whole
  encode and `WeatherStagingCleanupStale` fired after each dusk and dawn finalize (2026-11-05).
- **`WeatherStagingChunkNotDeleted` goes pending briefly every hour.** Its gauge is the age
  since the chunk's slot-window end, and the oldest chunk of an hour becomes deletable only
  once that hour's still is archived, at about 3,700-4,200 s. The next pass (at most 5 minutes
  later) deletes it, inside the rule's 15-minute `for`. A firing alert means passes stopped.

**What may go.** Catalog rows decide. A sealed chunk is deleted only when every
condition holds; a kept chunk reports the first unmet one:

| Condition | Holds when | Wired by |
|---|---|---|
| `config` | The chunk header's cadence, phase and geometry equal the pipeline's. A `capture.json` mismatch makes every frame a `settings` reject, and the renderer's slates must never release the input | here |
| `mezzanine` | Every current segment whose read range `[starts_at − lag, ends_at)` overlaps the chunk has `mezzanine_through` (a slot key) at or past the chunk's slot-window end, or a complete mezzanine, and the frozen schedule covers the range. A dusk-spanning chunk waits for both segments | here |
| `keogram` | Its keogram bins are committed: every current segment its frames can belong to has released its slot window (the keogram stage commits a block's bins before the block becomes durable, and the release point only passes durable blocks) or has a final keogram (bins deleted), over a schedule that covers the range | here (`keogram_committed`, #37) |
| `hourly` | Every UTC hour slot the chunk's frames can be selected for has an active `archival_still`: archived with its still publication committed (read back first) and its original asset still `available`, or `missing` for lack of input (`no_capture`, `no_eligible_capture`). `selection_expired` (no selection ran for 12 h, e.g. a Garage or pipeline outage) keeps the chunk until the hourly backlog re-selects the slot from its sealed input (the 48 h pinned alert fires meanwhile) | here, against #38's `archival_still` |
| `preview` | Its newest capture is more than 1,800 s plus one refresh (`WEATHER_CLEANUP_PREVIEW_REFRESH_SECONDS`, 60) old | here (#39's window) |

Both feature conditions are registered in `cleanup.CONDITION_QUERIES` (`keogram_committed`,
`hourly_finalized`), so neither can be waived: a vacuous mode for a registered query fails
start-up, and the rule evaluates a wired condition regardless. `config`, `mezzanine`,
`hourly`, `keogram` and `preview` are all required.

Released input is gone for good, so the release point is tied to the blocks on disk:
`segment.mezzanine_recipe` records the recipe whose durable blocks `mezzanine_through`
describes, a renderer of another recipe cannot advance it, and a renderer whose durable blocks
(listed with errors raised, never silently empty) are behind it refuses to render and counts
`weather_pipeline_release_incidents_total`. A durable block is never replaced. Change the
recipe or correct a segment only before the segment starts: a mid-segment change makes that
segment stuck (below), never a re-render of deleted input.

**Stuck segments.** A segment with a release point stays active until it finalizes. It is
stuck when it cannot: a release incident (blocks behind the release point, or another recipe),
a complete mezzanine whose publish keeps failing, or a superseded revision (`current=false`)
the pipeline no longer selects. `weather_staging_oldest_unfinalized_segment_seconds` (age past
its end) and `weather_staging_unfinalized_render_bytes` show it; its render directory and,
for a current segment, its unreleased input stay on staging. Resolve it:

1. Find it: `SELECT id,camera_id,cycle_date,kind,revision,current,state,reason,
   mezzanine_through,ends_at FROM weather.segment WHERE finalized_at IS NULL AND
   mezzanine_through IS NOT NULL AND ends_at < now() - interval '13 hours';` and the
   pipeline's `weather_pipeline_failures_total{stage}` and log for its camera.
2. Publish failing (`stage="publish"`/`"catalog"`): fix the cause (Garage, the writer key, a
   revision conflict); the pipeline retries every 30 min at most and publishes it.
3. `stage="prepare"` with `error=BlocksChanged`: one block no longer matches its recorded
   `mkv_sha256`. Its input is already released, so the changed block is the best that is left.
   1. **Stop that camera's pipeline first,** through Git, and wait until its pod is gone. Add
      `replicas: [{name: pipeline-<camera>, count: 0}]` to `deploy/k8s/kustomization.yaml`; the
      checks refuse a zero in the Deployment itself. The pipeline must not run: it writes the same directory. The collector goes on; watch the
      [runway](#capacity-projection).
   2. From a disposable Job with the camera's staging mounted, hash every `blocks/NNNNN.mkv` at a
      paced rate against its `.json`. Copy the pair that differs, both files unchanged, to a place
      outside `sealed/`, `tmp/` and `render/`, which cleanup never visits, and compare the copies' hashes. **Keep this
      original for good.**
   3. Look for a copy of the block with the recorded SHA-256, in a snapshot or backup of the share.
      Only that proves the original. Put it back with `render.durable_write`, and go to step 5.
   4. Without one, decode the block (`weather.pipeline.ffmpeg.damaged_frame`) and look at its
      frames. This shows whether the block can be used, **not** that it is the original: a changed
      picture can decode without an error. Where a frame is damaged, rebuild the block with only
      that frame marked as a slate, which the gap fill interpolates. Then write the hash of the
      block that you use into the `.json` with `render.durable_write`, and record in the task that
      this block of the film is **not proven**, with both hashes. When in doubt, leave the segment
      stuck and ask the maintainer.
   5. Touch the `.mkv`, because a changed `.json` alone is not noticed, and start the pipeline
      again. Never delete a block: every later block would be rendered again from input that is
      gone.
4. Cannot complete (a release incident or a superseded revision), and only on Jason's
   instruction, since its unpublished frames are given up: from the camera's pipeline pod,
   `weather pipeline abandon <segment_id> --actor jason`. It is recorded
   `unavailable`/`abandoned` and finalized, with the actor in `render_result` (only a segment
   that has ended); the next cleanup pass releases its chunks and
   its render directory through the normal audited path. Record it in the task or pull request for the incident.

Also removed, with the same audit row: other incarnations' `tmp/<camera>/` files whose
slot-window end and mtime are both older than `WEATHER_CLEANUP_TMP_HOURS` (6; a live writer
seals within 300 s and appends every cadence), and `render/<camera>/<segment>-<recipe>/`
directories once their segment is finalized with its three renditions committed (the publisher
read every byte back first) or finalized `unavailable` (the pipeline's terminal verdict:
insufficient coverage, withdrawn, revision conflict). An unfinalized directory whose segment
has a release point (`mezzanine_through`) is never deleted, however late: its blocks may be
the only copy of input cleanup already removed. Such a segment stays active in the pipeline
past `LATE_RENDER` until the renderer completes it from what is still on staging (gaps become
slates) and publishes it as a partial or unavailable video over the deadline placeholder;
then the normal rules release its chunks and directory. A segment the pipeline never started
leaves at most an empty directory, removed 13 h after its end (12 h plus an hour for the pod's
clock). Empty sealed hour directories go when both the hour and the directory are older than
the tmp age.

**Abandoned render directories and orphan files.** Two stale sweeps run after the rules above,
behind their own switch `WEATHER_CLEANUP_STALE_ENABLED` (default `false`: every pass evaluates,
logs and exports them and deletes nothing; deletion also needs `WEATHER_CLEANUP_ENABLED`).

- *Abandoned render directory.* A started, unfinished segment keeps the directory for its
  release point's recipe. If that recipe is unknown it keeps every recipe directory. This
  protection also applies to a superseded revision until finalization or explicit abandonment
  as described under stuck segments. Among the remaining directories, the sweep considers
  only those no job can open again. The segment row may be absent (`no_segment`), the
  revision superseded (`superseded`), the release point tied to another recipe
  (`other_recipe`), or the segment finalized without three committed renditions
  (`unpublished`, for example a withdrawn video, which never publishes again). A current
  segment that `active()` still selects (scheduled,
  processing, started, or within 13 h of its end) is never abandoned, however idle: resolve
  it as a stuck segment above. It is counted once nothing under it (directories and files)
  has changed for `WEATHER_CLEANUP_ABANDONED_IDLE_HOURS` (13, and never less: `LATE_RENDER`
  12 h plus the 1 h clock margin, against a longest write-free pipeline step of about 80
  minutes, a finalize encode), and deleted `WEATHER_CLEANUP_ABANDONED_GRACE_HOURS` (24)
  later, 37 h after its last write. Its audit row has class `render` and reason
  `abandoned_<reason>`, or class `orphan` when no segment row exists. A segment row left
  unfinalized keeps `WeatherStagingSegmentStuck` firing until it is abandoned as above.
- *Orphan file.* A regular file that no catalog row can ever cover, older than
  `WEATHER_CLEANUP_ORPHAN_DAYS` (2) by mtime and, under `sealed/`, by hour directory name: in
  a sealed hour, a name that is not a chunk name, or a `.tar` that the inventory read and
  rejected in this pass and that has no chunk header at all; in `tmp/<camera>/`, a name that
  is not a collector's tmp file (those follow the tmp age). A well-formed chunk is never an
  orphan, whatever its camera or schema (it stays unindexed evidence), nor is a dot file
  (`.nfs*` belongs to an open handle), a symlink or a directory. The collector writes in
  `tmp/` and renames into `sealed/` only after the fsync, and the inventory reads every
  uncatalogued name on every pass, so a just-sealed chunk is never a candidate. The header is
  checked again just before the unlink. Audit class `orphan`, reason `orphan`.

At most `WEATHER_CLEANUP_STALE_MAX_PER_PASS` (20) targets are deleted per pass across both
sweeps; the rest wait for the next pass (`stale_deferred`). Each candidate logs one
`staging_abandoned_render` line (camera, directory, reason, bytes, idle hours, action) or
`staging_orphan` line (camera, area, bytes, action), where action is `grace`, `dry_run`,
`deferred`, `deleted` or `kept`.

Mezzanine bytes per released input byte are not yet measured; the throughput Job
([pipeline](pipeline.md#throughput-check)) is where to record them. Watch
`weather_staging_bytes{class="render"}` against `{class="sealed"}` and
`weather_staging_pinned_bytes` meanwhile.

**How.** Each deletion is two-phase: a `staging_deletion` row (name, manifest sha256, size,
reason) commits first, then the unlink, then `unlinked_at`. Before acting, the name is
re-validated against its class pattern and camera (also a CHECK in the table) and no path
component may be a symlink. The pass counts each refused unsafe row (`unsafe_target`).
The next pass retries interrupted deletions under their original rules, once they are known to
be [replicated](#deletion-decisions-and-replication). A missing file needs no unlink. The chunk check compares the manifest sha256 and size before the decision and
again before the unlink. It keeps the chunk if either differs. The chunk rule skips files
without a catalog row (unreadable, invalid, another camera's, unknown names).
`weather_staging_unindexed_files` counts them, and
only the orphan sweep above may remove the ones that are not chunks at all. `staging_chunk` rows
stay as metadata (`deleted`, or `missing` when a file vanished without a decision). An I/O
error on the soft mount aborts the pass (nothing is ever inferred from a failed listing) and
the next pass retries.

**Interrupted stale sweeps.** Migration 0022 adds two nullable digests alongside the chunk
manifest. Only due targets inside the pass budget are hashed, including retries.
`stale_sha256` covers the path and its parent directories' identities, every child name and type,
file contents, device and inode, ownership, size, and modification and change times. A tree
is streamed once per attempt. A standalone file is hashed again after the rename because the
rename changes its own change time. Account for this read traffic when setting the pass limit.

A pending row must qualify in the current inventory and match its original decision, including
the segment and reason. The pass checks both switches, database time and current catalog state
again before claiming the target and before removal. It walks real directories by descriptor
and rejects links, special files, changed entries and incomplete checks. When a leaf is
missing, the pass compares `stale_parent_sha256` against the original path and every parent
device and inode below staging. Only an exact match with no claim settles the decision
(`stale_absent`) without crediting a deletion. A legacy row without proof remains pending.
Never backfill a digest from the current occupant of a name.

The camera directories are mounted as subpaths. A restart can change the container-local
parent inode, and a reschedule can change the mount device number. Even if the same files
remain, the pass refuses replay and absence settlement when that identity changes. Investigate
these refusals as possible replacements.

The pass renames the target inside a new private sibling directory
`.cleanup-<decision UUID without hyphens>/item` and verifies what actually moved. Only that
private item can be removed. An interruption or a changed target can leave this directory
behind. On `weather_staging_cleanup_failures_total{stage="stale_refused"}` or a sustained
`stale_refused` pass count, turn off the stale switch, inspect pending rows and check for
these directories. Preserve the row, any claim and any successor. Establish ownership and
compare the contents with a verified copy before recovery. Restore to a separate unused
location first. Never move a claim over a successor or clear an audit row to force a retry.

**Rollback after 0022.** Turn off `WEATHER_CLEANUP_STALE_ENABLED` and verify the stale
cleanup gauge is zero on every pipeline. Keep the guarded image while preparing a forward fix.
An image from before 0022 is no way back, also not with
[the hook held at the newer image](deploy.md#roll-back-across-a-migration): its cleanup has no
replay guard. Retain 0022, both columns and the guard in the replacement build. Promote its
digest and verify the migration hook completes, the database revision is at the expected head
and the pipelines are ready. Never downgrade the database or bypass the hook.

Check for pending decisions with this read-only query.

```sql
SELECT count(*) FROM weather.staging_deletion
WHERE unlinked_at IS NULL AND (class = 'orphan' OR reason LIKE 'abandoned_%');
```

If a forward fix must restore legacy cleanup code, disable **all** cleanup before it rolls.
Legacy code replays these rows even with the stale switch off. Keep cleanup disabled until the
guard returns and watch staging space meanwhile. The guarded image can still perform ordinary
chunk, collector tmp and completed render cleanup with just the stale switch off.

**Configuration** (pipeline Deployments):

| Variable | Default | Meaning |
|---|---|---|
| `WEATHER_CLEANUP_ENABLED` | `false` (deployed `true` since 2026-10-26) | Delete; otherwise every pass is a dry run that inventories, evaluates and exports metrics |
| `WEATHER_CLEANUP_INTERVAL_SECONDS` | 300 | Pass interval at normal pressure |
| `WEATHER_CLEANUP_TMP_HOURS` | 6 | Age of another incarnation's tmp file before removal |
| `WEATHER_CLEANUP_KEOGRAM`, `_HOURLY` | `required` | `vacuous` waives an unwired feature's condition; both queries are registered, so `vacuous` fails start-up |
| `WEATHER_CLEANUP_BATCH` | 2000 | New chunks inventoried per pass |
| `WEATHER_CLEANUP_STALE_ENABLED` | `false` (deployed `true`, #434) | Delete abandoned render directories and orphan files; otherwise they are only reported |
| `WEATHER_CLEANUP_ABANDONED_IDLE_HOURS` | 13 (minimum 13) | Idle age after which a render directory no job can open is abandoned |
| `WEATHER_CLEANUP_ABANDONED_GRACE_HOURS` | 24 | Further wait before an abandoned directory is deleted |
| `WEATHER_CLEANUP_ORPHAN_DAYS` | 2 | Age of an orphan file before removal |
| `WEATHER_CLEANUP_STALE_MAX_PER_PASS` | 20 | Stale deletions per pass, both sweeps together |

**Watermarks** (`scheduler/pressure.py`): `statvfs` on `/staging/sealed/<camera>` (the
share's quota), the same ratio the collectors compute.

| Level | At | Effect |
|---|---|---|
| alert | ≥ 70 % | Metrics only |
| urgent | ≥ 85 % | Cleanup runs ahead of rendering at most once a minute (instead of every 5 minutes); render-directory sizes are cached by directory mtime and their segment states read in one query; `optional_allowed()` is false, so no optional re-render or reanalysis may start (none exists yet) |
| stop | ≥ 90 % | The collectors stop writing JPEG payloads on their own statvfs check and record `staging_full` gaps ([capture](capture.md)). The pipeline keeps rendering, which is what releases input |
| render stop | ≥ 97 % | The pipeline adds no mezzanine blocks (`weather_pipeline_pressure_paused_total`) but still finalizes complete mezzanines, whose directories cleanup then frees; it resumes below 97 % |
| resume | < 75 % | Urgent and stop hold until occupancy is below 75 % and the last cleanup pass succeeded |

The stop level holds whether or not any cleanup condition is wired or cleanup is enabled:
the collectors' check is their own, and the pipeline's pause reads only statvfs. The pipeline
pauses new mezzanine blocks at 97 %. Collectors stop JPEG payload writes at 90 %;
in-flight writes and finalization can still consume space. Both keogram and hourly
conditions are registered and required; neither may be waived to release input.
Pressure changes only what runs first. It never relaxes a condition, so no pinned input is
ever deleted to make room. Unresolved input older than 48 h is an incident
(`WeatherStagingChunkPinned`), never authority to delete.

**Check and run by hand.** Inside the camera's pipeline pod:

```sh
kubectl --context vallery -n weather exec deploy/pipeline-skycam-east -- \
  weather staging cleanup --camera skycam_east --dry-run
```

It prints counts: `inventoried`, `eligible`, `pinned_<condition>`, `unindexed`, `tmp_stale`,
`render_eligible`, `render_abandoned` (`_due`, `_bytes`), `orphan` (`orphan_bytes`),
`stale_deferred`, and `deleted_*` when enabled. Without `--dry-run` it deletes only if
`WEATHER_CLEANUP_ENABLED` is true. Never delete sealed input by hand: a chunk pinned by
`mezzanine` is renderer input. When `unindexed` grows, list the files in the camera's sealed
directory and investigate (an invalid chunk is kept as evidence); remove one only on Jason's
instruction.

| Metric | Meaning and action |
|---|---|
| `weather_staging_ratio{camera}`, `weather_staging_watermark_level{camera}` | Occupancy and level (0–3) seen by each pipeline; -1 when statvfs fails |
| `weather_staging_bytes{camera,class}` | `sealed` (inventoried), `tmp`, `render` bytes after confirmed removals. Refused targets stay counted. An unlink error interrupts the pass and leaves that class at its last completed reading. |
| `weather_staging_chunks{camera,condition}` | Present chunks: `eligible` or the first unmet condition |
| `weather_staging_oldest_eligible_chunk_seconds{camera}` | Above 1 h with cleanup enabled: passes are failing; check `weather_staging_cleanup_failures_total` |
| `weather_staging_oldest_pinned_chunk_seconds{camera,condition}` | Above 48 h: the named product is stuck (a stopped pipeline, a missing schedule, an unwired feature) |
| `weather_staging_pinned_bytes{camera,condition}` | Bytes kept by each condition: alert on its growth before the 90 % stop |
| `weather_staging_oldest_unfinalized_segment_seconds{camera}`, `weather_staging_unfinalized_render_bytes{camera}` | A started segment that has not finalized (see stuck segments); `WeatherStagingSegmentStuck` above 6 h |
| `weather_staging_unindexed_files{camera}` | Sealed files no row covers; never deleted |
| `weather_staging_deletions_total{camera,class}` | `chunk`, `tmp`, `render`, `orphan` deletions |
| `weather_staging_abandoned_render_dirs{camera}`, `weather_staging_abandoned_render_bytes{camera}` | Abandoned render directories still present (in grace, due, or waiting for the switch) |
| `weather_staging_orphan_files{camera}`, `weather_staging_orphan_bytes{camera}` | Orphan files past the orphan age still present |
| `weather_staging_stale_cleanup_enabled{camera}` | 1 when the stale sweeps delete |
| `weather_staging_cleanup_failures_total{camera,stage}` | `scan`, `identity`, `unlink`, `unsafe_target`, `stale_refused`, `statvfs`, `durability` ([pending decisions not replicated](#deletion-decisions-and-replication)), `pass`. A `statvfs` failure also logs `staging_statvfs_failed` (camera, `error` type, `errno` name; `TimeoutError` with no errno is the 30 s wait), at most once per camera per 5 minutes: `{namespace="weather"} \|= "staging_statvfs_failed"` in Loki |
| `weather_staging_cleanup_last_success_timestamp_seconds{camera}`, `weather_staging_cleanup_enabled{camera}` | Pass freshness and mode |

Metrics: `weather_pipeline_index_ready_seconds{camera}` (start until the first loop that had
segments had indexed and rendered, without that loop's finalize of segments that completed while
the pod was down; the target is under 120 s), `weather_pipeline_first_loop_seconds{camera}` (the
whole first loop, finalize included), `weather_pipeline_first_loop_phase_seconds{camera,phase}`
(the first loop split into `schedule`, `renderer`, `refresh`, `render`, `finalize` and `failed`,
also logged as `phase_*` fields on the `index_ready` line), `weather_pipeline_first_refresh_seconds{camera,part}`
(the refresh split into `listing`, the sealed-hour scandir, and `headers`, chunk parsing, #146) and `weather_staging_cleanup_pass_seconds{camera}` (the last
complete pass; target under 600 s).

### Deletion decisions and replication

A commit waits until a standby has it. When that wait ends early (no standby answers within the
60 s limit, or the wait is cancelled on the server), the decision is visible on the primary but
perhaps nowhere else, and a failover could drop it. A file removed on such a decision would be
missing without a record. Both commits involved therefore count only when a standby has
acknowledged them, and PostgreSQL's warning that a wait was cancelled counts as a failure:

- **A new decision** that is not acknowledged ends the pass before its file is touched.
- **Pending decisions** are first written again, unchanged, in one commit for the whole pass. A
  standby that acknowledges that commit also has every earlier one. Only then may a retry act, and
  every check of the retry still applies. No pending decision, a dry run, or stale decisions while
  their switch is off: no write.
- **A decision that a failover dropped** is not acted on (`decision_absent` in the pass report). Its
  file is judged again by the normal rules.

This is as strong as the cluster's own setting (`dataDurability: required`, any one standby, see
[database](database.md)). It changes no replication setting.

*Signal.* `weather_staging_cleanup_failures_total{stage="durability"}` (and `pass`) rises once per
pass, the log says `Pending staging deletions not confirmed durable, files kept`, and
`weather_staging_cleanup_last_success_timestamp_seconds` stands still, so `WeatherStagingCleanupStale`
fires after 30 minutes. A new decision that is not acknowledged counts under `pass` only.

*Recovery.* Restore a streaming standby ([database](database.md)); the next pass then finishes the
pending deletions by itself. Until then staging grows; collection stops at 90 %. Never
clear a pending row, remove its file by hand or relax replication to get cleanup going.

*Rollback.* Go back to the older image ([how](deploy.md#rollback-and-recovery)). This check has no migration of its own, and pending rows keep their meaning. The
older image retries pending rows without this check, so first see that a standby is streaming.

## Object lifecycle

`app/weather/scheduler/lifecycle.py` (#19). Every state change and deletion appends an
`object_event` row (`unavailable`, `expired`, `gc_deleted`, `gc_kept`, `purged`, with reason and actor);
`media_asset.state_changed_at` dates the change.

### Reconcile objects

```sh
weather reconcile-objects --bucket weather-media [--rate 20] [--max-missing-ratio 0.05]
```

Run it after any restore, from a pod holding that bucket's key (a pipeline pod for
`weather-media` or `weather-originals`; `media-maintenance` holds both keys too). It HEADs
every `available` asset of the bucket in keyset pages, at most `--rate` per second, and marks
a missing or wrong-size object `unavailable`. Circuit breaker: the bucket must exist, every
row is checked before any is marked, and if more than `--max-missing-ratio` of them are
missing it marks nothing and exits 3 (`weather_reconcile_aborts_total`). That is usually a
wrong endpoint, key or bucket; rerun with a higher ratio only after confirming a real loss. The public views then hide it, and a video
missing a rendition lists as `unavailable` / `media_unavailable`. It prints `checked`,
`present`, `missing`, `marked_unavailable` and `errors`; a store error decides nothing for
that object. Rerunning is idempotent. An object restored later stays `unavailable` until a
republish of the same bytes (the catalog revives it after readback). Metrics:
`weather_reconcile_missing_objects{bucket}`, `weather_reconcile_marked_unavailable_total`.

### Retention expiry

```sh
weather media expire [--dry-run]
```

Expiry only tombstones (`state = 'expired'`), never deletes bytes. It always lists both rules'
candidates (`candidates` by `rule:class`) and applies only the enabled ones:

| Rule | Flag (default false) | Expires |
|---|---|---|
| video | `WEATHER_RETENTION_ENABLED`, `WEATHER_RETENTION_VIDEO_DAYS` (365) | Videos, posters and sidecars of video publications whose cycle date is older |
| hourly | `WEATHER_HOURLY_ARCHIVE_DELETION_ENABLED`, `WEATHER_HOURLY_ARCHIVE_RETENTION_YEARS` (5) | Stills, originals and keograms whose America/Denver calendar date is older |

An asset that an unexpired product also publishes is kept. Video expiry never touches stills,
events, `weather_day` or slot rows. Both flags are off; enabling them is planned work, tracked outside this repository. #38 extends the hourly rule
to its slot rows. Metric: `weather_expiry_candidates{rule}`.

Favorites, private notes and chosen poster frames are editorial metadata, **not retention
pins**. The same video age rule applies to edited and unedited videos, including a manually
chosen poster and all older publication revisions. Expiry preserves the video and editorial
history rows (favorite, note and frame choice included), but does not promise their media
will remain playable. A chosen poster shared with an unexpired publication stays under the
shared-asset rule above. This keeps the finite video retention policy independent of edits;
the editor's favorite control is not an archive or backup control.

### Media bucket capacity

The quota of `weather-media` is 1,099.5 GB (1 TiB). The plan keeps the steady state below 80% of
it (880 GB). Videos level off after 455 days: 365 days of retention plus the 90-day GC grace.
Stills and keograms are kept for five years, so they level off only after 1,916 days. This
holds only when expiry and GC run: with both off, every product grows without end.

Measured from the catalog on 2026-12-25 (217.0 GB, equal to the bucket's own figure):

| Product | GB a day, last 7 days | GB a day, last 14 days | Steady state at CRF 20 | At CRF 30 (since 2026-12) |
|---|---|---|---|---|
| Video, `native` | 2.70 | 2.65 | 1,431 GB | 304 GB |
| Video, `web` | 0.45 | 0.45 | 257 GB | 257 GB |
| Video, `mobile` | 0.13 | 0.13 | 73 GB | 73 GB |
| Posters and sidecars | 0.01 | 0.01 | 3 GB | 3 GB |
| Stills | 0.08 | 0.08 | 152 GB | 152 GB |
| Keograms | 0.004 | 0.003 | 7 GB | 7 GB |
| Total | 3.37 | 3.33 | 1,924 GB, 175% | 796 GB, 72% |

A daytime hour costs about three times as many bytes as a night hour, so a winter week understates
the year. The steady states use the measured bytes per hour of day and of night with the year's
mean civil day of 13.1 hours. No summer has been measured yet: the plan stays below 80% while
videos are up to 13% larger than projected. Repeat the measurement in July.

The native ratio comes from 27 daytime and 6 night samples of all three cameras: CRF 30 needs 21
to 24% of the bytes of CRF 20 by day and 15 to 19% by night. In the native video fine sensor grain
is gone and a dark night sky is slightly softer; CRF 32 showed blocks there. `web` and `mobile`,
which the player chooses by itself, are unchanged. Posters are taken from the native video. Videos
published before the change keep their files.

### Orphan and tombstone GC

```sh
weather media gc --bucket weather-media [--dry-run]
```

GC deletes only bytes no restorable catalog state references: keys of `orphan` upload intents
resolved more than `WEATHER_GC_GRACE_DAYS` (90) ago, and `expired` assets tombstoned more than
grace ago. It keeps a key any `media_asset` row, pending or committed intent, or orphan still
inside grace names, and any key with an [unresolved upload](#unresolved-object-uploads). Under a per-object-key transaction lock, GC re-checks eligibility and
commits an unresolved `weather.object_delete` attempt **before** sending one DELETE. The
publisher checks this durable fence at intent registration and at the commit gate, including
kept roles and duplicate retries. A busy key or an unresolved delete raises
`DeleteBlocked` (`object_delete_blocked`) promptly; publication does not wait for the HTTP
request. A failed store delete increments `errors` and `weather_gc_errors_total{bucket}`;
other keys continue, but that key remains quarantined and is never automatically retried.
The CLI prints these partial counts before exiting 2; see
[maintenance results and deadlines](#maintenance-results-and-deadlines).
Only the original sender's successful DELETE response allows a final transaction to append
`gc_deleted` and mark the exact attempt complete atomically. A crash after DELETE but before
that transaction leaves a truthful unresolved attempt, not a fabricated success. No publisher
can intervene before the success audit commits and the fence is released.
A key referenced again after the initial scan is kept and gets `gc_kept` (reported under the
legacy count name `kept_after_audit`), without a false `gc_deleted` row.
An upload registered after acknowledged deletion sees the key gone and re-uploads,
so byte-identical content may be published again (the asset revives after readback) and is a
GC candidate again from its next tombstone; purged bytes never revive. A write-capable
invocation **refuses** (exit 3)
unless
`WEATHER_RECOVERY_PITR_WINDOW_DAYS` (7, ConfigMap `weather-database-policy`) and
`WEATHER_RECOVERY_B2_VERSION_RETENTION_DAYS` (the version retention of the storage owner's custody copy) are
set and grace ≥ max(both) + 7 days. Originals need `WEATHER_HOURLY_ARCHIVE_DELETION_ENABLED`.
With `WEATHER_GC_ENABLED` false (the default) it only counts candidates but still applies
the recovery-window guard unless explicit `--dry-run` was requested. Explicit dry runs
cannot write and may inventory with unknown recovery windows; they do not prove deletion
safety. The enabled media-maintenance workload schedules explicit dry runs for both buckets;
metrics `weather_gc_candidates`,
`weather_gc_deletions_total`, `weather_gc_errors_total{bucket}`, `weather_gc_refusals_total{reason}`.

### Unresolved object deletion

Migration `0024_object_delete` adds the durable attempt history. `started_at` means the
decision committed, not that a request was certainly sent; `completed_at` means the original
successful response and its success audit were committed. An uncertain decision-commit
response sends no request. An uncertain completion-commit response never resends DELETE.
Timeouts, cancellation, lost connections, process loss and database failures all leave the
key fenced if completion has not committed. Restarting the scheduler preserves that fence.

`weather_object_delete_unresolved{bucket}` is refreshed from the database on every guarded
GC pass, including dry runs; it includes purge attempts. It counts in-flight as well as
stranded attempts. A persistent nonzero value warrants investigation.
`weather_publish_delete_blocked_total` counts publication refusals (including short lock
contention). Inspect durable state without touching media:

```sql
SELECT id,bucket,object_key,action,reason,actor,started_at
FROM weather.object_delete WHERE completed_at IS NULL ORDER BY started_at;
```

Do not clear a fence because time passed, the client exited, HEAD says absent, or another
DELETE succeeded. None proves that the original server-side request cannot finish later.
The normal completion proof is the terminal successful response to that **same** request.
After it is lost, this release provides no automatic or operator force-clear command: keep
the key quarantined. Establishing recovery requires proof that the original sender cannot
send later and all relevant proxy/store work has completed or been drained, then a separately
reviewed recovery that preserves the uncertain attempt history and verifies the bytes.
Never backfill a deletion-success event from current absence alone. Other keys continue to
publish, but byte-identical content using the unresolved key is refused until recovery.

During rollout or rollback, keep destructive GC disabled and run no purge. Every publisher,
repair process and one-off CLI must use the fenced version before deletion can be enabled;
older images ignore this new table. Roll back only while deletion is disabled, and
[across the migration](deploy.md#roll-back-across-a-migration); the expand-only migration remains. If any unresolved attempts exist, do not roll publishers
back to an unfenced version. After restoring an earlier database, also establish that no
pre-restore destructive requests remain in flight before starting publishers.

### Unresolved object uploads

A client that times out, is cancelled or loses its database session does not stop a PUT that
the store has already accepted. If a DELETE finished first, the late PUT would put the object
back. Migration `0025_object_put` therefore records every publisher and repair PUT. Every
writer of a catalogued key must pass `publisher.put_fence` to `ObjectStore.put`.

- The attempt commits under the object-key lock before the request. A deletion decision takes
  the same lock, so one of them always sees the other: an unresolved delete refuses the PUT
  (`DeleteBlocked`), and an unresolved PUT makes GC skip the key and purge refuse with
  `put_unresolved` (exit 3).
- `acknowledged`: the store answered 200 or 412. `refused`: no connection was made, or the
  store answered 400, 401, 403, 404, 411 or 413. Both release the key at once.
- Anything else leaves `completed_at` NULL: a read or write timeout, 408, 5xx, a proxy's own
  status, cancellation, or loss of the process or database before the settlement commits.
  No timeout, restart, HEAD, later successful PUT or reconciliation pass ever settles it.
- An unresolved upload blocks only deletion of that key. Publishing, retries and serving
  continue, so it is not urgent. Failed multipart parts are not recorded: only the completion
  can create the object.

`weather_object_put_unresolved{bucket}` is refreshed from the database by every GC pass, the
scheduled dry runs included. It counts uploads in flight too, so only a value that stays
above zero for 30 minutes means a stranded attempt. It stays there until somebody settles the
attempt, so watch for a further rise as well.
`weather_publish_put_uncertain_total{class}` counts them in the process that lost the answer.
Inspect them without touching media:

```sql
SELECT id,bucket,object_key,started_at
FROM weather.object_put WHERE completed_at IS NULL ORDER BY started_at;
```

To settle an attempt, prove that its request can no longer finish. All of these must hold:

1. Every process that could have sent it has exited. The row does not name the sender. This
   query finds the cameras that published these bytes. A repair writes no intent, so for a
   `sidecar/` key also prove it for every process that ran full reconciliation, one-off CLI
   runs included, whatever the query returns.

   ```sql
   SELECT DISTINCT i.product,i.camera_id,i.created_at FROM weather.upload_intent i,
     jsonb_array_elements(i.manifest->'objects') o
   WHERE o->>'sha256' = '<sha256 in object_key>' ORDER BY i.created_at;
   ```

   The old container must be confirmed stopped. A newer pod is not enough when the old one was
   force-deleted or its node was unreachable.
2. Every proxy and object-store process that could still hold the request has restarted, or
   was drained of it, after `started_at` and after the sender exited.

The object's presence or absence proves neither. Then settle exactly the reviewed IDs with the
worker role, and record the evidence and the IDs with the maintenance record:

```sql
UPDATE weather.object_put SET completed_at=clock_timestamp(),outcome='reviewed'
WHERE id='<reviewed id>' AND completed_at IS NULL;
```

Rows are never deleted. If the proof is missing, leave the attempt: it only keeps bytes longer.

Uploads sent by images older than this migration have no attempt. Before deletion is first
enabled, and again after a rollback to such an image or a database restore to an earlier point,
meet both conditions above for every sender of that period. Roll back only while deletion is
disabled, and [across the migration](deploy.md#roll-back-across-a-migration); the table stays. Older images ignore it, so run no purge from one.

### Hard purge

Third-party privacy can override grace, **only on Jason's explicit instruction**:

1. Withdraw the video or asset first (above), so it already answers 404.
2. Drain publishers and their outstanding uploads for these bytes first. A pending intent
   makes purge refuse with `pending_upload`; orphaning an intent is not proof its uploader
   stopped. An upload without a terminal answer makes it refuse with `put_unresolved`; settle
   it as [above](#unresolved-object-uploads) before purging.
   From a pod holding the bucket's key:

   ```sh
   weather media purge <asset_id> --bucket weather-media \
     --reason third_party_privacy --actor jason
   ```

   It sets the asset `unavailable` and commits a permanent reuse prohibition in
   `object_delete` with the reason and actor, then sends one DELETE. Only acknowledged
   completion appends `purged`. A failed or interrupted request keeps its unresolved fence;
   rerunning refuses with `delete_unresolved` and sends nothing. A completed purge rerun is
   a no-op. Both the new purge decisions and historical `purged` events prohibit publication.
   An original
   (private) needs no withdrawal; run it in a pipeline pod with the originals key.
   A recent original may still be inside a sealed staging chunk (`archival_still.chunk`,
   `member`) until cleanup releases it. To remove it now, from the camera's pipeline pod:
   `weather staging cleanup --camera <id> --dry-run` to see whether the chunk is already
   eligible: then the next pass deletes it. If not, ask for **every** segment that can still read
   it. A chunk at dusk or dawn belongs to two:

   ```sql
   WITH c AS (SELECT camera_id,window_start,window_end,
       window_end + interval '6 seconds' AS read_end
     FROM weather.staging_chunk WHERE name='<sealed/camera/hour/file.tar>' AND state='present')
   SELECT s.cycle_date,s.kind,s.revision,s.starts_at,s.ends_at,
     s.starts_at <= c.window_start AS covers_start,s.ends_at >= c.read_end AS covers_end,
     (s.finalized_at IS NOT NULL OR s.mezzanine_durable_at IS NOT NULL
       OR coalesce(s.mezzanine_through >= least(c.window_end,s.ends_at),false)) AS released
   FROM c JOIN weather.segment s ON s.current AND s.camera_id=c.camera_id
     AND s.starts_at < c.read_end AND s.ends_at > c.window_start
   ORDER BY s.starts_at;
   ```

   Delete `/staging/<name>` by hand only when every row says `released`, the first row has
   `covers_start`, the last has `covers_end` and each row starts where the one before it ends. No
   row, a gap or one `false` means that a film still needs the chunk: keep it, and ask again after
   that film is finished. The six seconds are the pipeline's `max_lag` at a cadence of 2 seconds.
   Record the result and the deletion in the task. The next pass marks the row `missing`.
3. Ask the storage owner to purge the same object key from the B2 custody mirror, including its
   hidden versions; Weather keys cannot. If a strict retention lock applies, ask for the object
   to be hidden immediately: the hidden versions cannot be removed before their locks expire,
   even by the account owner. Lifecycle cleanup normally removes them about 45 days after
   hiding. Record hiding and confirmed removal separately. Database backups hold only the
   catalog row, never the bytes.
4. Record the instruction, the asset id and the command result in the task that asked for
   it.

## Failure isolation

Each camera's pipeline publishes its own products. A failure (Garage error,
readback mismatch, conflict or a refused commit) is raised for that product
only. It leaves no catalog rows and no incomplete multipart upload, and other
cameras keep publishing.

## Metrics

| Metric | Meaning and action |
|---|---|
| `weather_publish_attempts_total{product,camera}` | Publish attempts |
| `weather_publish_failures_total{product,camera,reason}` | Failed attempts. `object_conflict`: an existing object differs from its key. Investigate; never delete it to make room. `readback`: a stored object doesn't match. `store`: Garage error. `superseded`, `revision_conflict`, `withdrawn`, `deadline`, `private_reference`: refused commits. `product_changed`: a prepared film file changed on staging; nothing was uploaded and the film is prepared again |
| `weather_publish_readback_failures_total{class}` | HEAD or GET-and-hash mismatches |
| `weather_publish_objects_total{class}`, `weather_publish_bytes_total{class}` | Objects and bytes uploaded and read back |
| `weather_publish_orphans_total{reason}` | Intents the reconciler marked orphan |
| `weather_publish_reconciled_total{action}` | Reconciler commits, restored sidecars, aborted multipart uploads |
| `weather_publish_put_uncertain_total{class}` | PUTs that ended without a terminal answer. See [unresolved object uploads](#unresolved-object-uploads) |
| `weather_object_put_unresolved{bucket}` | Durable uploads without a terminal answer; deletion of those keys is refused. Above zero for 30 minutes: follow the same section |
| `weather_publish_oldest_pending_seconds` | Oldest uncommitted intent, a ready but unpublished product; set by each reconcile run |

Alert rules and the scrape are in `<private-monitoring-repository>` (#49).

## Network

`deploy/k8s/pipeline/network-policy.yaml` gives pipeline pods DNS, CNPG and
HTTPS to the traefik-apps pods that serve `s3.vallery.net`, plus metrics
ingress from `observability`. The pipeline kustomization includes this policy and its
Deployments, and the root kustomization includes `pipeline`.

## Integration tests

`scripts/ci_integration.sh` starts a loopback, single-node Garage v2.3.0 next
to each disposable PostgreSQL, with both bucket names and one test key. The
checksum-pinned binary comes from `scripts/bootstrap_ci.py`. These tests run
only in-cluster on the self-hosted runners.
