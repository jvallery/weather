# Logging (#147)

The Python service processes write one JSON object per line to stderr (`weather.logs.configure`):
`ts` (UTC), `level`, `component` (`api`, `collector`, `pipeline`, `scheduler`, `intel`, `preview`,
`receiver`, `media-maintenance`), `logger`, `msg`, and for state changes an `event` with stable scalar
fields. The event helper replaces non-scalar fields and strings containing `/`, `\` or `@` with
`refused`; callers must keep messages and other field values free of private data. An exception
logs only its type (`error`). Steady state stays below about one line a minute per pod.

## Events

| Component | `event` | Level | Fields |
|---|---|---|---|
| collector | `staging_stop` / `staging_resume` | warning / info | `camera`, `ratio` (the 90% stop and 75% resume) |
| collector | `capture_loss` | warning | `camera`, `window_seconds`, one count per lost result (`overdue`, `timeout`, `staging_full`, …); only minutes that lost slots |
| pipeline | `index_ready` | info | `camera`, `seconds` since start, `chunks`, `segments`, and the same time split into phases (once per start; the restart-time check for #146) |
| pipeline | `segment_started` | info | `camera`, `segment_id`, `cycle_date`, `segment`, `recipe`, `resumed` (once per renderer, so also after a restart) |
| pipeline | `segment_finished` | info | `camera`, `segment_id`, `cycle_date`, `segment`, `state`, `reason`, `slot_coverage`, `gap_frames`, `frames`, `late_seconds` (finalized and published, or the recorded outcome) |
| pipeline | `segment_retry` / `segment_stuck` | warning / error | `camera`, `segment_id`, `stage`, `error`, `detail` (the FFmpeg step or validation reason, a fixed name), `failures`, `retry_seconds`; `segment_stuck` once the backoff reaches its 30-minute maximum |
| pipeline | `mezzanine_block_damaged` | error | `camera`, `block_first_frame`, `frame`, `failed_stage` (one line per damaged block; the finalize attempt fails) |
| pipeline | `poster_published` / `poster_withdrawn` | info | `camera`, `video_id`, `frame`, `editorial_revision` (an editor's poster choice went live, or was dropped because the video was withdrawn) |
| pipeline | `cleanup_pass` | info | `camera`, `apply`, `seconds`, and the pass report counts (`deleted_*`, `deleted_bytes`, `pinned_*`, `eligible`, …) |
| pipeline | `staging_abandoned_render` | info | `camera`, `directory` (its name only), `reason`, `bytes`, `idle_hours`, `action` (`grace`, `dry_run`, `deleted` or why it stayed); one line per directory and pass |
| pipeline | `staging_orphan` | info | `camera`, `area` (`sealed`, `tmp`, …; never the file name), `bytes`, `action`; one line per file and pass |
| pipeline | `staging_statvfs_failed` | warning | `camera`, `error`, `errno`; at most once in 5 minutes |
| api | `api_starting` | info | none (once per start) |
| api | `api_read_failed` | warning | `reader`, `reason`; at most once a minute for each reason |
| api, preview | `media_read_failed` | warning | `route`, `source`, `phase`, `reason`; at most once in 30 seconds for each combination |
| scheduler, intel | `job_finished` | info | `kind`, `attempt`, `state` |
| scheduler, intel | `job_failed` | warning (retry) / error (last attempt) | `kind`, `attempt`, `error`, `retry`, `retry_seconds` |
| scheduler, intel | `job_lease_lost` | warning | `kind`, `attempt` |

Plain lines (`msg` only) remain for errors that predate this format, for example
`Pipeline publish failed (camera, Type)`.

## Durable job failure metrics

The scheduler and intel metrics endpoints both expose
`weather_jobs_terminal_failures_total{kind,reason}`. Each process initializes both
reasons to zero for every job kind in its handler registry before claiming work.
Neither label contains a job ID, payload, path or exception message.

The counter increments only after the transition to `failed` commits.

- `handler` counts a running job whose lease owner records a failure with `retry=false`.
- `attempts_exhausted` counts a due queued job or a running job with an expired lease
  that the claim pass finds at the attempt limit.

A stale worker's completion, repeated completion, rollback or failed commit adds nothing. Successful jobs and retryable attempts
add nothing either. The existing `weather_jobs_failed_total{reason="handler"}` still
counts failed attempts before the database update. Likewise, the `job_failed` log records
the intended retry decision before commit; it is not proof of a durable final failure.

Deadline expiry produces the distinct `expired` state and is not counted as a terminal
handler failure. Retry limits, backoff and deadlines are unchanged. These are process-local
counters, reset to zero at restart, not a census of historical database rows. Use a
reset-aware `increase` or `rate` on each series before aggregating across consumers.
A process crash between commit and increment, or between increment and scrape, can lose
an observation; this metric is not an exactly-once audit log. Check scrape health and
expected initialized series separately rather than treating a missing series as zero.

## Loki queries

The 2026-10-26 staging incident, reconstructed from logs alone:

```logql
{namespace="weather"} | json | event=~"staging_stop|staging_resume"
{namespace="weather"} | json | event="capture_loss" | line_format "{{.camera}} overdue={{.overdue}} full={{.staging_full}}"
{namespace="weather"} | json | event="cleanup_pass" | apply="true"
{namespace="weather"} | json | event=~"segment_(started|finished|retry|stuck)" | line_format "{{.camera}} {{.event}} {{.segment_id}} {{.state}} coverage={{.slot_coverage}}"
{namespace="weather"} | json | event="index_ready" | line_format "{{.camera}} indexed {{.chunks}} chunks in {{.seconds}} s"
{namespace="weather"} | json | event=~"job_.*" | line_format "{{.kind}} {{.event}} attempt={{.attempt}} {{.error}}"
{namespace="weather"} | json | level="error"
```

Lost slots per camera over a day:
`sum by (camera) (sum_over_time({namespace="weather"} | json | event="capture_loss" | unwrap overdue [24h]))`.
