# SPDX-License-Identifier: MIT
"""Streaming per-segment renderer: sealed frames -> durable intra mezzanine blocks.

Output frames are owned in contiguous blocks of at most 60. A block renders once its last
shutter has closed and every chunk that could hold a contributing frame has had time to seal
(`shutter end + 2 intervals + chunk_seconds + 30 s`); chunks sealed later are counted `late`.
Each block reads only the frames that can touch its shutters, decodes each once with the pinned
FFmpeg (a frame FFmpeg cannot decode is a per-slot reject that never aborts the block), and
integrates them in linear light. Only a few frames and accumulators are in memory at once.

A block is durable after its Matroska file is fsynced, reads back from the staging share as the
bytes this node wrote, passes a strict decode of that stored copy, and is linked into `blocks/`
beside its metadata; a crash leaves a `.tmp-*` file that the next run removes.
Because the mezzanine is intra-only, a resumed block produces the same decoded frames.
"""

import contextlib
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from weather.timemodel import FrameMap

from . import metrics
from .exposure import Geometry, overlap
from .ffmpeg import BlockEncoder, decode_jpeg, validate_block
from .intake import Candidate, ChunkIndex, Expected, FrameDeferred, IntakeError, drop_cached
from .light import to_linear, to_srgb
from .recipe import MAX_BLOCK, SLATE_RGB, Recipe

LOG = logging.getLogger("weather.pipeline")
SEAL_MARGIN = 30


@dataclass(frozen=True)
class SegmentJob:
    camera: str
    cycle_date: date
    kind: str
    revision: int
    starts_at: datetime
    ends_at: datetime
    frames: int

    @property
    def key(self) -> str:
        return f"{self.cycle_date.isoformat()}_{self.kind}_r{self.revision}"

    @property
    def frame_map(self) -> FrameMap:
        return FrameMap(self.starts_at, self.ends_at, self.frames)


class ChunkStage(Protocol):
    """Per-frame hook for products that share the decode (#37 keograms, #38 hourly
    candidates, #39 previews). `frame` is called once per accepted owned frame each time its
    block renders, so implementations must be idempotent by slot. `commit` is called once the
    block's frames are integrated and before the block becomes durable: whatever a stage
    stores there is committed before #19 may release the block's chunks. A stage that raises
    from `commit` defers the block for retry."""

    def frame(self, job: SegmentJob, candidate: Candidate, rgb: NDArray[np.uint8]) -> None: ...

    def commit(self, job: SegmentJob, first: int, last: int) -> None: ...


def micros(value: Fraction) -> str:
    """Exact microsecond integer text for a slot key or time (grid keys are whole ms)."""
    return str(value.numerator * 1_000_000 // value.denominator)


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".tmp-{path.name}")
    with tmp.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    fsync_dir(path.parent)


# Bytes per read while hashing.
HASH_CHUNK = 1 << 20
# A paced read that falls behind (a stalled share, a busy encoder) may make up this much time by
# reading faster. Without the bound it made up all of a block, about a gigabyte in one burst.
PACE_CREDIT_SECONDS = 5.0


class Pacer:
    """Holds a read to `rate` bytes per second (None: unpaced). Over any time T it lets through
    at most `rate` * (T + PACE_CREDIT_SECONDS) bytes and one chunk."""

    def __init__(
        self, rate: float | None, clock: Callable[[], float], sleep: Callable[[float], object]
    ) -> None:
        self.rate, self.clock, self.sleep = rate, clock, sleep
        self._due = clock()

    def wait(self, size: int) -> float:
        """After reading `size` bytes: sleep until they are due; the seconds slept."""
        if not self.rate:
            return 0.0
        now = self.clock()
        self._due = max(self._due + size / self.rate, now - PACE_CREDIT_SECONDS)
        ahead = self._due - now
        if ahead <= 0:
            return 0.0
        self.sleep(ahead)
        return ahead


def file_sha256(
    path: Path,
    *,
    bytes_per_second: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    on_read: Callable[[int, float], None] | None = None,
) -> str:
    """SHA-256 of a file read in 1 MiB chunks. With `bytes_per_second`, the read is paced so
    that its mean rate from the first byte stays at or under that rate (`Pacer`);
    `on_read(bytes, slept_seconds)` is called after every chunk."""
    digest = hashlib.sha256()
    pacer = Pacer(bytes_per_second, clock, sleep)
    with path.open("rb") as handle:
        while chunk := handle.read(HASH_CHUNK):
            digest.update(chunk)
            slept = pacer.wait(len(chunk))
            if on_read is not None:
                on_read(len(chunk), slept)
    return digest.hexdigest()


