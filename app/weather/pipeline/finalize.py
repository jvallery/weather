# SPDX-License-Identifier: MIT
"""Segment boundary: concatenate, encode three renditions, validate, posters, sidecar, publish.

`prepare` is deterministic and resumable: it writes `result.json` (RenderResult, sidecar and
file list) with fsync + rename only after every output validated, and a later run reuses it.
`publish` hands the prepared product to #18 with the expected revision recorded at prepare
time, so a process killed between validate and publish, or between publish and the segment
update, commits exactly one publication: the retry is recognized as the same content.
"""

import hashlib
import io
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from weather.logs import event
from weather.publish.model import Product, ProductFile
from weather.publish.publisher import Publisher
from weather.timemodel import Segment

from . import gapfill, metrics
from .ffmpeg import (
    Expect,
    FFmpegError,
    MezzanineReader,
    RenditionSpec,
    ValidationError,
    damaged_frame,
    encode_renditions,
    extract_frame,
    validate_rendition,
)
from .intake import utc
from .recipe import Recipe
from .render import (
    HASH_CHUNK,
    BlockReadbackError,
    Pacer,
    SegmentRenderer,
    canonical,
    durable_write,
    file_sha256,
    fsync_dir,
    micros,
    stored_sha256,
)
from .result import (
    EMBARGO,
    Build,
    ExposureCoverage,
    FilledRun,
    Poster,
    RenderResult,
    Rendition,
    SlotCoverage,
)

LOG = logging.getLogger("weather.pipeline")


type BlockStats = dict[Path, tuple[int, int]]


def block_stats(paths: Iterable[Path]) -> BlockStats:
    """Size and modification time at the start of an attempt. Propagate every stat error."""
    result = {}
    for path in paths:
        info = path.stat()
        result[path] = (info.st_size, info.st_mtime_ns)
    return result


class BlocksChanged(RuntimeError):
    """A durable block no longer matches the metadata this renderer loaded. Either the file
    changed (damage) or an operator repaired the block and its json: the worker
    drops its cached renderer so the next attempt reloads the durable metadata."""

    def __init__(self, message: str, stats: BlockStats | None = None) -> None:
        super().__init__(message)
        self.stats = stats


class OutputReadbackError(RuntimeError):
    """The staging share returned other bytes for a finished rendition or poster than this node
    wrote. Nothing is recorded; the next attempt encodes again."""

    # The worker logs `stage` as the failure's detail.
    stage = "output_readback"

    def __init__(self) -> None:
        super().__init__("Film output differs when read back from the staging share")


RESULT = "result.json"
# (width, JPEG role, WebP role); `poster` is the role the public catalog view exposes.
POSTERS = (
    (1920, "poster", "poster_webp"),
    (960, "poster_960", "poster_webp960"),
    (480, "poster_480", "poster_webp480"),
)
# Native was 20 until 2026-12: it held 80% of the media bytes, and a year of it did not fit the
# bucket. docs/operations/media.md ("Media bucket capacity") has the figures behind each value.
CRF = {"native": 30, "web": 21, "mobile": 23}
WIDTHS = {"native": None, "web": 1920, "mobile": 1280}
PUBLISH_DEADLINE = timedelta(hours=1)


def _stored_output(path: Path, camera: str) -> str:
    """The SHA-256 of an output as the share holds it, as for the mezzanine blocks."""
    try:
        return stored_sha256(path)
    except BlockReadbackError:
        metrics.OUTPUT_FAILURES.labels(camera, "prepare").inc()
        raise OutputReadbackError from None


@dataclass(frozen=True)
class Prepared:
    result: RenderResult
    sidecar: dict[str, Any]
    files: tuple[dict[str, Any], ...]

    def document(self) -> dict[str, Any]:
        return {
            "result": self.result.model_dump(mode="json"),
            "sidecar": self.sidecar,
            "files": list(self.files),
        }

    @classmethod
    def load(cls, path: Path) -> Prepared:
        value = json.loads(path.read_text())
        return cls(
            RenderResult.model_validate(value["result"]),
            value["sidecar"],
            tuple(value["files"]),
        )


