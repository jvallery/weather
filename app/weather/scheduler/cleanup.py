# SPDX-License-Identifier: MIT
"""Staging cleanup (#19): catalog rows decide which sealed chunks, stale tmp files and render
directories may go. Runs in each camera's pipeline pod, the only role that mounts staging
besides the collectors (the scheduler and the api never mount NFS).

A sealed chunk is deletable only when its capture settings match the pipeline's (`config`: a
cadence, phase or geometry mismatch makes every frame a `settings` reject, so the slates the
renderer writes must never release the input) and every condition of P3 holds. The order is
the order a pinned chunk reports:

0. `config`: the chunk header's cadence, phase and geometry equal the pipeline's.
1. `mezzanine`: every current segment that can read its frames has released them
   (`segment.mezzanine_through`, a slot key, is at or past the chunk's slot-window end, or the
   segment's mezzanine is complete), and the frozen schedule covers every source time the
   chunk's slots can have. A dusk-spanning chunk therefore waits for both segments.
2. `keogram`: its keogram bins are committed (#37).
3. `hourly`: every overlapping UTC hour slot is finalized, its original archived and read back
   or the slot marked missing (#38).
4. `preview`: its newest capture is more than 1,800 s plus one preview refresh old (#39).

`config`, `mezzanine` and `preview` are implemented here and always required. `hourly`
(#38) is registered here against `archival_still` and `keogram` (#37) against `keogram` and
the segments' release points. An unregistered condition is unmet (the chunk is kept)
unless its mode is `vacuous` (`WEATHER_CLEANUP_KEOGRAM=vacuous`). Vacuous is honoured only
while the query is unregistered: a vacuous setting for a registered query fails start-up, and
the rule evaluates a wired condition regardless. The default is `required`.

Every deletion is two-phase and idempotent: a `staging_deletion` row (name, hash, size,
reason) commits first, then the file is unlinked and `unlinked_at` set. A crash in between is
retried by the next pass, once a standby has acknowledged a commit that follows the decision: a
row that is only visible may still vanish in a failover (`SqlCatalog.durable`). A file that is
already gone is a no-op; a chunk whose manifest hash or size no longer matches its row is never
deleted. Files without a catalog row (unreadable or invalid chunks, unknown names) are never
touched by that rule. With `WEATHER_CLEANUP_ENABLED` false (the default) a pass inventories,
evaluates and exports metrics but deletes nothing.

Two stale sweeps run behind their own switch, `WEATHER_CLEANUP_STALE_ENABLED` (default false:
they are evaluated, logged and exported, and nothing is deleted):

- An abandoned render directory: no render job can ever write or read it again (no segment row,
  a disposable superseded revision, another recipe than the release point names, or a finalized
  segment without committed renditions) and nothing under it has changed for
  `WEATHER_CLEANUP_ABANDONED_IDLE_HOURS` (13: LATE_RENDER plus the clock margin). It is deleted
  `WEATHER_CLEANUP_ABANDONED_GRACE_HOURS` (24) later. A segment the pipeline still selects is
  never abandoned, however idle. Even a superseded segment retains unfinished blocks
  for the release point's recipe, or all recipes if that recipe is unknown.
- An orphan file: a regular file under `sealed/<camera>/<hour>/` or `tmp/<camera>/` that no
  catalog row can ever cover (not a chunk at all, or a `.tar` without a chunk header) and whose
  hour and mtime are older than `WEATHER_CLEANUP_ORPHAN_DAYS` (2). A well-formed chunk is never
  an orphan, whatever its camera or schema: the inventory registers it or keeps it as evidence.

Both delete through the same audit row and at most `WEATHER_CLEANUP_STALE_MAX_PER_PASS` (20)
targets per pass between them, retries included. A stale decision requires a separate
identity digest. No legacy row is granted one retroactively.
"""

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tarfile
import time
from collections import Counter as Tally
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, BinaryIO, Protocol, cast
from uuid import UUID

from asyncpg import PostgresWarning  # type: ignore[import-untyped]
from prometheus_client import Counter, Gauge
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from weather.logs import event

from .pressure import Pressure

LOG = logging.getLogger("weather.cleanup")
CAMERAS = ("skycam_east", "skycam_west", "frontyard_1")
CONDITIONS = ("config", "mezzanine", "keogram", "hourly", "preview")
CONFIGURABLE = ("keogram", "hourly")
PREVIEW_WINDOW = timedelta(seconds=1800)
# The pipeline stops selecting an unfinalized terminal segment this long after its end
# (`pipeline.schedule.LATE_RENDER`); its render directory is then no longer written.
LATE_RENDER = timedelta(hours=12)
# active() decides on the pipeline pod's clock, cleanup on the database's: keep a margin.
CLOCK_MARGIN = timedelta(hours=1)
# Under urgent pressure cleanup runs ahead of rendering, but at most this often (seconds).
URGENT_INTERVAL = 60.0
# A failed staging statvfs is logged at most this often per camera (seconds).
STATVFS_LOG_INTERVAL = 300.0
MAX_MANIFEST_BYTES = 1024 * 1024
HOUR_DIR = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}Z\Z")
SEALED_FILE = re.compile(r"[A-Za-z0-9_-]{1,120}\.tar\Z")
TMP_FILE = re.compile(r"([0-9]{1,20})_([0-9]{1,20})__([A-Za-z0-9_-]{1,120})\.tar\Z")
RENDER_DIR = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2})_(daytime|overnight)_r([0-9]{1,9})-([A-Za-z0-9._-]{1,80})\Z"
)
CLASSES = ("sealed", "tmp", "render")
# A render directory is written only while `pipeline.schedule.active` selects its segment. An
# unstarted segment leaves that list LATE_RENDER after its end, and the longest pipeline step
# that writes nothing new is a finalize encode (about 80 minutes). A directory no job can select
# and untouched this long is abandoned; the setting can be raised, never lowered below it.
ABANDONED_IDLE = LATE_RENDER + CLOCK_MARGIN
# A name the stale sweeps may act on: one path component, never a dot file (an NFS silly-rename
# `.nfs*` file belongs to an open handle; a renderer's `.tmp-*` lives inside a render directory).
STRAY_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,149}\Z")

BYTES = Gauge(
    "weather_staging_bytes",
    "Staging bytes by camera and class (sealed: inventoried present chunks)",
    ["camera", "class"],
)
CHUNKS = Gauge(
    "weather_staging_chunks",
    "Present inventoried chunks: eligible, or the first unmet condition that pins them",
    ["camera", "condition"],
)
PASS_SECONDS = Gauge(
    "weather_staging_cleanup_pass_seconds",
    "Duration of the camera's most recent complete cleanup pass (#146)",
    ["camera"],
)
OLDEST_ELIGIBLE = Gauge(
    "weather_staging_oldest_eligible_chunk_seconds",
    "Age (now - slot window end) of the oldest deletable chunk still present; 0 if none",
    ["camera"],
)
OLDEST_PINNED = Gauge(
    "weather_staging_oldest_pinned_chunk_seconds",
    "Age of the oldest chunk kept by each condition (its first unmet one); 0 if none",
    ["camera", "condition"],
)
OLDEST_UNFINALIZED = Gauge(
    "weather_staging_oldest_unfinalized_segment_seconds",
    "Age past its end of the oldest started (release point set) but unfinalized segment,"
    " current or superseded; its render directory is kept until it finalizes. 0 if none",
    ["camera"],
)
UNFINALIZED_BYTES = Gauge(
    "weather_staging_unfinalized_render_bytes",
    "Render-directory bytes of started but unfinalized segments (kept by cleanup)",
    ["camera"],
)
PINNED_BYTES = Gauge(
    "weather_staging_pinned_bytes",
    "Bytes of present chunks kept by each condition (their first unmet one)",
    ["camera", "condition"],
)
UNINDEXED = Gauge(
    "weather_staging_unindexed_files",
    "Sealed files with no catalog row (invalid or unreadable); never deleted",
    ["camera"],
)
DELETIONS = Counter(
    "weather_staging_deletions_total", "Files and directories deleted", ["camera", "class"]
)
FAILURES = Counter(
    "weather_staging_cleanup_failures_total",
    "Cleanup failures by stage (scan, identity, unlink, unsafe_target, stale_refused,"
    " statvfs, durability, pass)",
    ["camera", "stage"],
)
LAST_SUCCESS = Gauge(
    "weather_staging_cleanup_last_success_timestamp_seconds",
    "Wall time of the last complete cleanup pass",
    ["camera"],
)
ENABLED = Gauge(
    "weather_staging_cleanup_enabled", "1 when cleanup deletes; 0 in dry-run", ["camera"]
)
STALE_ENABLED = Gauge(
    "weather_staging_stale_cleanup_enabled",
    "1 when abandoned render directories and orphan files are deleted; 0 in dry-run",
    ["camera"],
)
ABANDONED_DIRS = Gauge(
    "weather_staging_abandoned_render_dirs",
    "Render directories no job can write again and idle past the abandoned age (in grace or"
    " due)",
    ["camera"],
)
ABANDONED_BYTES = Gauge(
    "weather_staging_abandoned_render_bytes",
    "Bytes of abandoned render directories still present",
    ["camera"],
)
ORPHAN_FILES = Gauge(
    "weather_staging_orphan_files",
    "Staging files no catalog row can cover, older than the orphan age, still present",
    ["camera"],
)
ORPHAN_BYTES = Gauge(
    "weather_staging_orphan_bytes", "Bytes of orphan staging files still present", ["camera"]
)


class Mode(StrEnum):
    REQUIRED = "required"
    VACUOUS = "vacuous"


def _flag(value: str) -> bool:
    if value.lower() in {"1", "true", "yes"}:
        return True
    if value.lower() in {"0", "false", "no", ""}:
        return False
    raise ValueError("Invalid boolean")


