# Timelapse pipeline

`app/weather/pipeline/` (#15) turns each camera's sealed capture chunks into one
timelapse per civil-twilight segment, and (#38) archives one private native original per UTC
hour with sanitized comparison stills ([hourly stills](media.md#hourly-originals-and-comparison-stills)): a frozen schedule, a streaming
observed-exposure renderer, a near-lossless mezzanine, three H.264 renditions,
posters, a sidecar and validation, published through #18
([media operations](media.md)). The three camera pipelines are enabled in
`deploy/k8s/pipeline/` and included in the root kustomization.

## Schedule and segment states

The scheduler's minute tick enqueues idempotent jobs:

| Key | Due | Effect |
|---|---|---|
| `schedule:<local date>` | at once | Freeze `solar_cycle` for today and the next 3 local days, plus 6 `segment` rows per cycle (3 cameras × daytime/overnight) |
| `finalize:<UTC hour of b>` | boundary b + 30 s | `scheduled` → `processing` for segments ending at b |
| `deadline:<UTC hour of b>` | b + 2 h | Each unfinished segment without a video gets a database-only `unavailable` video (reason `deadline_missed`, no assets) through #18's fenced commit, so `/api/v1/timelapses` shows it; then segment states follow the committed videos, and the rest become `unavailable`/`deadline_missed` |

Cycles are written once and never changed (`site`, `cycle_date` key; the
private site hash and Astral/tzdata versions are provenance only). A
recomputation that disagrees is counted (`weather_schedule_failures_total{reason="drift"}`)
and ignored. When a new day's recomputed dawn differs from the frozen previous
next dawn (a rotated `dawn_offset_seconds`, the move to the public schedule or a library upgrade), the new cycle
starts at the frozen next dawn and its allocation is recomputed from its real
lengths (`weather_schedule_anchored_total`); only a cycle that cannot start
there fails (`reason="discontinuity"`). Current segments of one camera can never
overlap (exclusion constraint). A clock correction is a new segment revision,
never an edit; sealed manifests never change.

Every camera gets its rows whether its pipeline runs or not, so a stopped
camera shows `unavailable`/`deadline_missed` in the public catalog two hours
after each boundary while the others publish. A pipeline that finishes later
(up to 12 h after the boundary, or after a lost acknowledgement) still
publishes: its video supersedes the placeholder as the next revision.

The pipeline sets `published` or `partial` (reason `partial_coverage` at
90–99% slot coverage, `low_coverage` at 50–90%) or `unavailable`
(`insufficient_coverage` below 50%, `no_exposure` if no frame passed the
exposure threshold), and stores the `RenderResult` in `segment.render_result`.

### The site Secret

The schedule reads Secret `weather-site` (key `site.json`, the `load_site`
JSON format, see [time model](time-model.md)) and plans every segment for the
[public point](time-model.md#public-schedule) with the Secret's dawn and dusk
offsets. It is mounted optionally at `/var/run/weather-site` in the scheduler. Without it the
scheduler still starts, but every `schedule:` job fails visibly:
`weather_schedule_site_configured` is 0,
`weather_schedule_failures_total{reason="site"}` grows, the log says
"Private site configuration unavailable" and the job ends `failed`. No cycle
is invented. Dawn and dusk offsets beyond ±3600 s are rejected. Create or
rotate the Secret in the encrypted Secret bundle (kept outside this repository), then restart `deploy/scheduler`; the
next tick freezes the missing days.

## Rendering

Recipe v2 (`recipe.py`): synthetic shutter 180° by default (270°/360°
selectable with `WEATHER_PIPELINE_SHUTTER_DEGREES`; a non-default angle or
threshold is a new recipe id and a new render directory), minimum exposure
coverage 0.25 inclusive, slot thresholds 99/90/50. Started segments retain their
recorded recipe; v1 uses 0.90 ([exposure recipes](media.md#exposure-recipe-v2-144)).

- **Time.** Segment `[a, b)` with N frames: output frame k is centred at
  `a + (k + ½)(b − a)/N` and shown at PTS `k/60`, all in rational arithmetic.
  A frame at b belongs to the next segment. No context crosses a segment.
- **Exposure.** Each capture at t supports
  `[max(t − d/2, midpoint to previous, a), min(t + d/2, midpoint to next, b))`
  (d = capture interval). Frame k averages, in linear light (float32, sRGB
  tables), every capture time-weighted by its overlap with the shutter
  `step·θ/360`. Coverage is that overlap over the intended width; below the recipe's threshold
  the mezzanine frame is the versioned slate (`flat-srgb-24/v1`) at its own PTS.
  Finalize replaces these slates in published renditions with cross-fades or labelled
  holds ([gap fill](media.md#gap-fill-in-published-renditions-144)); coverage still records
  the gaps. Time never compresses.
- **Intake.** Chunks are read strictly (`read_chunk`: frames plus
  `manifest.jsonl`, each member bound by length and sha256). Frames are keyed
  by #75's canonical grid slot. Per-slot rejects: `settings` (cadence/phase
  differ from `WEATHER_PIPELINE_CADENCE_MS`/`_PHASE_MS`), `unknown_timing` (no
  capture upper bound), `geometry`, `stale`, `changed` (size or hash differs
  from the sealed manifest) and `decode`. An I/O error on the share is never a
  verdict: the block aborts and retries. Slot coverage is by grid key, so a
  slot just before b whose capture landed at or after b counts for its own
  segment (the final block judges it) while its pixels belong to the next. Duplicates keep one attempt: verified > plausible >
  lower uncertainty > earlier. Gaps are grid slots with no accepted frame;
  collector loss records never remove a sealed frame.
- **Decode.** The collector does not decode (#75). Every accepted frame is
  decoded once by the pinned FFmpeg with bit-exact IDCT/scaling; a frame FFmpeg
  reports any error for is a per-slot `decode` reject, excluded from coverage
  and posters, and never aborts the segment.
- **Blocks.** Output frames render in blocks of at most 60 once
  `last shutter end + 2 intervals + chunk_seconds + 30 s` has passed. Chunks
  sealed later are counted in `weather_pipeline_late_frames_total` and not
  integrated. Each block is an intra-only `libx264rgb` QP 12 Matroska file
  plus JSON metadata (per-frame coverage and hash, slot verdicts, inputs, and
  the FFmpeg build and image that rendered it; a mezzanine resumed across an
  upgrade lists every build in `mezzanine_builds`), fsynced and renamed. Decoded frames do not depend on block size or restarts.
  Before a block is committed, the pipeline hashes the file it wrote, drops the node's cached pages,
  reads the block back from the staging share and compares the two. The strict decode then judges that
  stored copy, and its hash is the recorded `mkv_sha256`. A block that comes back with other bytes is
  discarded and rendered again while its source chunks still exist
  (`weather_pipeline_block_readback_failures_total`, log detail `block_readback`). The read-back adds one
  read of every mezzanine byte, right after it was written.

Each loop renders one segment's blocks one at a time for at most 30 s
(`RENDER_BUDGET_SECONDS`), then moves on and starts the next loop at once, so staging cleanup,
the watermark checks and the hourly pass keep running while a backlog catches up (#19).

## Late segment response

Check the latest published timelapse time for each affected camera. Compare
the last segment boundary with capture coverage and the pipeline's last
successful publish. For missing frames check capture first. If frames are
present, locate the stalled step in [Finalize and publish](#finalize-and-publish)
and check the writer's last error. Keep a single writer per camera. Confirm the
next segment publishes within two hours and the missed deadline count stops rising.

## Finalize and publish

When the last block is durable the pipeline sets `mezzanine_durable_at`,
moves the segment to `processing` and, in one FFmpeg run that also checks every block's hash (below), concatenates the
blocks and encodes `native` (source geometry, CRF 30), `web` (≤1920 wide, CRF
21) and `mobile` (≤1280 wide, CRF 23): H.264 High, yuv420p, BT.709 tags, even
dimensions, no upscaling, `setsar=1`, CFR 60, exactly N frames, no audio,
`+faststart`, track and movie timescales 60000. Validation parses the MP4
(both timescales, N samples of 1000 ticks, total N×1000, single edit, colour
tags, geometry, faststart) and fully decodes every frame at `k/60`; all three
must share one time map. Posters are the observed frame nearest the middle,
decoded from the validated native rendition, as JPEG and WebP at 1920, 960
and 480 wide (roles `poster`, `poster_960`, `poster_480`, `poster_webp`,
`poster_webp960`, `poster_webp480`); a poster is never a slate (known exactly
from the block metadata).

Finalize reads the mezzanine from the staging share once. Each block reaches the encoding FFmpeg
through its own pipe (`pipe:<fd>` entries in a concat list kept in the pod's local `/tmp`), and the
pipeline hashes the bytes as it feeds them (`HashedBlocks` in `finalize.py`). A block whose hash
differs from its recorded `mkv_sha256` stops the feed and kills FFmpeg; the partial renditions are
deleted and the segment fails with `BlocksChanged`, exactly as when the hashes were checked before
the encode, so a changed block is never published. If FFmpeg stops reading early (it failed, or
needed no more bytes), the blocks it did not read are still hashed before the failure is judged, so a
changed block is always reported as changed rather than as an encode error. The gap fill's mezzanine
reader is fed the same way.

After `BlocksChanged`, each scheduled retry checks the size and modification time of every
block. While those match the failed attempt, the worker reports the same prepare failure and
backs off without reading video. A stat error keeps the segment blocked. A change to either
field on any block lets the worker reload the block records and verify the bytes again.
The worker keeps this state in memory, so a restart also permits a fresh verification.
A repair that preserves both fields needs a restart for the worker to notice it.

The pipeline used to read the mezzanine twice: a separate hash pass, then the encode. That doubled
the largest read of the day (a daytime segment is tens of GB, and the three cameras reach their dusk
boundary within minutes of each other). The single read keeps the same pacing:
`WEATHER_PIPELINE_VERIFY_READ_MIBPS`. A pipe holds only kilobytes, so the read cannot run ahead of
the encoder. An unpaced read once reached 50 to 76 MB/s per camera, which slowed other writers on
the same storage. Before each block the rate is raised just enough to finish the remaining bytes by
`WEATHER_PIPELINE_VERIFY_BUDGET_MINUTES` after the segment boundary, but never above the camera's
ceiling (`VERIFY_CEILING_MIBPS` in `worker.py`: 23 MiB/s for `frontyard_1`, 16 for each skycam). The
ceiling also holds once the budget is spent (a finalize that starts late, after a restart or a
weather-source outage).

The ceilings are fixed shares of one total, so the pipelines need not know about each other. A
restart during finalize starts its read again from the first block, and a release restarts all
three: without ceilings each one would raise its own rate, and together they could pass 60 MB/s. The
shares add up to 57.7 MB/s; the rest of the 60 MB/s (five-minute mean) is for catching up after a
stall, at most 5 seconds' worth (`PACE_CREDIT_SECONDS` in `render.py`). Raise one share only by
lowering another. With December's largest segments (about 50 GB for `frontyard_1`, 29 GB for a
skycam) and 6 minutes for what follows the read, a finalize that starts up to 79 minutes
(`frontyard_1`) or 85 minutes (skycams) after the boundary still meets the two-hour deadline. A
later start, or a larger segment, publishes late instead of reading faster.

The Deployments set 8 MiB/s and 75 minutes; the defaults are 16 MiB/s and 45 minutes. The pipelines
have no CPU limit (#434), so the encoder reads as fast as the cap allows: at 16 MiB/s the three
cameras read 53 MB/s together in the half hour after dusk (2026-12-22), against 45 to 48 MB/s on
most evenings with the former limit of 4 cores. At 8 MiB/s a winter day segment of 24 to 28 GiB
takes 50 to 60 minutes. The largest one (46 GiB) needs about 11.5 MiB/s to meet the budget. Together
the three read about 29 MB/s, and the last film is ready about 80 minutes after the boundary.

The encode runs during the read and ends a few minutes after it, inside the two-hour publication
deadline. `weather_pipeline_verify_read_bytes_total` and
`weather_pipeline_verify_paced_seconds_total` show the read's rate and how long it waited.

Finalize is the pipeline's memory peak: the rendition FFmpeg (about 2.6 GiB, mostly the three
x264 encoders) plus, for a segment with gaps, the mezzanine reader that feeds the gap fill.
Two settings bound it without changing a byte (#371): every finalize decode (mezzanine,
rendition validation, poster frame) runs at most four H.264 decoder threads (`DECODE_THREADS`;
automatic means one frame thread per visible CPU, up to 16, each holding 4096×1856 frames), and
every FFmpeg starts with `MALLOC_MMAP_THRESHOLD_` fixed at 1 MiB (`MALLOC_ENV`), so freed frame
buffers return to the system instead of staying in glibc's per-thread heaps.

The sidecar carries the exact time map, slot and per-frame exposure coverage,
gap ranges, rendition geometry, provenance (recipe, FFmpeg build, image digest,
input-manifest hash) and a `weather` block: #14's on-read aggregates over
`[a, b)` (`summary.py`; temperature, humidity, wind, gust, direction, rain,
pressure, irradiance, UV, lightning). A failed telemetry read is retried; only
after an hour past the boundary does the sidecar record `weather: null`. It
never names a frame hash, camera address, coordinate or credential.
`public_not_before = max(b, latest capture upper bound) + 630 s`.

`result.json` (RenderResult, sidecar, file list) is written last, after every
output validated, and contains no wall-clock time. A restart reuses it and
publishes with the expected revision recorded in it, so a kill between
validation and publish, between staging and commit, or between publish and the
segment update, still commits exactly one publication. If the catalog moved
under it: a deadline placeholder is superseded (the new expected revision is
written to `result.json` first); any other content is terminal for that
result (`unavailable`, reason `revision_conflict`). A failing segment backs off
from 10 s doubling to 30 min, so it never starves the camera's live segment.

## Keograms

Keograms (#37, `keogram.py`, `keogram_publish.py`) come from the same decode as the video.

- **Bins.** Each segment `[a, b)` has 1,440 equal elapsed-UTC bins,
  `[a + i(b − a)/1440, a + (i + 1)(b − a)/1440)`, in integer microseconds. A frame belongs to
  the segment the renderer gives it (a capture exactly at dusk is overnight) and only to the
  bin holding its source time; no bin borrows a neighbour's capture. Each bin keeps the
  accepted capture nearest its midpoint; ties go to the earlier capture, then the lower
  capture ID.
- **Column.** The camera's region (below) averaged across its width in linear light: #15's
  sRGB transfer as exact 16-bit linear integers, so the result is the same in any order and on
  any node. The spatial axis is at most 512 px (box-averaged) and never upscaled.
- **Streaming.** The renderer calls the keogram stage for every accepted owned frame; before a
  block becomes durable its bins are merged into `keogram_bin` (a stored bin is only replaced
  by a better capture), so a raw chunk's keogram duty is done with its block (#19). Only lost
  connectivity (`OperationalError`, an invalidated connection, a timeout or `OSError`) defers
  the block; any other database error (asyncpg reports data errors as a plain `DBAPIError`)
  or an extraction error fails only the keogram, and the video carries on.
- **Boundary.** After the segment's video is finalized, the keogram is assembled from the
  stored bins alone (the raw chunks may be gone): a 1,440 × ≤512 PNG (column i is bin i, time
  left to right, missing bins as a checkered grey gap column `checker-64-112-4px/v1`) and a
  360-wide thumbnail, plus a sidecar with the bin map, per-bin capture times, gaps, lineage
  digest (bins and capture times only), coverage, recipe and region. They publish through #18
  as product `keogram` (roles `keogram`, `keogram_thumb`, `sidecar`) with
  `public_not_before = max(b, newest bin capture upper bound, rounded up to the microsecond)
  + 630 s`. Once the commit
  returns the read-back assets, the segment's `keogram_bin` rows are deleted in the same
  transaction that records the status.
- **Status** per segment in `weather.keogram`, created `pending` when the schedule freezes the
  segment: `published` (every bin observed), `partial` (reason `gaps`), `unavailable`
  (`no_observations`, `withdrawn`, or `deadline_missed`: the deadline job marks a segment that
  never rendered a block, as it does its video, and a late render revives it) or `failed` (`extraction`, `store`,
  `region_changed`, `region_config`, `superseded` for a segment a clock correction replaced,
  `publish_failed` after 3 non-transient errors a minute apart). A film still rendering after
  12 hours keeps its pending keogram and bins until finalization; no deadline publishes an
  incomplete image while blocks can still arrive. Transport and database connectivity errors,
  object-store timeouts, throttling and server errors, missing-object readback and publication
  revision/fence races retry without consuming that three-error budget. Permanent errors end
  automatic publication but retain any bins for recovery, including when a product is
  withdrawn or superseded. Only a verified successful publication automatically deletes bins.
  The twelve-row work batch excludes unfinished current films and orders by least recently
  attempted, so an old failing publication or sidecar cannot starve new work.
  The video never waits for its keogram: it publishes with
  `"keogram": {"state": "pending"}` in its sidecar, and the final status follows as a
  sidecar-only video revision once the keogram's embargo has lapsed. Withdrawing any keogram
  file withdraws the keogram: `public_api.assets` then serves none of its files. Keograms
  follow the stills lifecycle, not the video expiry.

### Retained keogram recovery

Inspect `weather.keogram` joined to `weather.segment` and `weather.keogram_bin` by
`segment_id`: state/reason, attempts, film finalization, bin count and sum of
`octet_length(strip)`. The existing `weather_pipeline_failures_total{stage="keogram"}`
counts retry failures; `weather_pipeline_keograms_total{state="failed"}` counts terminal
failures. Investigate retained rows alongside those metrics and database capacity.

At the maximum geometry, one segment retains at most `1440 * 512 * 3 = 2,211,840`
strip bytes. Six segment revisions per day (two per camera, without clock-correction
revisions) add at most **0.01236 GiB/day** of strip payload during a complete publication
outage, plus database row/index and backup
overhead. Normal successful publication adds no retained daily growth. Failed rows have
no automatic expiry; they need repair or an explicit disposition, not a storage-age purge.
Each additional retained revision adds up to **0.00206 GiB** of strip payload.

To retry a repaired terminal failure, first confirm its exact segment and current revision,
that its recorded region and bins are usable, and that it is not withdrawn. With that
camera's single writer stopped, set only that row to `state='pending', reason=NULL,
attempts=0, video_synced=false, updated_at=clock_timestamp()`. Keep `expected_revision`
for acknowledgement-loss/idempotency recovery; revision conflicts reset it themselves.
Resume the writer: a finalized film publishes on the next sweep; an unfinished film waits.
Do not revive a superseded or withdrawn product by changing catalog fences or tombstones.
If a person gives up the image, mark that exact row `failed` with reason
`operator_abandoned` and `video_synced=false`; this stops attempts without deleting data.
Deleting bins is a separate, explicit data-disposal operation requiring a verified restorable
copy or the data owner's decision. Old `deadline_missed` rows whose bins were already deleted
cannot be reconstructed from this change alone; new blocks retain the existing revival path.

No schema change is needed. Before reverting to an older application image, stop the affected
pipeline writers, verify a restorable copy of the retained keogram rows and bins, and protect
retained pending rows by setting them to `failed` with reason
`rollback_retained` and `video_synced=false` (preserve bins, region and expected revision).
The old version understands these terminal rows: its normal sweep only syncs their sidecars
and block writes leave them alone. Its exceptional bin-store failure handler can still delete
bins, even for terminal rows. For a lossless rollback, keep pipeline writers stopped while
the older image runs; collectors continue, so monitor staging space and repair forward
promptly. Rendering and publication pause: bound that interval by current staging free space
divided by the measured capture byte rate, with headroom and the existing staging-capacity
alerts. Revert the generated image pin for the serving workloads. After the fixed image
returns, requeue only the protected rows by the recovery procedure above and resume the
writers. Record the stopped workloads in the operational tracker. A bare image rollback
restores the old deadline/three-failure deletion behavior for pending rows.

### Keogram regions

`app/weather/pipeline/keogram-regions.json` (override with `WEATHER_KEOGRAM_REGIONS`) holds
one versioned region per camera for the commissioned geometry: half-open pixel spans `x` and
`y`, `orientation` (`vertical` keeps rows as the keogram's axis, `horizontal` keeps columns)
and `mask` (`none` only). The schema rejects an empty, reversed or out-of-frame region, a
missing camera, or regions chosen for another geometry. A refused file never stops the camera:
the pipeline logs it, counts `weather_pipeline_keogram_region_errors_total{camera}`, runs
without keograms, and each finished segment's keogram fails with reason `region_config`.
The configured regions use version `calibrated-20261227-1`, checked against native-geometry
daytime and overnight frames by the procedure in [media operations](media.md#keogram-regions).
Both sky cameras use `x: [1984, 2112]`, `y: [0, 1088]`; `frontyard_1` uses
`x: [1408, 1536]`, `y: [0, 1856]`. All are vertical with `mask: none`.

Give each change a new `version`. The first block records the complete region even when
it contributes no bins. On restart or revival after `deadline_missed`, extraction and final
assembly use that segment's recorded region. Only an unpinned segment adopts the configured
region. A database read failure defers rendering for retry. Invalid recorded bounds or a
mismatch at write time fail the keogram with `region_changed` and preserve its bins.

Before release, record the segment IDs and regions of pending and revivable rows, including
zero-bin rows. After release, check that those pins hold, that no new `region_changed`
failures appear and that `weather_pipeline_keogram_region_errors_total` does not increase.
Verify the running file and the first newly pinned segment per camera against the table in
[media operations](media.md#keogram-regions). Check the public sidecar once published.

**Rollback** requires the compatible reader while any unfinished or revivable row uses the
new region. Restore just `keogram-regions.json` from the prior release, build and pin the
resulting image normally, and repeat the checks above. Reverting directly to a binary that
uses one region for every segment can fail those rows even for a version-only change.
Leave existing blocks, bins and published media in place.

## Staging layout and cleanup preconditions (#19)

```text
/staging/sealed/<camera>/<UTC hour>/<writer>.tar      collectors; read-only here
/staging/render/<camera>/<date>_<kind>_r<rev>-<recipe>/
  blocks/NNNNN.json, NNNNN.mkv                         durable mezzanine
  out/{native,web,mobile}.mp4, poster*.{jpg,webp}      validated outputs
  result.json                                          prepared publication
/staging/previews/<camera>/<generation>/{large,small}.jpg  immutable preview pair, about 1 h
```

Preview readers also accept legacy `<generation>-<variant>.jpg` paths until those rows
expire; producers write generation directories ([previews](media.md#previews)).
The renderer deletes nothing; the preview producer prunes only its own `previews/<camera>/`.
Staging cleanup (#19) runs on an independent housekeeping loop in the same pod, including
during finalize ([media operations](media.md#staging-cleanup-and-pressure));
it relies on:

- `segment.mezzanine_through` is a slot key: the segment will never read
  another frame whose slot is earlier. The pipeline advances it after each
  durable block to the next block's window start minus the largest lag of a
  capture behind its slot (half a cadence plus the 5 s capture deadline), and
  to the segment end once the mezzanine is complete. A sealed chunk's video
  duty is done once its slot window ends at or before `mezzanine_through` of
  every current segment whose read range `[starts_at − lag, ends_at)` its
  window overlaps, so staging holds only each segment's unrendered tail. The
  keogram condition holds with it (a durable block's keogram bins are already
  committed, and a final keogram needs none), the preview condition still applies, and every overlapping hour slot needs an
  active `archival_still` row: its original archived and read back, or recorded missing for
  lack of input (`no_capture`, `no_eligible_capture`; `selection_expired` keeps the chunk);
- a render directory is deletable once its segment has `finalized_at` set and
  its renditions are committed (or its result is `unavailable`). An unfinalized
  directory whose segment has a release point is never deleted: such a segment
  stays active past `LATE_RENDER` until the renderer completes it from what is
  still on staging (gaps become slates) and publishes it, superseding the
  deadline placeholder. A segment the pipeline never started drops out after
  12 h, and its directory (if any) goes 13 h after `ends_at`;
- `.tmp-*` files belong to an in-progress write; the pipeline removes its own
  on restart.

For `segment_retry` or `segment_stuck` with detail `renditions`, check `cause` for a fixed
diagnostic such as `disk_full`, `out_of_memory` or `encoder_init`. The streaming encoder
classifies only the first 8 KiB of diagnostics and logs no raw text. An empty diagnostic
on a closed input pipe gives `broken_pipe`. For a raw frame feed, `frame` counts completed
frame writes. Check staging capacity and worker memory before investigating the inputs.

Before a new mezzanine block becomes durable, FFmpeg must decode its synced temporary file
without errors and report the exact expected frame count. A `segment_retry` with stage
`render` and detail `block_decode` means the block was refused before its release point advanced.
The worker retries from sealed inputs. If it recurs, inspect the block lineage and staging I/O
before changing the renderer or removing any previously committed blocks.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `WEATHER_STAGING` | `/staging` | Staging share mount |
| `WEATHER_PIPELINE_GEOMETRY` | `4096x1856` | Commissioned frame geometry |
| `WEATHER_PIPELINE_CADENCE_MS` / `_PHASE_MS` | 2000 (0.5 Hz, #4) / collector default | Capture grid. Change it in the same commit as `capture.json`'s `cadence_ms` (a new capture epoch); a mismatch makes every frame a `settings` reject (`weather_pipeline_slot_rejects_total{reason="settings"}`) |
| `WEATHER_PIPELINE_SHUTTER_DEGREES` | 180 | 180, 270 or 360 |
| `WEATHER_PIPELINE_BLOCK_FRAMES` | 60 | 1–60; resources only |
| `WEATHER_CAPTURE_CHUNK_SECONDS` | 60 | Collector chunk length |
| `WEATHER_KEOGRAM_REGIONS` | packaged `keogram-regions.json` | Keogram region file ([regions](#keogram-regions)) |
| `WEATHER_IMAGE_DIGEST` | `unpinned` | Recorded in every RenderResult; deployed value is the `weather-app` pin, copied by a kustomize replacement (weather#223) |
| `WEATHER_FFMPEG` | `ffmpeg` on PATH | Tests only |
| `WEATHER_PREVIEW_SKEW_SECONDS` | 30 | Preview skew margin, 30–600 ([clock offset](media.md#clock-offset)) |
| `WEATHER_PIPELINE_VERIFY_READ_MIBPS` | 16 (deployed: 8) | Read rate of finalize's single mezzanine read (hashed as it is encoded), 0–1024 MiB/s; 0 is unpaced ([finalize](#finalize-and-publish)) |
| `WEATHER_PIPELINE_VERIFY_BUDGET_MINUTES` | 45 (deployed: 75) | Minutes after the segment boundary by which the paced read must finish, 10–90; the rate rises to meet it, up to the camera's ceiling |
| `WEATHER_CLEANUP_*` | dry run | Staging cleanup; see [media operations](media.md#staging-cleanup-and-pressure) |

Database (`weather-pg-worker`) and Garage (`weather-media-s3-writer-v2` and
`weather-originals-s3-writer-v2`, projected to `/var/run/weather-garage/<bucket>/`) credentials
are mounted files. The pipeline holds the only originals key; it does not start without it.

## Deploying (#49)

`deploy/k8s/pipeline/deployments.yaml` runs `pipeline-skycam-east`,
`pipeline-skycam-west` and `pipeline-frontyard-1` at one replica each (live since #124):
non-root, read-only root, tokenless, 2.5 CPU and about 4 GiB requested, a memory limit of about
9 GiB and no CPU limit each (rendering a video takes 5 to 10 cores for less than an hour, #434), placed as [below](#placement), with the staging PVC, the worker DB role and the media writer key. Their
NetworkPolicy (`network-policy.yaml`) allows DNS, CNPG and Garage only. To pause a camera's
pipeline, set its replicas to 0 in Git (an unpublished segment goes `unavailable` after its
deadline). Each pod mounts only its camera's
`sealed/`, `tmp/`, `render/` and `previews/` subPaths of the share; create `render/<camera>`
and `previews/<camera>` owned
by UID 1025 / GID 100 first (from a pod running as that identity), or the kubelet creates
it as root.

### Placement

Each pipeline prefers the general storage workers and, among those, a host without another pipeline.
Two rules are hard: no pipeline runs on a node marked for temporary heavy writes, and at most two of
the three share a node (`topologySpreadConstraints`, `maxSkew: 2`). When no other node has room, the
third pipeline stays Pending instead of joining the other two.

`pipeline-skycam-west` rolls out first (sync wave 2) and the other two after it is Ready (wave 3). It
has the smallest memory request, and while the other two still run together it is the one that has to
find room elsewhere. If it stays Pending, the sync stops there: the other two keep running
the version before, and Argo CD reports the sync as failed after the Deployment's 10-minute
progress deadline. The order holds only for a sync; after a node failure any of the three can be the
one that waits.

A waiting pipeline loses no frame at first: its collector goes on and the sealed input stays on
staging. A film whose boundary passes shows as `unavailable` two hours later, until the pipeline
catches up. The staging runway is in [media.md](media.md#staging-cleanup-and-pressure).

Before a release that restarts the pipelines, check that a node other than the one with two
pipelines has free memory for the request of `pipeline-skycam-west`, counting what that pipeline
itself gives back there. When a pipeline is Pending, `kubectl -n weather describe pod <pod>` names
the rule or the resource. Free room or revert the release; do not delete another pipeline to make
its place.

## Throughput check

`deploy/k8s/pipeline/bench-job.yaml` runs `weather pipeline bench --cameras 1` in
`weather` as a disposable Job (no Secret, no network) at one production pipeline's
resources. It times the streaming renderer over 600 s of synthetic 4096×1856 frames at the
commissioned 0.5 Hz (`--cadence-ms 1000` for 1 Hz) (target ≥ 3× real time) and a
1,200-frame finalize extrapolated to 4,200 frames (target ≤ 2 h). Run three copies at once
(`weather-pipeline-bench-1` to `-3`) for the three-camera case: the namespace LimitRange
caps one container at 8 CPU / 16 GiB, so three cameras never fit a single Job. Set the image
digest under test and the expiry date, keep the Jobs off busy hosts, apply, read each JSON
line from the logs (`"pass": true`), record them in the task and delete the Jobs. Never run
it on a workstation.

## Metrics

| Metric | Meaning and action |
|---|---|
| `weather_pipeline_output_frames_total{camera,result}` | Rendered vs gap (slate) frames |
| `weather_pipeline_slot_rejects_total{camera,reason}` | Per-slot rejects; `decode` means FFmpeg refused a sealed JPEG; `settings` means the pipeline's cadence/phase differ from `capture.json` |
| `weather_pipeline_late_frames_total{camera}` | Frames sealed after their block; check collector seal latency |
| `weather_pipeline_render_lag_seconds{camera}` | Wall time minus the mezzanine's source time, set when a block is finished. It stands still when rendering stops |
| `weather_pipeline_rendered_through_timestamp_seconds{camera}` | Unix source time through which the newest mezzanine is durable; absent until known. `time()` minus this value keeps ageing when rendering stops: see [a stalled database connection](media.md#a-stalled-database-connection) |
| `weather_pipeline_slot_coverage_ratio{camera}` | Last finalized segment's slot coverage |
| `weather_pipeline_segments_total{camera,state}` | Finalized segments by state |
| `weather_pipeline_publish_latency_seconds{camera}` | Boundary to the first committed playable video revision (published or partial), including prepare and upload. A retry retains the original commit time. SLO 1 is ≤ 2 h for 95% |
| `weather_pipeline_verify_read_bytes_total{camera}`, `weather_pipeline_verify_paced_seconds_total{camera}` | Mezzanine bytes finalize read and hashed while feeding the encoder, and the seconds it waited under `WEATHER_PIPELINE_VERIFY_READ_MIBPS`; `rate()` of the first is the read rate |
| `weather_pipeline_failures_total{camera,stage}` | `render`, `prepare`, `publish`, `catalog`, `keogram`, `loop`; failed segments back off from 10 s, doubling to a 30 min maximum |
| `weather_pipeline_output_verify_failures_total{camera,stage}` | Finished renditions or posters whose bytes differ: from what was written, read back at `prepare`, or from what was prepared, at `publish`. Nothing is uploaded; the prepared result is dropped and the film is made again from its blocks. Repeats point at the share or the node, as for the blocks |
| `weather_pipeline_block_readback_failures_total{camera}` | Finished blocks the staging share returned with other bytes than were written. One that repeats on a node points at its memory, its network path or the share |
| `weather_pipeline_keograms_total{camera,state}` | Final keogram statuses; compare with segments for expected vs published. `failed` needs the log's stage and type |
| `weather_pipeline_keogram_missing_bins{camera}` | Gap columns in the last published keogram |
| `weather_pipeline_keogram_publish_latency_seconds{camera}` | Boundary to committed keogram; target ≤ 2 h |
| `weather_pipeline_keogram_region_errors_total{camera}` | Region file refused at start-up; fix `keogram-regions.json` (or `WEATHER_KEOGRAM_REGIONS`) and restart the pipeline |
| `weather_schedule_failures_total{reason}`, `weather_schedule_site_configured`, `weather_schedule_anchored_total` | Schedule freezing |
| `weather_segments_deadline_missed_total{camera}` | Segments still unpublished at boundary + 2 h |

Alert rules belong to monitoring-stack at #49. Logs carry fixed stage names
and exception types only, never paths, payloads or credentials.