def even(value: int) -> int:
    return max(2, value - value % 2)


def rendition_specs(width: int, height: int) -> list[RenditionSpec]:
    """Native, web and mobile: even dimensions, aspect kept, never upscaled."""
    specs = []
    for role in ("native", "web", "mobile"):
        target = WIDTHS[role]
        w = even(width if target is None else min(target, width))
        h = even(round(Fraction(height * w, width))) if target is not None else even(height)
        specs.append(RenditionSpec(role, w, h, CRF[role]))
    return specs


def slot_state(fraction: Fraction, recipe: Recipe) -> tuple[str, str | None]:
    if fraction >= recipe.slot_normal:
        return "published", None
    if fraction >= recipe.slot_partial:
        return "partial", "partial_coverage"
    if fraction >= recipe.slot_available:
        return "partial", "low_coverage"
    return "unavailable", "insufficient_coverage"


def gap_ranges(slates: list[bool]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for index, slate in enumerate(slates):
        if not slate:
            continue
        if ranges and ranges[-1][1] == index:
            ranges[-1] = (ranges[-1][0], index + 1)
        else:
            ranges.append((index, index + 1))
    return ranges


def poster_frame(slates: list[bool]) -> int | None:
    """The observed frame nearest the middle (earlier on a tie)."""
    middle = len(slates) // 2
    candidates = [k for k, slate in enumerate(slates) if not slate]
    return min(candidates, key=lambda k: (abs(k - middle), k)) if candidates else None


def _write_image(image: Image.Image, path: Path, extension: str) -> None:
    buffer = io.BytesIO()
    if extension == "jpg":
        image.save(buffer, format="JPEG", quality=88, optimize=False, progressive=False)
    else:
        image.save(buffer, format="WEBP", quality=82, method=4)
    durable_write(path, buffer.getvalue())


def write_posters(image: Image.Image, out: Path, frame: int) -> list[Poster]:
    """The six poster roles of one frame (JPEG and WebP at 1920, 960 and 480 px wide, never
    upscaled), written to `<role>.<extension>` in `out`. Pillow writes no EXIF or GPS. Finalize
    and the human poster choice (#78) use the same derivatives."""
    posters: list[Poster] = []
    for target, jpeg_role, webp_role in POSTERS:
        width = min(target, image.width)
        height = max(1, round(image.height * width / image.width))
        scaled = (
            image
            if width == image.width
            else image.resize((width, height), Image.Resampling.LANCZOS)
        )
        for extension, role in (("jpg", jpeg_role), ("webp", webp_role)):
            name = f"{role}.{extension}"
            _write_image(scaled, out / name, extension)
            posters.append(
                Poster(
                    role=role,
                    extension=extension,  # type: ignore[arg-type]
                    width=width,
                    height=height,
                    frame=frame,
                    sha256=file_sha256(out / name),
                    bytes=(out / name).stat().st_size,
                )
            )
    return posters


# (block path, recorded sha256) -> first damaged frame index or None. A stuck segment retries
# every 30 min; each block (about a minute of decoding at 4K) is checked once per process.
_BLOCK_DAMAGE: dict[tuple[str, str], int | None] = {}


def damaged_blocks(metas: list[dict[str, Any]], blocks: list[Path]) -> list[tuple[int, int]]:
    """(block first frame, segment frame) of every block whose decode fails, first damaged
    frame per block. Only called after a mezzanine decode failed."""
    damaged: list[tuple[int, int]] = []
    for meta, block in zip(metas, blocks, strict=True):
        first = int(meta["first"])
        key = (str(block), str(meta["mkv_sha256"]))
        if key not in _BLOCK_DAMAGE:
            _BLOCK_DAMAGE[key] = damaged_frame(block, int(meta["last"]) - first)
        index = _BLOCK_DAMAGE[key]
        if index is not None:
            damaged.append((first, first + index))
    return damaged


def verify_rate(
    cap: float | None,
    remaining_bytes: int,
    seconds_left: float | None,
    ceiling: float | None = None,
) -> float | None:
    """The read rate for the rest of the hash check: `cap`, raised just enough to finish the
    remaining bytes by the check's budget (`seconds_left`), but never above `ceiling`, also once
    the budget is spent. Every camera can be late at the same moment (a release restarts all
    three pipelines), so each stays inside its own share of the total without knowing about the
    others. A cap above the ceiling is kept; without a ceiling the cap is never raised. None
    (unpaced) only without a cap."""
    if cap is None:
        return None
    if seconds_left is None:
        return cap
    top = max(cap, ceiling or cap)
    if seconds_left <= 0:
        return top
    return max(cap, min(top, remaining_bytes / seconds_left))


class HashedBlocks:
    """Finalize's single read of the mezzanine (`ffmpeg.PipedBlocks`).

    Each block reaches the encoding FFmpeg through its own pipe and is hashed as it is fed, so
    the staging share serves every mezzanine byte once per finalize instead of twice (a hash
    pass, then the encode). The read is paced like the former hash pass: `rate(remaining
    bytes)` is the rate for the next block, None for unpaced. A block whose digest differs from
    its recorded `mkv_sha256` stops the feed and kills FFmpeg; `changed` names it, and the
    caller discards whatever FFmpeg wrote. If FFmpeg stops reading early (it failed, or needed
    no more bytes) every remaining byte is still hashed, so a changed block is always found."""

    def __init__(
        self,
        blocks: Sequence[Path],
        expected: Sequence[str],
        *,
        rate: Callable[[int], float | None] = lambda remaining: None,
        on_read: Callable[[int, float], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if len(blocks) != len(expected):
            raise ValueError("Every block needs its recorded hash")
        self.blocks, self.expected = list(blocks), list(expected)
        # Reuse the stats needed for pacing. A repair during a long encode must be
        # visible on retry, so snapshot before reading, never after a mismatch.
        self.stats = block_stats(self.blocks)
        self.rate, self.on_read, self.clock = rate, on_read, clock
        self._stop = threading.Event()
        # The feeder's waits end at once on abort; a later `verdict` paces with a plain sleep.
        self.sleep = sleep if sleep is not None else self._stop.wait
        self._verdict_sleep = sleep if sleep is not None else time.sleep
        self.changed: int | None = None
        self.error: BaseException | None = None
        self.hashed = 0
        pipes = [os.pipe() for _ in self.blocks]
        self.fds = tuple(read for read, _ in pipes)
        self._reads = set(self.fds)
        self._writes = [write for _, write in pipes]
        self._open = set(self._writes)
        listing = "".join(f"file 'pipe:{fd}'\n" for fd in self.fds)
        # Pipe numbers belong to this process, so the listing goes to local scratch, not staging.
        with tempfile.NamedTemporaryFile("w", suffix=".ffconcat", delete=False) as handle:
            handle.write("ffconcat version 1.0\n" + listing)
        self.listing = Path(handle.name)
        self._process: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None

    def start(self, process: subprocess.Popen[bytes]) -> None:
        self._process = process
        # The child holds the read ends now; without the parent's copies a dead child is EPIPE.
        self._close_reads()
        self._thread = threading.Thread(target=self._feed, name="mezzanine-feed", daemon=True)
        self._thread.start()

    def abort(self) -> None:
        self._stop.set()

    def close(self) -> None:
        if self._thread is not None:
            self._thread.join()
        self._close_reads()
        for write in list(self._open):
            self._close_write(write)
        self.listing.unlink(missing_ok=True)

    def _close_reads(self) -> None:
        for read in list(self._reads):
            self._reads.discard(read)
            os.close(read)

    def _close_write(self, write: int) -> None:
        if write in self._open:
            self._open.discard(write)
            os.close(write)

    def _kill(self) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.kill()

    def _feed(self) -> None:
        try:
            remaining = sum(self.stats[block][0] for block in self.blocks)
            alive = True
            for index, (block, write) in enumerate(zip(self.blocks, self._writes, strict=True)):
                pacer = Pacer(self.rate(remaining), self.clock, self.sleep)
                digest = hashlib.sha256()
                done = 0
                with block.open("rb") as handle:
                    while chunk := handle.read(HASH_CHUNK):
                        if self._stop.is_set():
                            return
                        digest.update(chunk)
                        done += len(chunk)
                        if alive:
                            alive = self._write(write, chunk)
                        slept = pacer.wait(len(chunk))
                        if self.on_read is not None:
                            self.on_read(len(chunk), slept)
                self._close_write(write)
                remaining -= done
                self.hashed = index + 1
                if digest.hexdigest() != self.expected[index]:
                    self.changed = index
                    self._kill()
                    return
        except BaseException as error:  # handed to the caller by `verdict`
            self.error = error
            self._kill()
        finally:
            for write in list(self._open):
                self._close_write(write)

    def _write(self, fd: int, chunk: bytes) -> bool:
        view = memoryview(chunk)
        try:
            while view:
                view = view[os.write(fd, view) :]
        except BrokenPipeError:
            return False  # FFmpeg stopped reading; keep hashing the rest
        return True

    def verdict(self, discard: Sequence[Path] = ()) -> None:
        """After `close`: re-raise a read error, or raise BlocksChanged (removing `discard`, the
        outputs FFmpeg wrote from the changed bytes) if a block differs from its record. A feed
        stopped early (its FFmpeg was killed after another failure) first hashes the blocks it
        had not finished, at the same pace."""
        if self.error is None and self.changed is None and self.hashed < len(self.blocks):
            rest = self.blocks[self.hashed :]
            remaining = sum(block.stat().st_size for block in rest)
            for index, block in enumerate(rest, start=self.hashed):
                size = block.stat().st_size
                digest = file_sha256(
                    block,
                    bytes_per_second=self.rate(remaining),
                    clock=self.clock,
                    sleep=self._verdict_sleep,
                    on_read=self.on_read,
                )
                remaining -= size
                self.hashed = index + 1
                if digest != self.expected[index]:
                    self.changed = index
                    break
        if self.error is not None:
            raise self.error
        if self.changed is not None:
            for path in discard:
                path.unlink(missing_ok=True)
            raise BlocksChanged("Mezzanine block changed on the staging share", self.stats)


def prepare(
    renderer: SegmentRenderer,
    *,
    weather: dict[str, Any] | None,
    expected_revision: int,
    verify_bytes_per_second: float | None = None,
    verify_until: datetime | None = None,
    verify_ceiling_bytes_per_second: float | None = None,
) -> Prepared:
    """Everything up to the catalog: deterministic, CPU-bound, resumable.

    The encode reads the mezzanine once, through `HashedBlocks`, which checks every block's
    hash on the way; a changed block discards the encode and raises BlocksChanged. That read
    is the largest single read of the day (the whole daytime mezzanine at the dusk boundary),
    so it runs at `verify_bytes_per_second`, raised as needed to finish by `verify_until`
    but not above `verify_ceiling_bytes_per_second` (`verify_rate`); None reads at full speed."""
    path = renderer.directory / RESULT
    if path.exists():
        return Prepared.load(path)
    if not renderer.complete:
        raise RuntimeError("Segment mezzanine is incomplete")
    job, recipe, expected = renderer.job, renderer.recipe, renderer.expected
    geometry = renderer.geometry
    metas = renderer.metas
    # Slot coverage: canonical grid slots of [a, b), never collector loss records.
    grid = {micros(slot) for slot in expected.grid(geometry.start, geometry.end)}
    verdicts: dict[str, str] = {}
    for meta in metas:
        verdicts.update(meta["slots"])
    accepted = sum(1 for slot in grid if verdicts.get(slot) == "ok")
    rejected: dict[str, int] = {}
    for slot in grid:
        reason = verdicts.get(slot)
        if reason is not None and reason != "ok":
            rejected[reason] = rejected.get(reason, 0) + 1
    fraction = Fraction(accepted, len(grid)) if grid else Fraction(0)
    state, reason = slot_state(fraction, recipe)
    frames = [frame for meta in metas for frame in meta["frames"]]
    slates = [bool(frame["slate"]) for frame in frames]
    gaps = gap_ranges(slates)
    rendered = slates.count(False)
    if state != "unavailable" and rendered == 0:
        state, reason = "unavailable", "no_exposure"
    uppers = [int(meta["max_upper"]) for meta in metas if meta["max_upper"] is not None]
    pnb = max([job.ends_at, *(utc(Fraction(u, 1_000_000)) for u in uppers)]) + EMBARGO
    inputs = sorted({tuple(item) for meta in metas for item in meta["inputs"]})
    # Mezzanine build provenance, merged over contiguous blocks from the same build.
    builds: list[dict[str, Any]] = []
    for meta in metas:
        build = {"encoder": meta.get("encoder", "unknown"), "image": meta.get("image", "unpinned")}
        if builds and {k: builds[-1][k] for k in build} == build:
            builds[-1]["last"] = meta["last"]
        else:
            builds.append({**build, "first": meta["first"], "last": meta["last"]})
    manifest = hashlib.sha256(canonical(inputs)).hexdigest()
    slots = SlotCoverage(
        expected=len(grid),
        accepted=accepted,
        fraction=float(fraction),
        rejected=dict(sorted(rejected.items())),
        missing=len(grid) - accepted - sum(rejected.values()),
        duplicates=sum(int(meta["duplicates"]) for meta in metas),
        reported_losses=sum(int(meta["reported_losses"]) for meta in metas),
    )
    renditions: list[Rendition] = []
    posters: list[Poster] = []
    fill_runs: list[gapfill.Run] = []
    files: list[dict[str, Any]] = []
    out = renderer.directory / "out"
    out.mkdir(exist_ok=True)
    if state != "unavailable":
        blocks = renderer.block_paths()
        read = metrics.VERIFY_READ.labels(job.camera)
        paced = metrics.VERIFY_PACED.labels(job.camera)

        def counted(size: int, slept: float) -> None:
            read.inc(size)
            if slept:
                paced.inc(slept)

        def rate(remaining: int) -> float | None:
            left = (
                (verify_until - datetime.now(UTC)).total_seconds()
                if verify_until is not None
                else None
            )
            return verify_rate(
                verify_bytes_per_second, remaining, left, verify_ceiling_bytes_per_second
            )

        source = HashedBlocks(
            blocks, [str(meta["mkv_sha256"]) for meta in metas], rate=rate, on_read=counted
        )
        specs = rendition_specs(expected.width, expected.height)
        temporary = [(spec, out / f".tmp-{spec.role}.mp4") for spec in specs]
        outputs = [tmp for _, tmp in temporary]
        try:
            try:
                if gaps:
                    # #144: renditions never show a slate; the mezzanine and `gaps` keep them.
                    fill_runs = gapfill.plan(slates)
                    stats = gapfill.Stats()
                    step = job.frame_map.source_step

                    def span(first: int, last: int) -> tuple[datetime, datetime]:
                        return (
                            job.starts_at + timedelta(seconds=float(first * step)),
                            job.starts_at + timedelta(seconds=float(last * step)),
                        )

                    reader = MezzanineReader(
                        source.listing, expected.width, expected.height, source=source
                    )
                    try:
                        encode_renditions(
                            source.listing,
                            job.frames,
                            temporary,
                            raw=(expected.width, expected.height),
                            feed=gapfill.fill(
                                reader, slates, (expected.height, expected.width), span, stats
                            ),
                        )
                    finally:
                        reader.close()
                    for mode, count in (
                        ("interpolated", stats.interpolated),
                        ("held", stats.held),
                    ):
                        metrics.FRAMES.labels(job.camera, mode).inc(count)
                else:
                    encode_renditions(source.listing, job.frames, temporary, source=source)
            except FFmpegError as error:
                # A changed block (FFmpeg was killed, or failed on the changed bytes) is
                # BlocksChanged, as when the hashes were checked before the encode.
                source.close()
                source.verdict(discard=outputs)
                # Name the damaged block and frame instead of only "the segment does not
                # decode" (one frame of one block once stalled a whole night). Fixed names and
                # frame numbers only, never paths or ffmpeg text.
                damaged = damaged_blocks(metas, blocks)
                for first, frame in damaged:
                    event(
                        LOG,
                        "mezzanine_block_damaged",
                        logging.ERROR,
                        camera=job.camera,
                        block_first_frame=first,
                        frame=frame,
                        failed_stage=error.stage,
                    )
                if damaged:
                    raise FFmpegError("mezzanine_block_damaged") from error
                raise
            source.close()
            source.verdict(discard=outputs)
        finally:
            source.abort()
            source.close()
        timing = None
        for spec, tmp in temporary:
            decoded = validate_rendition(tmp, Expect(job.frames, spec.width, spec.height))
            # Every rendition maps frame k to the same PTS, hence the same source time.
            this = tuple(
                (pts * decoded.timebase, d * decoded.timebase) for pts, d, _ in decoded.frames
            )
            if timing is not None and this != timing:
                raise ValidationError("rendition_timing")
            timing = this
            with tmp.open("rb") as handle:
                os.fsync(handle.fileno())
            final = out / f"{spec.role}.mp4"
            os.replace(tmp, final)
            renditions.append(
                Rendition(
                    role=spec.role,  # type: ignore[arg-type]
                    width=spec.width,
                    height=spec.height,
                    frames=job.frames,
                    sha256=_stored_output(final, job.camera),
                    bytes=final.stat().st_size,
                )
            )
            files.append(
                {
                    "role": spec.role,
                    "extension": "mp4",
                    "path": f"out/{spec.role}.mp4",
                    "width": spec.width,
                    "height": spec.height,
                }
            )
        fsync_dir(out)
        index = poster_frame(slates)
        assert index is not None
        native = specs[0]
        rgb = np.frombuffer(
            extract_frame(out / "native.mp4", index, native.width, native.height), dtype=np.uint8
        ).reshape(native.height, native.width, 3)
        for poster in write_posters(Image.fromarray(rgb, "RGB"), out, index):
            name = f"{poster.role}.{poster.extension}"
            if _stored_output(out / name, job.camera) != poster.sha256:
                metrics.OUTPUT_FAILURES.labels(job.camera, "prepare").inc()
                raise OutputReadbackError
            posters.append(poster)
            files.append(
                {
                    "role": poster.role,
                    "extension": poster.extension,
                    "path": f"out/{poster.role}.{poster.extension}",
                    "width": poster.width,
                    "height": poster.height,
                }
            )
    segment = Segment(job.kind, job.cycle_date, job.starts_at, job.ends_at, job.frames)  # type: ignore[arg-type]
    step = geometry.step
    sidecar = {
        "schema_version": 1,
        "camera": job.camera,
        "cycle_date": job.cycle_date.isoformat(),
        "segment": job.kind,
        "label": segment.label,
        "state": state,
        "reason": reason,
        "source_interval": {"start": job.starts_at.isoformat(), "end": job.ends_at.isoformat()},
        "public_not_before": pnb.isoformat(),
        "time_map": {
            "frames": job.frames,
            "fps": 60,
            "timescale": 60000,
            "sample_ticks": 1000,
            "terminal_ticks": job.frames * 1000,
            "source_step_seconds": {"numerator": step.numerator, "denominator": step.denominator},
            "source_time": "start + (k + 1/2) * source_step_seconds",
            "pts_seconds": "k / 60",
        },
        "coverage": {
            "slots": slots.model_dump(mode="json"),
            "exposure": {
                "threshold": str(recipe.min_exposure_coverage),
                "rendered": rendered,
                "gaps": [list(item) for item in gaps],
                "fill": gapfill.FILL if fill_runs else None,
                "filled": [
                    {"first": run.first, "last": run.last, "mode": run.mode} for run in fill_runs
                ],
                "frames": [round(float(frame["coverage"]), 4) for frame in frames],
            },
        },
        "renditions": [
            {"role": r.role, "width": r.width, "height": r.height, "frames": r.frames}
            for r in renditions
        ],
        "provenance": {
            **recipe.record(),
            "input_manifest_sha256": manifest,
            "inputs": len(inputs),
            "mezzanine_builds": builds,
        },
        "weather": weather,
        # The video publishes first; its keogram's final status follows as a sidecar revision.
        "keogram": {"state": "pending", "reason": None},
    }
    sidecar_bytes = ProductFile.sidecar(sidecar).data
    assert sidecar_bytes is not None
    result = RenderResult(
        camera=job.camera,
        cycle_date=job.cycle_date,
        segment=job.kind,  # type: ignore[arg-type]
        revision=job.revision,
        frames=job.frames,
        starts_at=job.starts_at,
        ends_at=job.ends_at,
        public_not_before=pnb,
        state=state,  # type: ignore[arg-type]
        reason=reason,
        recipe=recipe.record(),
        input_manifest_sha256=manifest,
        inputs=len(inputs),
        mezzanine_builds=[Build.model_validate(item) for item in builds],
        slots=slots,
        exposure=ExposureCoverage(
            rendered=rendered,
            gaps=gaps,
            threshold=str(recipe.min_exposure_coverage),
            fill=gapfill.FILL if fill_runs else None,
            filled=[
                FilledRun(first=run.first, last=run.last, mode=run.mode)  # type: ignore[arg-type]
                for run in fill_runs
            ],
        ),
        renditions=renditions,
        posters=posters,
        sidecar_sha256=hashlib.sha256(sidecar_bytes).hexdigest(),
        expected_revision=expected_revision,
    )
    prepared = Prepared(result, sidecar, tuple(files))
    durable_write(path, canonical(prepared.document()))
    return prepared


def rebase(renderer: SegmentRenderer, prepared: Prepared, expected_revision: int) -> Prepared:
    """The same outputs against a newer expected revision, written durably first."""
    result = prepared.result.model_copy(update={"expected_revision": expected_revision})
    rebased = Prepared(
        RenderResult.model_validate(result.model_dump()), prepared.sidecar, prepared.files
    )
    durable_write(renderer.directory / RESULT, canonical(rebased.document()))
    return rebased


def product(prepared: Prepared, directory: Path) -> Product:
    result = prepared.result
    checked: dict[str, tuple[str, int]] = {
        item.role: (item.sha256, item.bytes) for item in result.renditions
    }
    checked |= {item.role: (item.sha256, item.bytes) for item in result.posters}
    files = tuple(
        ProductFile(
            role=item["role"],
            extension=item["extension"],
            path=directory / item["path"],
            width=item["width"],
            height=item["height"],
            prepared=checked[item["role"]],
        )
        for item in prepared.files
    )
    return Product.video(
        camera_id=result.camera,
        cycle_date=result.cycle_date,
        segment=result.segment,
        starts_at=result.starts_at,
        ends_at=result.ends_at,
        frames=result.frames,
        public_not_before=result.public_not_before,
        state=result.state,
        reason=result.reason,
        files=(*files, ProductFile.sidecar(prepared.sidecar)),
    )


def discard(directory: Path) -> None:
    """Forget a prepared film whose files changed, so the next attempt prepares it again from the
    mezzanine. The result goes first: without it no leftover output is ever used."""
    (directory / RESULT).unlink(missing_ok=True)
    fsync_dir(directory)
    for path in (directory / "out").iterdir():
        path.unlink(missing_ok=True)


async def publish(publisher: Publisher, prepared: Prepared, directory: Path) -> Any:
    item = product(prepared, directory)
    if hashlib.sha256(item.files[-1].data or b"").hexdigest() != prepared.result.sidecar_sha256:
        raise RuntimeError("Prepared sidecar changed")
    return await publisher.publish(
        item,
        expected_revision=prepared.result.expected_revision,
        deadline=datetime.now(UTC) + PUBLISH_DEADLINE,
    )