@dataclass(frozen=True)
class CleanupSettings:
    enabled: bool = False
    interval_seconds: int = 300
    tmp_hours: int = 6
    preview_refresh_seconds: int = 60
    modes: Mapping[str, Mode] = field(
        default_factory=lambda: dict.fromkeys(CONFIGURABLE, Mode.REQUIRED)
    )
    batch: int = 2000
    stale_enabled: bool = False
    abandoned_idle_hours: int = 13
    abandoned_grace_hours: int = 24
    orphan_days: int = 2
    stale_max_per_pass: int = 20

    def __post_init__(self) -> None:
        if (
            not 10 <= self.interval_seconds <= 3600
            or not 1 <= self.tmp_hours <= 168
            or not 0 <= self.preview_refresh_seconds <= 3600
            or not 1 <= self.batch <= 100_000
            or set(self.modes) != set(CONFIGURABLE)
            or not ABANDONED_IDLE <= timedelta(hours=self.abandoned_idle_hours) <= timedelta(30)
            or not 0 <= self.abandoned_grace_hours <= 720
            or not 1 <= self.orphan_days <= 90
            or not 1 <= self.stale_max_per_pass <= 10_000
        ):
            raise ValueError("Invalid cleanup configuration")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> CleanupSettings:
        env = os.environ if environ is None else environ
        try:
            return cls(
                enabled=_flag(env.get("WEATHER_CLEANUP_ENABLED", "false")),
                interval_seconds=int(env.get("WEATHER_CLEANUP_INTERVAL_SECONDS", "300")),
                tmp_hours=int(env.get("WEATHER_CLEANUP_TMP_HOURS", "6")),
                preview_refresh_seconds=int(
                    env.get("WEATHER_CLEANUP_PREVIEW_REFRESH_SECONDS", "60")
                ),
                modes={
                    name: Mode(env.get(f"WEATHER_CLEANUP_{name.upper()}", "required"))
                    for name in CONFIGURABLE
                },
                batch=int(env.get("WEATHER_CLEANUP_BATCH", "2000")),
                stale_enabled=_flag(env.get("WEATHER_CLEANUP_STALE_ENABLED", "false")),
                abandoned_idle_hours=int(env.get("WEATHER_CLEANUP_ABANDONED_IDLE_HOURS", "13")),
                abandoned_grace_hours=int(
                    env.get("WEATHER_CLEANUP_ABANDONED_GRACE_HOURS", "24")
                ),
                orphan_days=int(env.get("WEATHER_CLEANUP_ORPHAN_DAYS", "2")),
                stale_max_per_pass=int(env.get("WEATHER_CLEANUP_STALE_MAX_PER_PASS", "20")),
            )
        except ValueError:
            raise ValueError("Invalid cleanup configuration") from None


# Chunks and their identity -------------------------------------------------------------------


@dataclass(frozen=True)
class ChunkRow:
    """One inventoried sealed chunk. `name` is relative to the staging root."""

    id: UUID | None
    camera: str
    name: str
    window_start: datetime
    window_end: datetime
    newest_capture_at: datetime
    frames: int
    bytes: int
    manifest_sha256: str
    # Capture settings from the chunk header: cadence_ms, phase_ms, width, height.
    settings: tuple[int, int, int, int] = (0, 0, 0, 0)


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Invalid timestamp")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Naive timestamp")
    return parsed.astimezone(UTC)


def chunk_identity(staging: Path, name: str, camera: str) -> ChunkRow:
    """Header walk plus the manifest member only (no frame bytes are read).

    The manifest binds every frame member by length and sha256 (`capture.chunks`), so its
    sha256 plus the file size identify the chunk's content. Raises ValueError for anything
    that is not a well-formed chunk of this camera and OSError for a share failure."""
    path = staging / name
    size = path.stat().st_size
    manifest: bytes | None = None
    try:
        with path.open("rb") as raw, tarfile.open(fileobj=raw, mode="r:") as archive:
            for member in archive:
                if member.name != "manifest.jsonl":
                    continue
                if manifest is not None or not 0 < member.size <= MAX_MANIFEST_BYTES:
                    raise ValueError("Invalid manifest member")
                source = archive.extractfile(member)
                if source is None:
                    raise ValueError("Invalid manifest member")
                manifest = source.read()
    except tarfile.TarError, EOFError:
        raise ValueError("Invalid TAR archive") from None
    if manifest is None or not manifest.endswith(b"\n"):
        raise ValueError("Missing manifest")
    records = [json.loads(line) for line in manifest.splitlines()]
    header = records[0] if records else None
    if (
        not isinstance(header, dict)
        or header.get("record_type") != "chunk_header"
        or header.get("schema_version") != 2
        or header.get("camera") != camera
    ):
        raise ValueError("Invalid chunk header")
    settings = header.get("settings")
    if not isinstance(settings, dict):
        raise ValueError("Invalid chunk settings")
    geometry = settings.get("geometry")
    if not isinstance(geometry, list) or len(geometry) != 2:
        raise ValueError("Invalid chunk settings")
    values = (settings.get("cadence_ms"), settings.get("phase_ms"), *geometry)
    if any(type(v) is not int for v in values):
        raise ValueError("Invalid chunk settings")
    start = _instant(header.get("slot_window_start_utc"))
    end = _instant(header.get("slot_window_end_utc"))
    if not start < end:
        raise ValueError("Invalid chunk window")
    newest, frames = end, 0
    for record in records[1:]:
        if not isinstance(record, dict):
            raise ValueError("Invalid record")
        if record.get("record_type") == "capture_attempt" and record.get("status") == "captured":
            frames += 1
            for key in ("capture_upper_bound", "source_at_utc"):
                if record.get(key) is not None:
                    newest = max(newest, _instant(record[key]))
    return ChunkRow(
        id=None,
        camera=camera,
        name=name,
        window_start=start,
        window_end=end,
        newest_capture_at=newest,
        frames=frames,
        bytes=size,
        manifest_sha256=hashlib.sha256(manifest).hexdigest(),
        settings=cast(tuple[int, int, int, int], tuple(values)),
    )