class BlockReadbackError(RuntimeError):
    """The staging share returned other bytes for a finished block than this node wrote. The
    block is discarded and rendered again, while its source chunks still exist."""

    # The worker logs `stage` as the failure's detail.
    stage = "block_readback"

    def __init__(self) -> None:
        super().__init__("Mezzanine block differs when read back from the staging share")


def stored_sha256(path: Path) -> str:
    """Fsync a finished file and return the SHA-256 of the copy the staging share holds.

    The first read hashes the pages the writer left in this node's cache; the second, after they
    are dropped, hashes what the server returns. A copy damaged on its way to the share, or in
    this node's memory after it was written, makes them differ. A check of the cached pages
    alone cannot see that, and finalize would find it only after the source chunks are gone."""
    with path.open("rb") as handle:
        os.fsync(handle.fileno())
    written = file_sha256(path)
    drop_cached(path)
    stored = file_sha256(path)
    if stored != written:
        raise BlockReadbackError
    return stored


def canonical(document: Any) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@dataclass
class _Accumulator:
    sum: NDArray[np.float32] | None = None
    weight: Fraction = Fraction(0)
    weight32: np.float32 = np.float32(0)


class SegmentRenderer:
    def __init__(
        self,
        job: SegmentJob,
        *,
        staging: Path,
        expected: Expected,
        recipe: Recipe,
        index: ChunkIndex,
        block: int = MAX_BLOCK,
        chunk_seconds: int = 60,
        stages: Sequence[ChunkStage] = (),
        after_block: Callable[[int], None] | None = None,
    ) -> None:
        if not 1 <= block <= MAX_BLOCK:
            raise ValueError("Block size must be 1..60 frames")
        self.job, self.expected, self.recipe, self.index = job, expected, recipe, index
        self.block, self.chunk_seconds, self.stages = block, chunk_seconds, tuple(stages)
        self.after_block = after_block
        self.geometry = Geometry.of(job.frame_map, expected.interval, recipe.shutter_degrees)
        self.directory = staging / "render" / job.camera / f"{job.key}-{recipe.id}"
        self.blocks_dir = self.directory / "blocks"
        self.blocks_dir.mkdir(parents=True, exist_ok=True)
        # os.scandir raises on a failing share; Path.glob would silently list nothing and a
        # restart would resume at frame 0 over input #19 may already have released.
        for name in self._listing():
            if name.startswith(".tmp-"):
                (self.blocks_dir / name).unlink(missing_ok=True)
        self.metas = self._load()
        if self.metas:
            # A block whose link was not yet synced (an error, or a kill, right after it) must be
            # durable before its source chunks are released.
            fsync_dir(self.blocks_dir)
        self.slate = np.full(
            (expected.height, expected.width, 3), SLATE_RGB, dtype=np.uint8
        ).tobytes()

    # Durable state -------------------------------------------------------------------------

    def _listing(self) -> list[str]:
        with os.scandir(self.blocks_dir) as entries:
            return sorted(entry.name for entry in entries)

    def _load(self) -> list[dict[str, Any]]:
        """Contiguous durable blocks from frame 0; anything after a hole is re-rendered.
        Every listing or stat error propagates: only a definite absence is a hole."""
        metas = []
        names = set(self._listing())
        for name in sorted(n for n in names if n.endswith(".json") and not n.startswith(".")):
            meta = json.loads((self.blocks_dir / name).read_text())
            if meta.get("recipe") != self.recipe.id or f"{name[:-5]}.mkv" not in names:
                continue
            metas.append(meta)
        metas.sort(key=lambda meta: int(meta["first"]))
        contiguous: list[dict[str, Any]] = []
        for meta in metas:
            expected_first = contiguous[-1]["last"] if contiguous else 0
            if meta["first"] != expected_first:
                break
            contiguous.append(meta)
        return contiguous

    @property
    def rendered(self) -> int:
        return int(self.metas[-1]["last"]) if self.metas else 0

    @property
    def complete(self) -> bool:
        return self.rendered == self.job.frames

    def released_through(self) -> Fraction | None:
        """Slot key below which this segment will never read another frame (#19).

        Blocks read by source time; a frame's source time trails its slot key by at most
        `max_lag`, so the next block's earliest read (its window start) is converted to the
        smallest slot key that can still be read there. A complete mezzanine reads nothing."""
        if not self.metas:
            return None
        if self.complete:
            return self.geometry.end
        owned_end = self.geometry.owned(0, self.rendered)[1]
        window_start = max(self.geometry.start, owned_end - 2 * self.expected.interval)
        return window_start - self.expected.max_lag

    def block_paths(self) -> list[Path]:
        return [self.blocks_dir / f"{int(meta['first']):05d}.mkv" for meta in self.metas]

    def ready_at(self, last: int) -> Fraction:
        """Wall time (UTC seconds) after which output frames before `last` may render."""
        shutter_end = self.geometry.shutter(last - 1)[1]
        return shutter_end + 2 * self.expected.interval + self.chunk_seconds + SEAL_MARGIN

    def next_block(self) -> tuple[int, int] | None:
        if self.complete:
            return None
        first = self.rendered
        return first, min(first + self.block, self.job.frames)

    # Rendering -----------------------------------------------------------------------------

    def advance(self, now: Fraction, *, limit: int | None = None) -> int:
        """Render every block that is ready at `now`; returns how many were rendered."""
        count = 0
        while (span := self.next_block()) is not None and now >= self.ready_at(span[1]):
            if limit is not None and count >= limit:
                break
            self.render_block(*span)
            count += 1
            if self.after_block is not None:
                self.after_block(span[1])
        return count

    def _read(self, candidate: Candidate, rest: Iterable[Candidate]) -> bytes:
        """One frame's verified bytes. When it defers the block, the block's other frames are
        read once too, so that all its damaged frames share this one deferral."""
        try:
            return self.index.read_frame(candidate, "film")
        except FrameDeferred:
            for other in rest:
                with contextlib.suppress(FrameDeferred, IntakeError):
                    self.index.read_frame(other, "film")
            raise

    def render_block(self, first: int, last: int) -> dict[str, Any]:
        g, expected = self.geometry, self.expected
        owned = g.owned(first, last)
        shutter_lo, shutter_hi = g.shutter(first)[0], g.shutter(last - 1)[1]
        margin = 2 * expected.interval
        lo = max(g.start, min(shutter_lo, owned[0]) - margin)
        hi = min(g.end, max(shutter_hi, owned[1]) + margin)
        final = last == self.job.frames
        # The final block also judges slots just before b whose capture landed at or after b:
        # they count toward this segment's slot coverage, though their pixels belong to the next.
        tail_end = g.end + expected.max_lag if final else hi
        self.index.refresh(lo, tail_end)
        window = self.index.window(lo, hi)
        own = self.index.window(*owned)
        tail = self.index.window(g.end, tail_end) if final else None
        judged = [c for c in tail.frames if c.slot < g.end] if tail is not None else []
        slots: dict[str, str] = {}
        # Counted once the block is durable: a deferred or failed block decides nothing.
        rejects: list[str] = []
        if self.index.unreadable:
            # A chunk that could hold this block's frames failed to read: never make a block
            # durable without it. The next loop retries.
            raise OSError("Sealed chunk unreadable; block deferred")
        for slot, (source_time, reason) in window.rejected.items():
            if owned[0] <= source_time < owned[1]:
                slots[micros(slot)] = reason
                rejects.append(reason)
        width = g.width
        threshold = self.recipe.min_exposure_coverage
        accumulators: dict[int, _Accumulator] = {}
        frames_meta: list[dict[str, Any]] = []
        inputs: set[tuple[str, str]] = set()
        max_upper: Fraction | None = None
        tmp = self.blocks_dir / f".tmp-{first:05d}.mkv"
        encoder = BlockEncoder(tmp, expected.width, expected.height)
        state = {"next": first}

        def emit_through(boundary: Fraction | None) -> None:
            while state["next"] < last and (
                boundary is None or g.shutter(state["next"])[1] <= boundary
            ):
                k = state["next"]
                item = accumulators.pop(k, _Accumulator())
                cover = item.weight / width
                if item.sum is not None and item.weight > 0 and cover >= threshold:
                    pixels = to_srgb(item.sum / item.weight32).tobytes()
                    slate = False
                else:
                    pixels, slate = self.slate, True
                encoder.write(pixels)
                frames_meta.append(
                    {
                        "coverage": round(float(cover), 6),
                        "slate": slate,
                        "sha256": hashlib.sha256(pixels).hexdigest(),
                    }
                )
                state["next"] += 1

        def contribute(
            candidate: Candidate, rgb: bytes, support: tuple[Fraction, Fraction]
        ) -> None:
            nonlocal max_upper
            ks = [k for k in g.overlapping(support) if first <= k < last]
            weights = [(k, overlap(g.shutter(k), support)) for k in ks]
            weights = [(k, w) for k, w in weights if w > 0]
            if weights:
                linear = to_linear(
                    np.frombuffer(rgb, dtype=np.uint8).reshape(expected.height, expected.width, 3)
                )
                inputs.add((micros(candidate.slot), candidate.sha256))
                for k, w in weights:
                    item = accumulators.setdefault(k, _Accumulator())
                    w32 = np.float32(float(w))
                    term = linear * w32
                    if item.sum is None:
                        item.sum = term
                    else:
                        item.sum += term
                    item.weight += w
                    item.weight32 = np.float32(item.weight32 + w32)
            emit_through(support[1])

        try:
            previous: Fraction | None = None
            pending: tuple[Candidate, bytes] | None = None
            for position, candidate in enumerate([*window.frames, None], 1):
                decoded: tuple[Candidate, bytes] | None = None
                if candidate is not None:
                    verdict: str | None = None
                    rgb: bytes | None = None
                    try:
                        data = self._read(candidate, [*window.frames[position:], *judged])
                        rgb = decode_jpeg(data, expected.width, expected.height)
                    except IntakeError:
                        verdict = "changed"
                    is_owned = owned[0] <= candidate.time < owned[1]
                    if rgb is None:
                        verdict = verdict or "decode"
                        if is_owned:
                            slots[micros(candidate.slot)] = verdict
                            rejects.append(verdict)
                        continue
                    decoded = (candidate, rgb)
                    if is_owned:
                        slots[micros(candidate.slot)] = "ok"
                        assert candidate.upper is not None
                        max_upper = (
                            candidate.upper
                            if max_upper is None
                            else max(max_upper, candidate.upper)
                        )
                        if self.stages:
                            array = np.frombuffer(rgb, dtype=np.uint8).reshape(
                                expected.height, expected.width, 3
                            )
                            for stage in self.stages:
                                stage.frame(self.job, candidate, array)
                if pending is not None:
                    current, current_rgb = pending
                    following = decoded[0].time if decoded is not None else None
                    contribute(current, current_rgb, g.support(current.time, previous, following))
                    previous = current.time
                pending = decoded
            emit_through(None)
            encoder.close()
            if tail is not None:

                def judge(slot: Fraction, verdict: str) -> None:
                    # Another attempt for the slot may already be accepted: never downgrade it.
                    if slots.get(micros(slot)) != "ok":
                        slots[micros(slot)] = verdict

                for slot, (_, reason) in tail.rejected.items():
                    if slot < g.end:
                        judge(slot, reason)
                for position, candidate in enumerate(judged, 1):
                    try:
                        data = self._read(candidate, judged[position:])
                        good = decode_jpeg(data, expected.width, expected.height)
                        judge(candidate.slot, "ok" if good is not None else "decode")
                    except IntakeError:
                        judge(candidate.slot, "changed")
            try:
                stored = stored_sha256(tmp)
            except BlockReadbackError:
                metrics.READBACK_FAILURES.labels(self.job.camera).inc()
                raise
            # After the read-back, so the strict decode judges the stored copy.
            validate_block(tmp, last - first)
        except BaseException:
            encoder.abort()
            tmp.unlink(missing_ok=True)
            raise
        meta = {
            "schema_version": 1,
            "recipe": self.recipe.id,
            # Build provenance per block: a resumed mezzanine may span an image upgrade.
            "encoder": self.recipe.encoder,
            "image": self.recipe.image,
            "first": first,
            "last": last,
            "mkv_sha256": stored,
            "frames": frames_meta,
            "slots": dict(sorted(slots.items())),
            "inputs": sorted(inputs),
            "max_upper": micros(max_upper) if max_upper is not None else None,
            # Counted over the owned range only, so blocks never double count.
            "duplicates": own.duplicates,
            "reported_losses": own.reported_losses,
        }
        if len(frames_meta) != last - first:
            raise RuntimeError("Block frame count mismatch")
        # Metadata first, then the block itself: the .mkv link is the commit point. A durable
        # block is never replaced (link fails with EEXIST): a resume that lost sight of it
        # must not overwrite good frames with slates.
        target = self.blocks_dir / f"{first:05d}.mkv"
        try:
            os.lstat(target)  # any error but a definite absence propagates
        except FileNotFoundError:
            pass
        else:
            tmp.unlink(missing_ok=True)
            raise FileExistsError("Durable block already exists")
        # Stages (#37 keogram bins) commit before the block can become durable.
        try:
            for stage in self.stages:
                stage.commit(self.job, first, last)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        durable_write(self.blocks_dir / f"{first:05d}.json", canonical(meta))
        os.link(tmp, target)
        # Committed, whatever the clean-up below does: record the block, or every retry would
        # meet it as a stranger's and refuse to replace it. Count this decision too.
        self.metas.append(meta)
        camera = self.job.camera
        for reason in rejects:
            metrics.REJECTS.labels(camera, reason).inc()
        for frame in frames_meta:
            metrics.FRAMES.labels(camera, "gap" if frame["slate"] else "rendered").inc()
        # The tail's lost slots included, which are not in `rejects`.
        lost = sum(verdict == "changed" for verdict in slots.values())
        metrics.FRAMES_LOST.labels(camera, "film").inc(lost)
        tmp.unlink()
        fsync_dir(self.blocks_dir)
        metrics.LAG.labels(self.job.camera).set(time.time() - float(owned[1]))
        metrics.rendered_through(self.job.camera, float(owned[1]))
        return meta