def scan_sealed(staging: Path, camera: str) -> tuple[list[str], int, set[str]]:
    """Relative names of every sealed chunk of the camera, the count of non-chunk entries, and
    the hour directories actually listed.

    Any listing error propagates. A row is only ever marked missing when its own hour
    directory was listed, so a vanished or unmounted root never orphans the inventory."""
    root = staging / "sealed" / camera
    names: list[str] = []
    ignored = 0
    listed: set[str] = set()
    try:
        with os.scandir(root) as entries:
            hours = sorted(e.name for e in entries if e.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        return [], 0, listed
    for hour in hours:
        if not HOUR_DIR.fullmatch(hour):
            ignored += 1
            continue
        with os.scandir(root / hour) as entries:
            for entry in entries:
                if SEALED_FILE.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                    names.append(f"sealed/{camera}/{hour}/{entry.name}")
                else:
                    ignored += 1
        listed.add(f"sealed/{camera}/{hour}/")
    return names, ignored, listed


def _remaining_bytes(staging: Path, names: set[str]) -> int:
    """Count listed files whose catalog rows were resolved before unlink."""
    total = 0
    for name in names:
        with contextlib.suppress(FileNotFoundError):
            info = (staging / name).lstat()
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def remove_empty_hours(staging: Path, camera: str, before: datetime) -> None:
    """Drop empty sealed hour directories that no collector can write again (rmdir only)."""
    root = staging / "sealed" / camera
    try:
        with os.scandir(root) as entries:
            hours = [
                (e.name, e.stat(follow_symlinks=False).st_mtime)
                for e in entries
                if e.is_dir(follow_symlinks=False)
            ]
    except OSError:
        return
    for hour, mtime in hours:
        if not HOUR_DIR.fullmatch(hour):
            continue
        started = datetime.strptime(hour, "%Y-%m-%dT%HZ").replace(tzinfo=UTC)
        # Both the hour and the directory itself are old: a collector that has just created
        # it (about to seal into it) keeps it.
        if started + timedelta(hours=1) < before and mtime < before.timestamp():
            with contextlib.suppress(OSError):
                os.rmdir(root / hour)


# The four-condition rule ----------------------------------------------------------------------


@dataclass(frozen=True)
class SegmentSpan:
    """A current segment's read range and release point (`pipeline.render.released_through`)."""

    starts_at: datetime
    ends_at: datetime
    mezzanine_through: datetime | None
    mezzanine_durable: bool
    # Finalized: the pipeline never selects the segment again, so it reads nothing more. That
    # is a published or terminal result, or an operator's `weather pipeline abandon`.
    finalized: bool = False

    def complete(self) -> bool:
        return (
            self.finalized
            or self.mezzanine_durable
            or (self.mezzanine_through is not None and self.mezzanine_through >= self.ends_at)
        )

    def released(self, slot_end: datetime) -> bool:
        """No frame whose slot key is before `slot_end` will be read again."""
        return self.complete() or (
            self.mezzanine_through is not None and slot_end <= self.mezzanine_through
        )


def mezzanine_released(chunk: ChunkRow, segments: Sequence[SegmentSpan], lag: timedelta) -> bool:
    """A frame with slot key s has its source time in [s, s + lag), so the chunk's frames can
    belong to any segment overlapping [window_start, window_end + lag). Every such segment
    must have released the chunk's whole slot window, and the frozen schedule must cover that
    range without a gap: a range no current segment covers yet may still be rendered."""
    low, high = chunk.window_start, chunk.window_end + lag
    covered = low
    for span in sorted(segments, key=lambda s: s.starts_at):
        if span.ends_at <= low or span.starts_at >= high:
            continue
        if span.starts_at > covered or not span.released(chunk.window_end):
            return False
        covered = max(covered, span.ends_at)
    return covered >= high


@dataclass(frozen=True)
class Facts:
    """Catalog answers for one chunk. `None` means the feature's query is not wired yet."""

    mezzanine: bool
    keogram: bool | None
    hourly: bool | None
    preview: bool


def decide(facts: Facts, modes: Mapping[str, Mode]) -> str | None:
    """The first unmet condition, or None when the chunk may be deleted. Safe by default: an
    unwired feature keeps the chunk unless its mode is `vacuous`, and `vacuous` never waives a
    condition whose query is wired (its answer is not None)."""
    if not facts.mezzanine:
        return "mezzanine"
    for name in CONFIGURABLE:
        answer = getattr(facts, name)
        if answer is None and modes[name] is Mode.VACUOUS:
            continue
        if answer is not True:
            return name
    if not facts.preview:
        return "preview"
    return None


def check_modes(modes: Mapping[str, Mode]) -> None:
    """Start-up check: a feature that registered its query can no longer be waived."""
    for name, mode in modes.items():
        if mode is Mode.VACUOUS and CONDITION_QUERIES.get(name) is not None:
            raise ValueError(f"Condition {name} is wired; vacuous is not allowed")


def preview_passed(chunk: ChunkRow, now: datetime, refresh_seconds: int) -> bool:
    return chunk.newest_capture_at + PREVIEW_WINDOW + timedelta(seconds=refresh_seconds) < now


# Feature conditions. A query returns the ids of the given chunks whose condition holds; `lag`
# is how far a frame's source time can trail its slot key.
ConditionQuery = Callable[
    [AsyncConnection, str, Sequence[ChunkRow], timedelta], Awaitable[set[UUID]]
]
HOUR = timedelta(hours=1)
# #38 missing reasons that prove the hour had no usable input (stills.policy.choose), plus
# `no_segment`: the backlog's terminal record for an hour older than the lookback that no
# frozen segment covers, so no still can ever bind there (pipeline.hourly._backlog).
NO_INPUT = ("no_capture", "no_eligible_capture", "no_segment")


def hour_slots(chunk: ChunkRow, lag: timedelta) -> list[datetime]:
    """The UTC hour slots a chunk's frames can be selected for (#38 selects by source time,
    which lies in [window_start, window_end + lag))."""
    start = chunk.window_start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    slots = []
    while start < chunk.window_end + lag:
        slots.append(start)
        start += HOUR
    return slots


async def hourly_finalized(
    connection: AsyncConnection, camera: str, chunks: Sequence[ChunkRow], lag: timedelta
) -> set[UUID]:
    """#38: every hour slot the chunk overlaps has an active `archival_still` that is either
    archived (its still publication committed, the publisher having read the original back,
    and its original asset still `available` in `weather-originals`) or `missing` for a reason
    that proves there was no input (`no_capture`, `no_eligible_capture`, `no_segment`).
    `selection_expired` only means no selection ran for 12 h (a Garage or pipeline outage):
    unmet, so the chunk is kept and the 48 h pinned alert fires. A slot without an active row
    is unfinalized."""
    if not chunks:
        return set()
    low = min(c.window_start for c in chunks) - HOUR
    high = max(c.window_end for c in chunks) + lag
    rows = await connection.execute(
        text("""
        SELECT s.slot_starts_at FROM weather.archival_still s
        WHERE s.active AND s.camera_id=:camera AND s.slot_starts_at >= :low
          AND s.slot_starts_at < :high
          AND ((s.state = 'missing' AND s.reason = ANY(CAST(:no_input AS text[])))
               OR (s.publication_id IS NOT NULL AND EXISTS (
            SELECT 1 FROM weather.media_asset a
            WHERE a.id = s.original_asset_id AND a.class = 'original'
              AND a.state = 'available')))
    """),
        {"camera": camera, "low": low, "high": high, "no_input": list(NO_INPUT)},
    )
    done = {row.slot_starts_at for row in rows}
    return {
        c.id
        for c in chunks
        if c.id is not None and all(slot in done for slot in hour_slots(c, lag))
    }


async def keogram_committed(
    connection: AsyncConnection, camera: str, chunks: Sequence[ChunkRow], lag: timedelta
) -> set[UUID]:
    """#37: the keogram stage merges a block's bins into `keogram_bin` before the block becomes
    durable, and the release point only advances past durable blocks, so a segment that has
    released a chunk's slot window has committed that chunk's bins. A segment whose keogram is
    final (published, partial, unavailable or failed; its bins are deleted) needs none. Every
    current segment the chunk's frames can belong to must be one or the other, over a frozen
    schedule that covers the chunk's whole range, exactly as for `mezzanine`."""
    if not chunks:
        return set()
    low = min(c.window_start for c in chunks)
    high = max(c.window_end for c in chunks) + lag
    rows = await connection.execute(
        text("""
        SELECT s.starts_at,s.ends_at,s.mezzanine_through,
          s.mezzanine_durable_at IS NOT NULL AS durable,
          COALESCE(k.state,'pending') <> 'pending' AS final
        FROM weather.segment s LEFT JOIN weather.keogram k ON k.segment_id=s.id
        WHERE s.current AND s.camera_id=:camera AND s.starts_at < :high AND s.ends_at > :low
    """),
        {"camera": camera, "low": low, "high": high},
    )
    spans = [
        SegmentSpan(r.starts_at, r.ends_at, r.mezzanine_through, bool(r.durable or r.final))
        for r in rows
    ]
    return {c.id for c in chunks if c.id is not None and mezzanine_released(c, spans, lag)}


CONDITION_QUERIES: dict[str, ConditionQuery | None] = {
    "keogram": keogram_committed,
    "hourly": hourly_finalized,
}


# Render directories ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RenderState:
    segment_id: UUID
    current: bool
    state: str
    ends_at: datetime
    finalized: bool
    published: bool  # a committed publication with all three renditions (read back by #18)
    started: bool = False  # a release point exists: blocks whose input may already be gone
    recipe: str | None = None  # segment.mezzanine_recipe: the only directory it resumes from


def render_deletable(render: RenderState, now: datetime) -> bool:
    """pipeline.md's release rule. A finalized segment's directory goes once its renditions
    are committed (the publisher reads every byte back before it commits), or once its
    result is terminal without media. An unfinalized segment's directory goes only when the
    pipeline can no longer select it: never started (no release point), terminal or superseded,
    and LATE_RENDER past its end plus a margin for the pipeline pod's clock. An unfinalized
    directory with a release point is never deleted: its blocks are the only copy of frames
    whose raw input cleanup may already have removed. The pipeline keeps such a segment active
    until it finalizes and publishes it (`pipeline.schedule.active`)."""
    if render.finalized:
        return render.published or render.state == "unavailable"
    if render.started or render.ends_at + LATE_RENDER + CLOCK_MARGIN >= now:
        return False
    return not render.current or render.state in {"published", "partial", "unavailable"}


def render_live(render: RenderState, recipe: str, now: datetime) -> bool:
    """Could the pipeline still write or read this directory? `pipeline.schedule.active`
    selects a current segment that is scheduled or processing, or unfinalized and either
    started or within LATE_RENDER of its end (here plus the pod-clock margin), and its renderer
    opens only `<key>-<mezzanine_recipe>` once a release point names a recipe
    (`pipeline.worker.renderer`). Nothing else opens a render directory. `segment.current` is
    never set back to true, so a superseded revision is never selected again."""
    if not render.current:
        return False
    if render.recipe is not None and render.recipe != recipe:
        return False
    if render.state in {"scheduled", "processing"}:
        return True
    return not render.finalized and (
        render.started or render.ends_at + LATE_RENDER + CLOCK_MARGIN >= now
    )


def abandoned(render: RenderState | None, recipe: str, now: datetime) -> str | None:
    """Why no render job can write or read this directory again, or None when one still can
    or `render_deletable` already releases it. The caller adds the idle and grace guards."""
    if render is None:
        return "no_segment"
    # Supersession stops scheduling but does not release the only remaining copy of
    # frames. Keep the release point's blocks until finalization or explicit abandonment.
    if render.started and not render.finalized and render.recipe in (None, recipe):
        return None
    if render_deletable(render, now) or render_live(render, recipe, now):
        return None
    if not render.current:
        return "superseded"
    if render.recipe is not None and render.recipe != recipe:
        return "other_recipe"
    # Finalized without three committed renditions (a withdrawn video never publishes again),
    # or a terminal state the release rule does not name.
    return "unpublished" if render.finalized else "not_selected"


# Catalog --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Deletion:
    kind: str  # chunk, tmp, render, orphan
    camera: str
    name: str
    bytes: int
    reason: str
    chunk_id: UUID | None = None
    segment_id: UUID | None = None
    sha256: str | None = None
    id: UUID | None = None
    stale_sha256: str | None = None
    stale_parent_sha256: str | None = None

    @property
    def stale(self) -> bool:
        return (
            self.kind == "orphan"
            or self.reason.startswith("abandoned_")
            or self.stale_sha256 is not None
            or self.stale_parent_sha256 is not None
        )


class Catalog(Protocol):
    def locked(self, camera: str) -> contextlib.AbstractAsyncContextManager[bool]: ...
    async def now(self) -> datetime: ...
    async def known(self, names: Sequence[str]) -> set[str]: ...
    async def present(self, camera: str) -> list[ChunkRow]: ...
    async def register(self, rows: Sequence[ChunkRow]) -> list[ChunkRow]: ...
    async def missing(self, ids: Sequence[UUID]) -> None: ...
    async def facts(
        self,
        camera: str,
        chunks: Sequence[ChunkRow],
        now: datetime,
        lag: timedelta,
        refresh_seconds: int,
    ) -> dict[UUID, Facts]: ...
    async def pending(self, camera: str) -> list[Deletion]: ...
    async def durable(self, ids: Sequence[UUID]) -> set[UUID]: ...
    async def decide(self, deletion: Deletion) -> Deletion | None: ...
    async def unlinked(self, deletion: Deletion) -> None: ...
    async def renders(
        self, camera: str, keys: Sequence[tuple[date, str, int]]
    ) -> dict[tuple[date, str, int], RenderState]: ...
    async def oldest_unfinalized(self, camera: str, now: datetime) -> float: ...


class DurabilityUnconfirmed(RuntimeError):
    """A commit took effect locally, but no standby is known to have it."""


@contextlib.asynccontextmanager
async def _replicated(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """A writing transaction that returns only once its commit is acknowledged under the cluster's
    synchronous replication. PostgreSQL reports a commit whose replication wait was cancelled as
    a success with a warning, so any warning means that the commit is not confirmed."""
    warnings: list[object] = []

    def notice(_connection: object, message: object) -> None:
        if isinstance(message, PostgresWarning):
            warnings.append(message)

    async with engine.connect() as connection:
        driver = cast(Any, (await connection.get_raw_connection()).driver_connection)
        driver.add_log_listener(notice)
        try:
            async with connection.begin():
                await connection.execute(text("SET LOCAL synchronous_commit TO 'on'"))
                yield connection
        finally:
            driver.remove_log_listener(notice)
        if warnings:
            raise DurabilityUnconfirmed("Commit not confirmed by a standby")


class SqlCatalog:
    """The CNPG catalog, as the pipeline's `weather_worker` role."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    @contextlib.asynccontextmanager
    async def locked(self, camera: str) -> AsyncIterator[bool]:
        """A session advisory lock per camera, so a manual pass never races the pipeline's."""
        async with self.engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            key = {"key": f"weather.staging_cleanup:{camera}"}
            held = bool(
                (
                    await connection.execute(
                        text("SELECT pg_try_advisory_lock(hashtextextended(:key, 19))"), key
                    )
                ).scalar_one()
            )
            try:
                yield held
            finally:
                if held:
                    await connection.execute(
                        text("SELECT pg_advisory_unlock(hashtextextended(:key, 19))"), key
                    )

    async def now(self) -> datetime:
        # The database clock decides ages, never the pipeline node's.
        async with self.engine.connect() as connection:
            value = (await connection.execute(text("SELECT clock_timestamp()"))).scalar_one()
        return cast(datetime, value)

    async def known(self, names: Sequence[str]) -> set[str]:
        if not names:
            return set()
        async with self.engine.connect() as connection:
            rows = await connection.execute(
                text("SELECT name FROM weather.staging_chunk WHERE name = ANY(:names)"),
                {"names": list(names)},
            )
            return set(rows.scalars())

    async def present(self, camera: str) -> list[ChunkRow]:
        async with self.engine.connect() as connection:
            rows = await connection.execute(
                text("""
                SELECT id,camera_id,name,window_start,window_end,newest_capture_at,frames,bytes,
                  manifest_sha256,cadence_ms,phase_ms,width,height
                FROM weather.staging_chunk WHERE camera_id=:camera AND state='present'
                ORDER BY window_start
            """),
                {"camera": camera},
            )
            return [_chunk(row) for row in rows]

    async def register(self, rows: Sequence[ChunkRow]) -> list[ChunkRow]:
        added: list[ChunkRow] = []
        if not rows:
            return added
        async with self.engine.begin() as connection:
            for row in rows:
                found = (
                    await connection.execute(
                        text("""
                    INSERT INTO weather.staging_chunk (camera_id,name,window_start,window_end,
                      newest_capture_at,frames,bytes,manifest_sha256,cadence_ms,phase_ms,width,
                      height)
                    VALUES (:camera,:name,:start,:end,:newest,:frames,:bytes,:sha,:cadence,
                      :phase,:width,:height)
                    ON CONFLICT (name) DO NOTHING RETURNING id
                """),
                        {
                            "camera": row.camera,
                            "name": row.name,
                            "start": row.window_start,
                            "end": row.window_end,
                            "newest": row.newest_capture_at,
                            "frames": row.frames,
                            "bytes": row.bytes,
                            "sha": row.manifest_sha256,
                            "cadence": row.settings[0],
                            "phase": row.settings[1],
                            "width": row.settings[2],
                            "height": row.settings[3],
                        },
                    )
                ).scalar_one_or_none()
                if found is not None:
                    added.append(replace(row, id=found))
        return added

    async def missing(self, ids: Sequence[UUID]) -> None:
        if not ids:
            return
        async with self.engine.begin() as connection:
            await connection.execute(
                text("""
                UPDATE weather.staging_chunk SET state='missing',resolved_at=clock_timestamp()
                WHERE id = ANY(CAST(:ids AS uuid[])) AND state='present'
            """),
                {"ids": list(ids)},
            )

    async def facts(
        self,
        camera: str,
        chunks: Sequence[ChunkRow],
        now: datetime,
        lag: timedelta,
        refresh_seconds: int,
    ) -> dict[UUID, Facts]:
        if not chunks:
            return {}
        low = min(c.window_start for c in chunks)
        high = max(c.window_end for c in chunks) + lag
        async with self.engine.connect() as connection:
            rows = await connection.execute(
                text("""
                SELECT starts_at,ends_at,mezzanine_through,mezzanine_durable_at IS NOT NULL
                  AS durable,finalized_at IS NOT NULL AS finalized
                FROM weather.segment
                WHERE current AND camera_id=:camera AND starts_at < :high AND ends_at > :low
            """),
                {"camera": camera, "low": low, "high": high},
            )
            spans = [
                SegmentSpan(
                    r.starts_at,
                    r.ends_at,
                    r.mezzanine_through,
                    bool(r.durable),
                    bool(r.finalized),
                )
                for r in rows
            ]
            wired: dict[str, set[UUID] | None] = {}
            for name, query in CONDITION_QUERIES.items():
                wired[name] = (
                    None if query is None else await query(connection, camera, chunks, lag)
                )
        result: dict[UUID, Facts] = {}
        for chunk in chunks:
            assert chunk.id is not None
            keogram, hourly = wired["keogram"], wired["hourly"]
            result[chunk.id] = Facts(
                mezzanine=mezzanine_released(chunk, spans, lag),
                keogram=None if keogram is None else chunk.id in keogram,
                hourly=None if hourly is None else chunk.id in hourly,
                preview=preview_passed(chunk, now, refresh_seconds),
            )
        return result

    async def pending(self, camera: str) -> list[Deletion]:
        async with self.engine.connect() as connection:
            rows = await connection.execute(
                text("""
                SELECT id,class,camera_id,name,bytes,reason,chunk_id,segment_id,sha256,
                  stale_sha256,stale_parent_sha256
                FROM weather.staging_deletion WHERE camera_id=:camera AND unlinked_at IS NULL
                ORDER BY decided_at
            """),
                {"camera": camera},
            )
            return [
                Deletion(
                    kind=str(r._mapping["class"]),
                    camera=str(r.camera_id),
                    name=str(r.name),
                    bytes=int(r.bytes),
                    reason=str(r.reason),
                    chunk_id=r.chunk_id,
                    segment_id=r.segment_id,
                    sha256=r.sha256,
                    stale_sha256=r.stale_sha256,
                    stale_parent_sha256=r.stale_parent_sha256,
                    id=r.id,
                )
                for r in rows
            ]

    async def durable(self, ids: Sequence[UUID]) -> set[UUID]:
        """The pending decisions that survive a failover. A decision whose commit timed out is
        visible, yet perhaps on no standby. This writes the same rows again (no value changes):
        a standby that acknowledges this commit also has every earlier one, the decisions
        included. A SELECT would wait for nothing. Raises if the commit is not acknowledged."""
        async with _replicated(self.engine) as connection:
            rows = await connection.execute(
                text("""
                UPDATE weather.staging_deletion SET unlinked_at=NULL
                WHERE id = ANY(CAST(:ids AS uuid[])) AND unlinked_at IS NULL RETURNING id
            """),
                {"ids": list(ids)},
            )
            found = set(rows.scalars())
        return found

    async def decide(self, deletion: Deletion) -> Deletion | None:
        """Write the audit row (and resolve the chunk row) before anything is unlinked."""
        async with _replicated(self.engine) as connection:
            found = (
                await connection.execute(
                    text("""
                INSERT INTO weather.staging_deletion (class,camera_id,name,chunk_id,segment_id,
                  sha256,bytes,reason,stale_sha256,stale_parent_sha256)
                VALUES (:kind,:camera,:name,:chunk,:segment,:sha,:bytes,:reason,:proof,:parent)
                ON CONFLICT (name) DO NOTHING RETURNING id
            """),
                    {
                        "kind": deletion.kind,
                        "camera": deletion.camera,
                        "name": deletion.name,
                        "chunk": deletion.chunk_id,
                        "segment": deletion.segment_id,
                        "sha": deletion.sha256,
                        "proof": deletion.stale_sha256,
                        "parent": deletion.stale_parent_sha256,
                        "bytes": deletion.bytes,
                        "reason": deletion.reason,
                    },
                )
            ).scalar_one_or_none()
            if found is None:
                return None
            if deletion.chunk_id is not None:
                updated = await connection.execute(
                    text("""
                    UPDATE weather.staging_chunk SET state='deleted',resolved_at=clock_timestamp()
                    WHERE id=:id AND state='present'
                """),
                    {"id": deletion.chunk_id},
                )
                if updated.rowcount != 1:
                    raise RuntimeError("Chunk row changed during cleanup")
        return replace(deletion, id=found)

    async def unlinked(self, deletion: Deletion) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                text("""
                UPDATE weather.staging_deletion SET unlinked_at=clock_timestamp()
                WHERE id=:id AND unlinked_at IS NULL
            """),
                {"id": deletion.id},
            )

    async def oldest_unfinalized(self, camera: str, now: datetime) -> float:
        return await _oldest_unfinalized(self.engine, camera, now)

    async def renders(
        self, camera: str, keys: Sequence[tuple[date, str, int]]
    ) -> dict[tuple[date, str, int], RenderState]:
        """One query for every render directory found (#19 review: no per-directory query)."""
        result: dict[tuple[date, str, int], RenderState] = {}
        if not keys:
            return result
        async with self.engine.connect() as connection:
            rows = await connection.execute(
                text("""
                SELECT s.cycle_date,s.kind,s.revision,s.id,s.current,s.state,s.ends_at,
                  s.mezzanine_recipe,s.finalized_at IS NOT NULL AS done,
                  (s.mezzanine_through IS NOT NULL OR s.mezzanine_durable_at IS NOT NULL)
                    AS started,
                  EXISTS (
                    SELECT 1 FROM weather.video v
                    JOIN weather.publication p ON p.id = v.publication_id
                    WHERE v.camera_id = s.camera_id AND v.cycle_date = s.cycle_date
                      AND v.segment = s.kind AND p.state IN ('published','partial')
                      AND (SELECT count(*) FROM weather.publication_asset pa
                           WHERE pa.publication_id = p.id
                             AND pa.role IN ('native','web','mobile')) = 3
                  ) AS published
                FROM weather.segment s
                JOIN unnest(CAST(:days AS date[]),CAST(:kinds AS text[]),
                            CAST(:revisions AS integer[])) AS k(cycle_date,kind,revision)
                  ON s.cycle_date = k.cycle_date AND s.kind = k.kind AND s.revision = k.revision
                WHERE s.camera_id = :camera
            """),
                {
                    "camera": camera,
                    "days": [k[0] for k in keys],
                    "kinds": [k[1] for k in keys],
                    "revisions": [k[2] for k in keys],
                },
            )
            for row in rows:
                result[(row.cycle_date, str(row.kind), int(row.revision))] = RenderState(
                    segment_id=row.id,
                    current=bool(row.current),
                    state=str(row.state),
                    ends_at=row.ends_at,
                    finalized=bool(row.done),
                    published=bool(row.published),
                    started=bool(row.started),
                    recipe=row.mezzanine_recipe,
                )
        return result


async def _oldest_unfinalized(engine: AsyncEngine, camera: str, now: datetime) -> float:
    async with engine.connect() as connection:
        ends = (
            await connection.execute(
                text("""
            SELECT min(ends_at) FROM weather.segment
            WHERE camera_id=:camera AND finalized_at IS NULL AND ends_at < :now
              AND (mezzanine_through IS NOT NULL OR mezzanine_durable_at IS NOT NULL)
        """),
                {"camera": camera, "now": now},
            )
        ).scalar_one()
    return 0.0 if ends is None else max(0.0, (now - ends).total_seconds())


def _chunk(row: Any) -> ChunkRow:
    return ChunkRow(
        id=row.id,
        camera=str(row.camera_id),
        name=str(row.name),
        window_start=row.window_start,
        window_end=row.window_end,
        newest_capture_at=row.newest_capture_at,
        frames=int(row.frames),
        bytes=int(row.bytes),
        manifest_sha256=str(row.manifest_sha256),
        settings=(int(row.cadence_ms), int(row.phase_ms), int(row.width), int(row.height)),
    )


# Filesystem helpers (run in a worker thread; a soft-mounted share may block or fail) ----------


def _fsync_dir(path: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def tree_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            with contextlib.suppress(FileNotFoundError):
                total += os.lstat(os.path.join(root, name)).st_size
    return total


def tree_stats(path: Path) -> tuple[int, float]:
    """Bytes of every file under `path` and the newest mtime of the directory, its
    subdirectories and its files (seconds since the epoch)."""
    total = 0
    newest = os.lstat(path).st_mtime
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            with contextlib.suppress(FileNotFoundError):
                info = os.lstat(os.path.join(root, name))
                newest = max(newest, info.st_mtime)
                if not stat.S_ISDIR(info.st_mode):
                    total += info.st_size
    return total, newest


def looks_like_chunk(path: Path) -> bool:
    """A TAR with a `manifest.jsonl` whose first record is a chunk header, of any camera or
    schema. Such a file is evidence (another camera's chunk, a newer collector's schema) and
    never an orphan. A file that vanished counts as a chunk, so nothing acts on it; any other
    read error propagates, so a failing share is never read as junk."""
    try:
        with path.open("rb") as raw:
            return _chunk_header(raw)
    except FileNotFoundError:
        return True


def _chunk_header(raw: BinaryIO) -> bool:
    try:
        with tarfile.open(fileobj=raw, mode="r:") as archive:
            for member in archive:
                if member.name != "manifest.jsonl":
                    continue
                if not member.isfile() or not 0 < member.size <= MAX_MANIFEST_BYTES:
                    return True  # uninspectable manifest, keep it
                source = archive.extractfile(member)
                if source is None:
                    return True
                header = json.loads(source.readline())
                if isinstance(header, dict) and header.get("record_type") == "chunk_header":
                    return True
    except tarfile.TarError, EOFError, ValueError:
        return False
    return False


def scan_orphans(
    staging: Path, camera: str, before: datetime, invalid: set[str]
) -> list[tuple[str, int]]:
    """Regular files no catalog row can ever cover, older than `before` by mtime (and, under
    `sealed/`, by hour directory name): in an old sealed hour, a non-chunk name or one of
    `invalid` (names the inventory read and rejected this pass) that has no chunk header; in
    `tmp/<camera>/`, a name that is not a collector's tmp file (those follow `tmp_hours`).
    Dot files, symlinks, directories and names outside STRAY_NAME are never listed. A listing
    error other than a missing root propagates."""
    cutoff = before.timestamp()
    found: list[tuple[str, int]] = []

    def regular(entry: os.DirEntry[str]) -> os.stat_result | None:
        if not STRAY_NAME.fullmatch(entry.name):
            return None
        try:
            info = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
            return None
        return info

    root = staging / "sealed" / camera
    try:
        with os.scandir(root) as entries:
            hours = sorted(e.name for e in entries if e.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        hours = []
    for hour in hours:
        if not HOUR_DIR.fullmatch(hour):
            continue
        started = datetime.strptime(hour, "%Y-%m-%dT%HZ").replace(tzinfo=UTC)
        if started + HOUR >= before:
            continue
        with os.scandir(root / hour) as entries:
            listed = list(entries)
        for entry in listed:
            info = regular(entry)
            if info is None:
                continue
            name = f"sealed/{camera}/{hour}/{entry.name}"
            if SEALED_FILE.fullmatch(entry.name) and (
                name not in invalid or looks_like_chunk(root / hour / entry.name)
            ):
                continue
            found.append((name, info.st_size))
    try:
        with os.scandir(staging / "tmp" / camera) as entries:
            listed = list(entries)
    except FileNotFoundError:
        listed = []
    for entry in listed:
        info = regular(entry)
        if info is not None and not TMP_FILE.fullmatch(entry.name):
            found.append((f"tmp/{camera}/{entry.name}", info.st_size))
    return found


def scan_tmp(staging: Path, camera: str, before: datetime) -> tuple[list[tuple[str, int]], int]:
    """Other incarnations' tmp files: both the name's slot-window end and the mtime are older
    than `before`. A live writer seals within its <= 300 s window and appends every cadence,
    so its file is never this old."""
    cutoff = int(before.timestamp() * 1_000_000_000)
    root = staging / "tmp" / camera
    stale: list[tuple[str, int]] = []
    total = 0
    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return [], 0
    for entry in entries:
        try:
            stat = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        total += stat.st_size
        match = TMP_FILE.fullmatch(entry.name)
        if match is None or not entry.is_file(follow_symlinks=False):
            continue
        if int(match[2]) < cutoff and stat.st_mtime_ns < cutoff:
            stale.append((f"tmp/{camera}/{entry.name}", stat.st_size))
    return stale, total


def scan_render(staging: Path, camera: str) -> list[tuple[str, tuple[date, str, int], str]]:
    """Render directories as (name, segment key, recipe id)."""
    root = staging / "render" / camera
    found: list[tuple[str, tuple[date, str, int], str]] = []
    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return []
    for entry in entries:
        match = RENDER_DIR.fullmatch(entry.name)
        if match is None or not entry.is_dir(follow_symlinks=False):
            continue
        try:
            key = (date.fromisoformat(match[1]), match[2], int(match[3]))
        except ValueError:
            continue
        found.append((f"render/{camera}/{entry.name}", key, match[4]))
    return found


TARGETS = {
    "chunk": re.compile(
        r"sealed/(?P<camera>[a-z0-9_]+)/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}Z/[A-Za-z0-9_-]{1,120}\.tar\Z"
    ),
    "tmp": re.compile(r"tmp/(?P<camera>[a-z0-9_]+)/" + TMP_FILE.pattern),
    "render": re.compile(r"render/(?P<camera>[a-z0-9_]+)/" + RENDER_DIR.pattern),
}
# An orphan is a file in a sealed hour or tmp directory, or a render directory with no segment
# row (abandoned renders of a known segment use the `render` class). Mirrored by the table's
# CHECK (migration 0021).
ORPHAN_TARGETS = (
    re.compile(
        r"sealed/(?P<camera>[a-z0-9_]+)/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}Z/" + STRAY_NAME.pattern
    ),
    re.compile(r"tmp/(?P<camera>[a-z0-9_]+)/" + STRAY_NAME.pattern),
    TARGETS["render"],
)


class UnsafeTarget(ValueError):
    """A decided deletion names something outside its class's own camera directory."""


def target_path(staging: Path, deletion: Deletion) -> Path:
    """Re-validate a deletion taken from the database before touching the share: the name must
    match its class's pattern for its own camera, and every component below the staging root
    must be a real directory (no symlinks), so a bad row can never reach raw input."""
    validate_name(deletion)
    path = staging
    for part in deletion.name.split("/")[:-1]:
        path = path / part
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise UnsafeTarget("Deletion target crosses a non-directory")
    return staging / deletion.name


def validate_name(deletion: Deletion) -> None:
    if deletion.kind == "orphan":
        patterns: tuple[re.Pattern[str], ...] = ORPHAN_TARGETS
    else:
        pattern = TARGETS.get(deletion.kind)
        patterns = () if pattern is None else (pattern,)
    match = next((m for p in patterns if (m := p.fullmatch(deletion.name)) is not None), None)
    if match is None or match["camera"] != deletion.camera or deletion.camera not in CAMERAS:
        raise UnsafeTarget("Deletion target does not match its class")


# An atomic rename into an exclusive directory lets us check the object actually claimed
# before deleting anything. Never unlink the public name after a check on an earlier lookup.
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextlib.contextmanager
def _directory(name: str | Path, parent: int | None = None) -> Iterator[int]:
    try:
        fd = os.open(name, _DIR, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise UnsafeTarget("Not a real directory") from None
        raise
    try:
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _parent(staging: Path, deletion: Deletion) -> Iterator[tuple[int, str, list[tuple[int, int]]]]:
    validate_name(deletion)
    *parts, name = deletion.name.split("/")
    with contextlib.ExitStack() as stack:
        parent = stack.enter_context(_directory(staging))
        ancestry = []
        for part in parts:
            parent = stack.enter_context(_directory(part, parent))
            info = os.fstat(parent)
            ancestry.append((info.st_dev, info.st_ino))
        yield parent, name, ancestry


@dataclass(frozen=True)
class _Proof:
    digest: str
    metadata: str
    newest: float
    size: int
    ctime: int
    ancestry: tuple[tuple[int, int], ...] = ()


def _proof(
    parent: int,
    name: str,
    directory: bool,
    *,
    content: bool,
    root_ctime: int | None = None,
    verified: dict[str, os.stat_result] | None = None,
) -> _Proof:
    """One sorted, no-follow traversal. Bind every entry, including empty directories.
    Tree contents are streamed once per attempt. Later comparisons include nanosecond
    change times. Rename changes root ctime, so rehash a standalone file after claiming."""
    metadata = hashlib.sha256()
    data = hashlib.sha256()
    newest = size = 0
    ctime = 0

    def visit(fd: int, leaf: str, relative: str) -> None:
        nonlocal size, newest, ctime
        info = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        if verified is not None:
            verified[relative] = info
        is_dir = stat.S_ISDIR(info.st_mode)
        if not relative:
            ctime = info.st_ctime_ns if root_ctime is None else root_ctime
            if directory != is_dir:
                raise UnsafeTarget("Wrong target type")
        newest = max(newest, info.st_mtime_ns)
        stamp = (
            relative, info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns if relative else ctime,
        )
        metadata.update(json.dumps(stamp).encode())
        if is_dir:
            with _directory(leaf, fd) as child:
                if not os.path.samestat(info, os.fstat(child)):
                    raise UnsafeTarget("Changed directory")
                for entry in sorted(os.listdir(child)):
                    if entry.startswith(".nfs"):
                        raise UnsafeTarget("Open file")
                    visit(child, entry, f"{relative}/{entry}")
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            size += info.st_size
            if content:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(leaf, flags, dir_fd=fd), "rb") as raw:
                    if not os.path.samestat(info, os.fstat(raw.fileno())):
                        raise UnsafeTarget("Changed file")
                    if not relative:
                        if _chunk_header(raw):
                            raise UnsafeTarget("Possible chunk")
                        raw.seek(0)
                    data.update(hashlib.file_digest(raw, "sha256").digest())
        else:
            raise UnsafeTarget("Unexpected entry")

    visit(parent, name, "")
    data.update(metadata.digest())
    return _Proof(data.hexdigest(), metadata.hexdigest(), newest / 1e9, size, ctime)


def _claim_name(deletion: Deletion) -> str:
    assert deletion.id is not None
    return f".cleanup-{deletion.id.hex}"


def _parent_digest(name: str, ancestry: Sequence[tuple[int, int]]) -> str:
    return hashlib.sha256(json.dumps((name, ancestry)).encode()).hexdigest()


def _absent(staging: Path, deletion: Deletion) -> bool:
    with _parent(staging, deletion) as (parent, name, ancestry):
        # A remount, a different container's area directory or a renamed hour may
        # conceal both the original and a private claim. Only settle the same parent.
        if _parent_digest(deletion.name, ancestry) != deletion.stale_parent_sha256:
            return False
        for entry in (name, _claim_name(deletion)):
            try:
                os.stat(entry, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return False
        return True


def _bind(proof: _Proof, name: str, ancestry: list[tuple[int, int]]) -> _Proof:
    binding = json.dumps((name, ancestry, proof.digest)).encode()
    return replace(proof, digest=hashlib.sha256(binding).hexdigest(), ancestry=tuple(ancestry))


def _inspect(staging: Path, deletion: Deletion) -> _Proof | None:
    with _parent(staging, deletion) as (parent, name, ancestry):
        if deletion.id is not None:
            try:
                os.stat(_claim_name(deletion), dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise UnsafeTarget("Interrupted claim")
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None  # only a missing leaf, never a missing child in a partial walk
        proof = _proof(parent, name, deletion.name.startswith("render/"), content=True)
        return _bind(proof, deletion.name, ancestry)


def _claim(staging: Path, deletion: Deletion, proof: _Proof) -> None:
    directory = deletion.name.startswith("render/")
    claim = _claim_name(deletion)
    with _parent(staging, deletion) as (parent, name, ancestry):
        if tuple(ancestry) != proof.ancestry:
            raise UnsafeTarget("Changed parent")
        if _proof(parent, name, directory, content=False).metadata != proof.metadata:
            raise UnsafeTarget("Replaced before claim")
        os.mkdir(claim, 0o700, dir_fd=parent)
        with _directory(claim, parent) as private:
            os.rename(name, "item", src_dir_fd=parent, dst_dir_fd=private)


def _unlink_verified(
    parent: int, name: str, verified: Mapping[str, os.stat_result], relative: str = ""
) -> None:
    """Remove only entries from the verified walk, even if a writer retained a handle."""
    expected = verified.get(relative)
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (
        expected is None
        or not os.path.samestat(expected, info)
        or info.st_ctime_ns != expected.st_ctime_ns
        or info.st_mtime_ns != expected.st_mtime_ns
        or info.st_size != expected.st_size
    ):
        raise UnsafeTarget("Changed after claim")
    if stat.S_ISDIR(info.st_mode):
        with _directory(name, parent) as child:
            if not os.path.samestat(info, os.fstat(child)):
                raise UnsafeTarget("Changed directory")
            for entry in os.listdir(child):
                _unlink_verified(child, entry, verified, f"{relative}/{entry}")
        os.rmdir(name, dir_fd=parent)
    else:
        os.unlink(name, dir_fd=parent)


def _finish_claim(staging: Path, deletion: Deletion, proof: _Proof) -> None:
    # No staging writer uses this private directory. Leave an interrupted or changed
    # claim intact for inspection. Never restore by renaming over a possible successor.
    directory = deletion.name.startswith("render/")
    claim = _claim_name(deletion)
    with _parent(staging, deletion) as (parent, name, ancestry):
        if tuple(ancestry) != proof.ancestry:
            raise UnsafeTarget("Changed parent")
        with _directory(claim, parent) as private:
            verified: dict[str, os.stat_result] = {}
            current = _proof(
                private, "item", directory, content=not directory, root_ctime=proof.ctime,
                verified=verified,
            )
            if current.metadata != proof.metadata or (
                not directory and _bind(current, deletion.name, ancestry).digest != proof.digest
            ):
                raise UnsafeTarget("Replaced during claim")
            _unlink_verified(private, "item", verified)
        os.rmdir(claim, dir_fd=parent)


def remove(staging: Path, deletion: Deletion) -> bool:
    """Unlink one decided target. True if it was removed or was already gone. A chunk is
    re-identified first and kept if its manifest hash or size differs from the audit row; a
    target that fails validation raises UnsafeTarget and is never touched."""
    try:
        path = target_path(staging, deletion)
        info = os.lstat(path)
    except FileNotFoundError:
        return not deletion.stale
    expected_dir = deletion.kind == "render" or (
        deletion.kind == "orphan" and deletion.name.startswith("render/")
    )
    if stat.S_ISLNK(info.st_mode) or stat.S_ISDIR(info.st_mode) != expected_dir:
        raise UnsafeTarget("Deletion target has the wrong type")
    if deletion.stale:
        # Only the guarded execution path can authorize a stale deletion.
        return False
    if deletion.kind == "chunk":
        try:
            found = chunk_identity(staging, deletion.name, deletion.camera)
        except FileNotFoundError:
            return True
        except ValueError:
            return False
        if (found.manifest_sha256, found.bytes) != (deletion.sha256, deletion.bytes):
            return False
    try:
        if expected_dir:
            shutil.rmtree(path)
        else:
            os.unlink(path)
    except FileNotFoundError:
        return True
    _fsync_dir(path.parent)
    return True


# The pass -------------------------------------------------------------------------------------


@dataclass
class Report:
    counts: Tally[str] = field(default_factory=Tally)

    def add(self, key: str, value: int = 1) -> None:
        self.counts[key] += value

    def as_dict(self) -> dict[str, int]:
        return dict(sorted(self.counts.items()))


@dataclass
class _Sweep:
    remaining: int
    pending: dict[str, Deletion] = field(default_factory=dict)


class Cleanup:
    """One camera's cleanup pass. Idempotent; safe to run from a crashed state."""

    def __init__(
        self,
        camera: str,
        staging: Path,
        catalog: Catalog,
        settings: CleanupSettings,
        *,
        lag: timedelta,
        expected: tuple[int, int, int, int],
        remover: Callable[[Path, Deletion], bool] = remove,
    ) -> None:
        """`expected` is the pipeline's capture grid and geometry: cadence_ms, phase_ms,
        width, height. A chunk recorded with other settings is pinned (`config`)."""
        if camera not in CAMERAS:
            raise ValueError("Unknown camera")
        check_modes(settings.modes)
        self.camera, self.staging, self.catalog, self.settings = camera, staging, catalog, settings
        self.lag, self.remover, self.expected = lag, remover, expected
        self.healthy = True
        self._sizes: dict[str, tuple[tuple[int, ...], int]] = {}
        ENABLED.labels(camera).set(int(settings.enabled))
        STALE_ENABLED.labels(camera).set(int(settings.enabled and settings.stale_enabled))
        for gauge in (ABANDONED_DIRS, ABANDONED_BYTES, ORPHAN_FILES, ORPHAN_BYTES):
            gauge.labels(camera)
        OLDEST_UNFINALIZED.labels(camera)
        UNFINALIZED_BYTES.labels(camera)
        for name in CONDITIONS:
            OLDEST_PINNED.labels(camera, name)
            PINNED_BYTES.labels(camera, name)
            CHUNKS.labels(camera, name)
        CHUNKS.labels(camera, "eligible")
        for kind in ("chunk", "tmp", "render", "orphan"):
            DELETIONS.labels(camera, kind)

    def _render_bytes(self, name: str) -> int:
        """Directory size, re-walked only when the directory or its blocks/ and out/ change
        (a finished segment's directory is static), so frequent urgent passes stay cheap."""
        path = self.staging / name
        stamp = []
        for part in (path, path / "blocks", path / "out"):
            try:
                stamp.append(os.stat(part).st_mtime_ns)
            except FileNotFoundError:
                stamp.append(0)
        cached = self._sizes.get(name)
        if cached is not None and cached[0] == tuple(stamp):
            return cached[1]
        size = tree_bytes(path)
        self._sizes[name] = (tuple(stamp), size)
        return size

    async def _thread(self, function: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.to_thread(function, *args)

    async def run(self, *, dry_run: bool = False) -> dict[str, int]:
        apply = self.settings.enabled and not dry_run
        report = Report()
        try:
            async with self.catalog.locked(self.camera) as held:
                if not held:
                    report.add("skipped_locked")
                    return report.as_dict()
                await self._pass(apply, report)
        except Exception:
            self.healthy = False
            FAILURES.labels(self.camera, "pass").inc()
            raise
        self.healthy = True
        LAST_SUCCESS.labels(self.camera).set(datetime.now(UTC).timestamp())
        return report.as_dict()

    async def _execute(self, deletion: Deletion, report: Report) -> bool:
        try:
            if (
                deletion.camera != self.camera
                or deletion.stale
                or (
                    deletion.kind == "render"
                    and deletion.reason not in {"finalized", "late_render"}
                )
            ):
                raise UnsafeTarget("Wrong camera or cleanup rule")
            done = await self._thread(self.remover, self.staging, deletion)
        except UnsafeTarget:
            # A row that names something outside its class's camera directory: never act.
            FAILURES.labels(self.camera, "unsafe_target").inc()
            report.add("unsafe_target")
            LOG.error("Refused an unsafe staging deletion target (%s)", self.camera)
            return False
        except OSError:
            FAILURES.labels(self.camera, "unlink").inc()
            raise
        if not done:
            # Never delete a chunk whose content no longer matches its decision.
            FAILURES.labels(self.camera, "identity").inc()
            report.add("identity_mismatch")
            return False
        await self._record(deletion, report)
        return True

    async def _record(self, deletion: Deletion, report: Report) -> None:
        await self.catalog.unlinked(deletion)
        DELETIONS.labels(self.camera, deletion.kind).inc()
        report.add(f"deleted_{deletion.kind}")
        report.add("deleted_bytes", deletion.bytes)

    async def _replayable(self, report: Report) -> list[Deletion]:
        """The pending decisions, without those that a failover has dropped. Those a retry may
        act on are first made durable, all in one commit; if that fails, so does the pass."""
        pending = await self.catalog.pending(self.camera)
        # The stale sweeps refuse the others in any case, so they need no write.
        acting = {
            d.id
            for d in pending
            if d.id is not None
            and (
                not d.stale
                or (self.settings.stale_enabled and d.stale_sha256 and d.stale_parent_sha256)
            )
        }
        if not acting:
            return pending
        try:
            durable = await self.catalog.durable(list(acting))
        except Exception as error:
            FAILURES.labels(self.camera, "durability").inc()
            LOG.warning(
                "Pending staging deletions not confirmed durable, files kept (%s, %d, %s)",
                self.camera,
                len(acting),
                type(error).__name__,
            )
            raise
        if lost := acting - durable:
            # Nothing acts on a dropped decision; the rules below may decide on its file afresh.
            report.add("decision_absent", len(lost))
        return [d for d in pending if d.id not in lost]

    async def _same(self, row: ChunkRow, report: Report) -> bool:
        """Re-identify a chunk before deciding: a changed file is never deleted."""
        try:
            found = await self._thread(chunk_identity, self.staging, row.name, row.camera)
        except FileNotFoundError:
            # Possibly transient on a soft mount: skip it now; only a listing of its own hour
            # directory may mark the row missing.
            report.add("vanished")
            return False
        except ValueError:
            found = None
        if found is None or (found.manifest_sha256, found.bytes) != (
            row.manifest_sha256,
            row.bytes,
        ):
            FAILURES.labels(self.camera, "identity").inc()
            report.add("identity_mismatch")
            return False
        return True

    async def _pass(self, apply: bool, report: Report) -> None:
        camera, settings = self.camera, self.settings
        started = time.monotonic()
        now = await self.catalog.now()
        # 1. Resume ordinary cleanup. Stale retries must qualify again in step 7.
        sweep = _Sweep(settings.stale_max_per_pass)
        if apply:
            for deletion in await self._replayable(report):
                if deletion.stale:
                    sweep.pending[deletion.name] = deletion
                    continue
                report.add("resumed")
                await self._execute(deletion, report)
        # 2. Inventory: every well-formed chunk gets a row; nothing without one is touched.
        try:
            names, ignored, hours = await self._thread(scan_sealed, self.staging, camera)
        except OSError:
            FAILURES.labels(camera, "scan").inc()
            raise
        known = await self.catalog.known(names)
        fresh: list[ChunkRow] = []
        # Names read and rejected this pass: the only `.tar` names the orphan sweep considers.
        invalid: set[str] = set()
        for name in names:
            if name in known:
                continue
            if len(fresh) >= settings.batch:
                report.add("inventory_deferred")
                continue
            try:
                fresh.append(await self._thread(chunk_identity, self.staging, name, camera))
            except FileNotFoundError:
                continue
            except ValueError:
                # Not a well-formed chunk of this camera: it gets no row and the P3 rule never
                # touches it; the orphan sweep acts only once it has no chunk header at all.
                invalid.add(name)
                continue
            except OSError:
                FAILURES.labels(camera, "identity").inc()
                report.add("identity_io_error")
        added = await self.catalog.register(fresh)
        report.add("inventoried", len(added))
        listed = set(names)
        present = await self.catalog.present(camera)
        gone = [
            row.id
            for row in present
            if row.name not in listed
            and row.name.rsplit("/", 1)[0] + "/" in hours
            and row.id is not None
        ]
        await self.catalog.missing(gone)
        report.add("missing", len(gone))
        rows = [row for row in present if row.name in listed]
        report.add("unlisted", len(present) - len(rows) - len(gone))
        # Listed files without a present row: invalid, unreadable, or a resolved row's name.
        outside_rows = listed - {row.name for row in rows}
        unindexed = ignored + len(outside_rows)
        UNINDEXED.labels(camera).set(unindexed)
        report.add("unindexed", unindexed)
        # 3. Evaluate the four conditions from catalog rows.
        facts = await self.catalog.facts(
            camera, rows, now, self.lag, settings.preview_refresh_seconds
        )
        eligible: list[ChunkRow] = []
        pinned: dict[str, list[ChunkRow]] = {name: [] for name in CONDITIONS}
        for row in rows:
            assert row.id is not None
            unmet = (
                "config" if row.settings != self.expected else decide(facts[row.id], settings.modes)
            )
            if unmet is None:
                eligible.append(row)
            else:
                pinned[unmet].append(row)

        def age(chunks: list[ChunkRow]) -> float:
            if not chunks:
                return 0.0
            return max(0.0, (now - min(c.window_end for c in chunks)).total_seconds())

        CHUNKS.labels(camera, "eligible").set(len(eligible))
        OLDEST_ELIGIBLE.labels(camera).set(age(eligible))
        for name, kept in pinned.items():
            CHUNKS.labels(camera, name).set(len(kept))
            OLDEST_PINNED.labels(camera, name).set(age(kept))
            PINNED_BYTES.labels(camera, name).set(sum(c.bytes for c in kept))
            report.add(f"pinned_{name}", len(kept))
        report.add("eligible", len(eligible))
        sealed_bytes = sum(row.bytes for row in rows)
        # A decision marks a row deleted before unlink. Include any known names
        # still on disk after retries or in dry runs, without making them eligible.
        if remaining := outside_rows & known:
            sealed_bytes += await self._thread(_remaining_bytes, self.staging, remaining)
        # 4. Delete eligible chunks (decision row first, then unlink).
        if apply:
            for row in eligible:
                assert row.id is not None
                if not await self._same(row, report):
                    continue
                decision = await self.catalog.decide(
                    Deletion(
                        kind="chunk",
                        camera=camera,
                        name=row.name,
                        bytes=row.bytes,
                        reason="p3",
                        chunk_id=row.id,
                        sha256=row.manifest_sha256,
                    )
                )
                if decision is not None and await self._execute(decision, report):
                    sealed_bytes -= row.bytes
            await self._thread(
                remove_empty_hours, self.staging, camera, now - timedelta(hours=settings.tmp_hours)
            )
        BYTES.labels(camera, "sealed").set(sealed_bytes)
        # 5. Other incarnations' stale tmp files.
        before = now - timedelta(hours=settings.tmp_hours)
        stale, tmp_bytes = await self._thread(scan_tmp, self.staging, camera, before)
        report.add("tmp_stale", len(stale))
        for name, size in stale:
            LOG.info("Stale tmp file from another incarnation (%s, %d bytes)", camera, size)
            if apply:
                decision = await self.catalog.decide(
                    Deletion(kind="tmp", camera=camera, name=name, bytes=size, reason="stale_tmp")
                )
                if decision is not None and await self._execute(decision, report):
                    tmp_bytes -= size
        BYTES.labels(camera, "tmp").set(max(0, tmp_bytes))
        # 6. Render directories of finished segments.
        found = await self._thread(scan_render, self.staging, camera)
        states = await self.catalog.renders(camera, [key for _, key, _ in found])
        render_bytes = stuck_bytes = 0
        candidates: list[tuple[str, str, RenderState | None]] = []
        for name, key, recipe in found:
            size = await self._thread(self._render_bytes, name)
            state = states.get(key)
            if state is not None and state.started and not state.finalized:
                stuck_bytes += size
            if state is None or not render_deletable(state, now):
                render_bytes += size
                reason = abandoned(state, recipe, now)
                if reason is not None:
                    candidates.append((name, reason, state))
                continue
            report.add("render_eligible")
            if not apply:
                render_bytes += size
                continue
            decision = await self.catalog.decide(
                Deletion(
                    kind="render",
                    camera=camera,
                    name=name,
                    bytes=size,
                    reason="finalized" if state.finalized else "late_render",
                    segment_id=state.segment_id,
                )
            )
            if decision is None or not await self._execute(decision, report):
                render_bytes += size
        # 7. Abandoned render directories and orphan files, bounded per pass.
        stale_apply = apply and settings.stale_enabled
        render_bytes -= await self._abandoned(candidates, now, stale_apply, sweep, report)
        await self._orphans(invalid, now, stale_apply, sweep, report)
        await self._unmatched(sweep, stale_apply, report)
        BYTES.labels(camera, "render").set(max(0, render_bytes))
        UNFINALIZED_BYTES.labels(camera).set(stuck_bytes)
        oldest = await self.catalog.oldest_unfinalized(camera, now)
        OLDEST_UNFINALIZED.labels(camera).set(oldest)
        seconds = time.monotonic() - started
        PASS_SECONDS.labels(camera).set(seconds)
        event(
            LOG,
            "cleanup_pass",
            camera=camera,
            apply=apply,
            seconds=round(seconds, 1),
            **report.as_dict(),
        )

    def _refuse(self, report: Report) -> str:
        FAILURES.labels(self.camera, "stale_refused").inc()
        report.add("stale_refused")
        return "kept"

    async def _eligible(self, deletion: Deletion, proof: _Proof) -> bool:
        settings = self.settings
        if not (settings.enabled and settings.stale_enabled and deletion.camera == self.camera):
            return False
        now = await self.catalog.now()
        area, _, *parts = deletion.name.split("/")
        if area == "render":
            match = RENDER_DIR.fullmatch(parts[0])
            assert match is not None  # validate_name ran in _inspect
            key = (date.fromisoformat(match[1]), match[2], int(match[3]))
            state = (await self.catalog.renders(self.camera, [key])).get(key)
            reason = abandoned(state, match[4], now)
            hours = settings.abandoned_idle_hours + settings.abandoned_grace_hours
            return (
                reason is not None
                and deletion.reason == f"abandoned_{reason}"
                and deletion.segment_id == (state.segment_id if state else None)
                and proof.newest <= (now - timedelta(hours=hours)).timestamp()
            )
        before = now - timedelta(days=settings.orphan_days)
        if area == "sealed":
            start = datetime.strptime(parts[0], "%Y-%m-%dT%HZ").replace(tzinfo=UTC)
            if start + HOUR >= before:
                return False
        elif TMP_FILE.fullmatch(parts[0]):
            return False
        return proof.newest < before.timestamp() and not await self.catalog.known([deletion.name])

    async def _stale(
        self, candidate: Deletion, apply: bool, sweep: _Sweep, report: Report
    ) -> str:
        """Replay only through a newly eligible candidate. Never replace a missing proof."""
        if not apply:
            return "dry_run"
        pending = sweep.pending.pop(candidate.name, None)
        if pending is not None and (
            not pending.stale_sha256
            or pending.id is None
            or not pending.stale_parent_sha256
            or replace(pending, stale_sha256=None, stale_parent_sha256=None, id=None) != candidate
        ):
            return self._refuse(report)
        if sweep.remaining <= 0:
            report.add("stale_deferred")
            return "deferred"
        sweep.remaining -= 1
        try:
            proof = await self._thread(_inspect, self.staging, pending or candidate)
            if proof is None or proof.size != candidate.bytes:
                return self._refuse(report)
            approved = replace(
                candidate, stale_sha256=proof.digest,
                stale_parent_sha256=_parent_digest(candidate.name, proof.ancestry),
            )
            if pending is None:
                if not await self._eligible(candidate, proof):
                    return self._refuse(report)
                decision = await self.catalog.decide(approved)
                if decision is None:
                    return "already_decided"
            else:
                decision = pending
                report.add("resumed")
            if (
                decision.id is None
                or replace(decision, id=None) != approved
                or not await self._eligible(decision, proof)
            ):
                return self._refuse(report)
            await self._thread(_claim, self.staging, decision, proof)
            if not await self._eligible(decision, proof):
                return self._refuse(report)
            await self._thread(_finish_claim, self.staging, decision, proof)
        except UnsafeTarget, FileNotFoundError:
            return self._refuse(report)
        await self._record(decision, report)
        return "deleted"

    async def _unmatched(self, sweep: _Sweep, apply: bool, report: Report) -> None:
        """Not a candidate this pass. Only a proven, already absent leaf can be settled."""
        for deletion in sweep.pending.values():
            if apply and deletion.id and deletion.stale_sha256 and deletion.camera == self.camera:
                try:
                    if await self._thread(_absent, self.staging, deletion):
                        await self.catalog.unlinked(deletion)
                        report.add("stale_absent")
                        continue
                except UnsafeTarget, FileNotFoundError:
                    pass
            self._refuse(report)

    async def _abandoned(
        self,
        candidates: Sequence[tuple[str, str, RenderState | None]],
        now: datetime,
        apply: bool,
        sweep: _Sweep,
        report: Report,
    ) -> int:
        """Render directories no job can open again: counted once idle past the abandoned age,
        deleted after the grace period. Returns the bytes deleted."""
        settings, camera = self.settings, self.camera
        idle_after = timedelta(hours=settings.abandoned_idle_hours)
        due_after = idle_after + timedelta(hours=settings.abandoned_grace_hours)
        dirs = present_bytes = freed = 0
        for name, reason, state in candidates:
            try:
                # Walked fresh, never from the size cache: any write under it resets the age.
                size, newest = await self._thread(tree_stats, self.staging / name)
            except FileNotFoundError:
                continue
            idle = now - datetime.fromtimestamp(newest, UTC)
            if idle < idle_after:
                continue
            report.add("render_abandoned")
            action = "grace"
            if idle >= due_after:
                report.add("render_abandoned_due")
                action = await self._stale(
                    Deletion(
                        kind="render" if state is not None else "orphan",
                        camera=camera,
                        name=name,
                        bytes=size,
                        reason=f"abandoned_{reason}",
                        segment_id=state.segment_id if state is not None else None,
                    ),
                    apply,
                    sweep,
                    report,
                )
            if action == "deleted":
                freed += size
            else:
                dirs += 1
                present_bytes += size
            event(
                LOG,
                "staging_abandoned_render",
                camera=camera,
                directory=name.rsplit("/", 1)[1],
                reason=reason,
                bytes=size,
                idle_hours=round(idle.total_seconds() / 3600, 1),
                action=action,
            )
        if present_bytes:
            report.add("render_abandoned_bytes", present_bytes)
        ABANDONED_DIRS.labels(camera).set(dirs)
        ABANDONED_BYTES.labels(camera).set(present_bytes)
        return freed

    async def _orphans(
        self, invalid: set[str], now: datetime, apply: bool, sweep: _Sweep, report: Report
    ) -> None:
        """Files no catalog row can cover, older than the orphan age."""
        camera = self.camera
        before = now - timedelta(days=self.settings.orphan_days)
        try:
            orphans = await self._thread(scan_orphans, self.staging, camera, before, invalid)
        except OSError:
            FAILURES.labels(camera, "scan").inc()
            raise
        count = present_bytes = 0
        for name, size in orphans:
            report.add("orphan")
            action = await self._stale(
                Deletion(kind="orphan", camera=camera, name=name, bytes=size, reason="orphan"),
                apply,
                sweep,
                report,
            )
            if action != "deleted":
                count += 1
                present_bytes += size
            # The area only: names under sealed/ and tmp/ are not logged.
            event(
                LOG,
                "staging_orphan",
                camera=camera,
                area=name.split("/", 1)[0],
                bytes=size,
                action=action,
            )
        if present_bytes:
            report.add("orphan_bytes", present_bytes)
        ORPHAN_FILES.labels(camera).set(count)
        ORPHAN_BYTES.labels(camera).set(present_bytes)


class Housekeeping:
    """The pipeline's housekeeping loop (`run`), beside the render loop: watermark every tick,
    cleanup every interval, or every minute under urgent pressure. Failures are counted, never
    fatal."""

    def __init__(self, cleanup: Cleanup, pressure: Pressure) -> None:
        self.cleanup, self.pressure = cleanup, pressure
        self.next_pass = 0.0
        self.last_pass = float("-inf")
        self._statvfs: asyncio.Task[Any] | None = None
        self._pass: asyncio.Task[None] | None = None
        self.clock: Callable[[], float] = time.monotonic
        self._statvfs_logged = float("-inf")

    async def _level(self) -> None:
        # One statvfs in flight at most: a hung soft mount must not pile up threads.
        if self._statvfs is not None and self._statvfs.done() and not self._statvfs.cancelled():
            self._statvfs.exception()  # retrieved here; a timed-out read may finish later
            self._statvfs = None
        if self._statvfs is None:
            self._statvfs = asyncio.ensure_future(
                asyncio.to_thread(self.pressure.update, dependency_healthy=self.cleanup.healthy)
            )
        try:
            await asyncio.wait_for(asyncio.shield(self._statvfs), 30)
        except (OSError, TimeoutError) as error:
            FAILURES.labels(self.cleanup.camera, "statvfs").inc()
            self._log_statvfs_failure(error)

    def _log_statvfs_failure(self, error: OSError) -> None:
        """One warning per camera per `STATVFS_LOG_INTERVAL` (#19): the counter alone did not
        say whether a failure was the 30 s timeout or an OSError, or which errno. The line
        carries the camera, the exception type and the errno name, never the path."""
        now = self.clock()
        if now < self._statvfs_logged + STATVFS_LOG_INTERVAL:
            return
        self._statvfs_logged = now
        code = error.errno if isinstance(error.errno, int) else None
        event(
            LOG,
            "staging_statvfs_failed",
            logging.WARNING,
            camera=self.cleanup.camera,
            error=type(error).__name__,
            errno=errno.errorcode.get(code, str(code)) if code is not None else None,
        )

    def render_allowed(self) -> bool:
        """Above the render stop (97 %) the pipeline adds no mezzanine bytes (finalize still
        runs). Below it rendering continues even at the 90 % collector stop: it frees input."""
        return self.pressure.render_allowed()

    async def tick(self, monotonic: float) -> None:
        """Pressure every loop; a due cleanup pass starts as a background task (#146), so the
        render loop never waits for an inventory or deletion pass."""
        await self._level()
        if self._pass is not None and not self._pass.done():
            return
        if monotonic < self.next_pass and not (
            self.pressure.urgent and monotonic >= self.last_pass + URGENT_INTERVAL
        ):
            return
        self.last_pass = monotonic
        self.next_pass = monotonic + self.cleanup.settings.interval_seconds
        self._pass = asyncio.create_task(self._run_pass())

    async def run(
        self,
        stop: asyncio.Event,
        period: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Tick on its own loop beside the render loop, like the preview producer. A segment
        finalize encodes for up to about 80 minutes inside one render-loop step; ticking from
        that loop stopped cleanup and the pressure level for the whole encode (2026-11-05,
        `WeatherStagingCleanupStale`). Returns once `stop` is set and the pass in flight ends."""
        while not stop.is_set():
            try:
                await self.tick(clock())
            except Exception as error:
                FAILURES.labels(self.cleanup.camera, "pass").inc()
                LOG.error("Housekeeping failed (%s, %s)", self.cleanup.camera, type(error).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), period)
        await self.wait()

    async def wait(self) -> None:
        """Await the pass in flight, if any (shutdown and tests)."""
        if self._pass is not None:
            await asyncio.shield(self._pass)

    async def _run_pass(self) -> None:
        try:
            await self.cleanup.run()
        except Exception as error:
            # Never log paths or SQL; the type and camera suffice.
            LOG.error("Staging cleanup failed (%s, %s)", self.cleanup.camera, type(error).__name__)
