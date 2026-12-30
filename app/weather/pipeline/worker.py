# SPDX-License-Identifier: MIT
"""`weather pipeline run --camera <id>`: one camera's streaming render and publish loop.

Every ten seconds: load the camera's started, unfinished segments; render every block whose
inputs have had time to seal; once a segment's mezzanine is complete, prepare (encode,
validate, posters, sidecar) and publish through #18, then record the result on the segment.
Then the hourly pass (#38) selects and archives each closed hour's original. Each segment and
each hour fails alone and retries on a later loop. CPU work runs in a worker thread so the
metrics endpoint stays responsive.
"""

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from prometheus_client import start_http_server
from sqlalchemy.ext.asyncio import AsyncEngine

from weather.api.source import SourceUnavailable
from weather.db.connection import create_database_engine, wait_for_database
from weather.logs import configure, event
from weather.preview.producer import PreviewProducer
from weather.publish import catalog
from weather.publish.model import MEDIA_BUCKET, ORIGINALS_BUCKET, ProductChanged
from weather.publish.objects import ObjectStore
from weather.publish.publisher import Publisher
from weather.scheduler.cleanup import Cleanup, CleanupSettings, Housekeeping, SqlCatalog
from weather.scheduler.pressure import Pressure
from weather.timemodel._instant import epoch_seconds

from . import ffmpeg, metrics, schedule
from .finalize import (
    RESULT,
    BlocksChanged,
    BlockStats,
    Prepared,
    block_stats,
    discard,
    prepare,
    publish,
    rebase,
)
from .hourly import HourlyArchive
from .intake import ChunkIndex, Expected, utc
from .keogram import Region, load_regions
from .keogram_publish import Keograms
from .output_grant import CameraOutputGrant
from .poster import Posters
from .recipe import (
    CAMERAS,
    DEFAULT_CADENCE_MS,
    DEFAULT_PHASE_MS,
    MAX_BLOCK,
    Recipe,
    from_environment,
)
from .render import ChunkStage, SegmentRenderer
from .summary import AggregateWeather, WeatherSummaryProvider

LOG = logging.getLogger("weather.pipeline")
LOOP_SECONDS = 10
# Rendering per segment per loop stops after this long; the next loop starts at once.
RENDER_BUDGET_SECONDS = 30
MAX_BACKOFF = 1800
# The longest wait for one database answer, so a server that vanished silently ends one step and
# not the loop. Encodes and share reads happen between statements and are not limited by this.
DATABASE_ANSWER_SECONDS = 60
WEATHER_PATIENCE = timedelta(hours=1)
# Finalize's read of a segment's mezzanine (hashed as it is fed to the encoder, read once) is
# the day's largest read from the staging share: every camera reaches its dusk boundary within
# minutes, and an unpaced read once reached 50-75 MB/s per camera. At 16 MiB/s per camera the
# three read about 50 MB/s together, about what their encodes consume. The cap is raised for a
# large segment just enough to finish the read by its budget (45 min after the boundary), so the
# encode ends inside the two-hour publication deadline, but never above the camera's ceiling.
DEFAULT_VERIFY_READ_MIBPS = 16
DEFAULT_VERIFY_BUDGET_MINUTES = 45
# The most each camera's read may be raised to, MiB/s, also after its budget. A release restarts
# all three pipelines together, so these fixed shares bound the total without coordination: 55
# MiB/s is 57.7 MB/s, which leaves room under 60 MB/s over five minutes for the catch-up after a
# stall (`render.PACE_CREDIT_SECONDS`). The front yard's segments are the largest and need the
# largest share.
VERIFY_CEILING_MIBPS = {"skycam_east": 16, "skycam_west": 16, "frontyard_1": 23}


@dataclass(frozen=True)
class PipelineConfig:
    camera: str
    staging: Path
    expected: Expected
    recipe: Recipe
    block: int = MAX_BLOCK
    chunk_seconds: int = 60
    metrics_port: int = 9000
    skew_seconds: int = 30
    # The camera's keogram region (#37); None renders no keogram.
    region: Region | None = None
    # The region file was refused: no keogram is extracted, and each one fails `region_config`.
    region_error: bool = False
    # Read-rate cap of the mezzanine hash check before encoding, MiB/s; 0 is unpaced.
    verify_read_mibps: int = DEFAULT_VERIFY_READ_MIBPS
    # Minutes after the segment boundary by which the paced hash check must finish.
    verify_budget_minutes: int = DEFAULT_VERIFY_BUDGET_MINUTES

    @classmethod
    def from_environment(
        cls, camera: str, environ: dict[str, str] | None = None, *, outputs_only: bool = False
    ) -> PipelineConfig:
        env = dict(os.environ if environ is None else environ)
        if camera not in CAMERAS:
            raise ValueError("Unknown camera")
        try:
            width, height = (
                int(v) for v in env.get("WEATHER_PIPELINE_GEOMETRY", "4096x1856").split("x")
            )
            expected = Expected(
                camera=camera,
                # The commissioned capture grid (#4: 0.5 Hz); must equal capture.json.
                cadence_ms=int(env.get("WEATHER_PIPELINE_CADENCE_MS", str(DEFAULT_CADENCE_MS))),
                phase_ms=int(env.get("WEATHER_PIPELINE_PHASE_MS", str(DEFAULT_PHASE_MS[camera]))),
                width=width,
                height=height,
            )
            config = cls(
                camera=camera,
                staging=Path(env.get("WEATHER_STAGING", "/staging")),
                expected=expected,
                # Preview and hourly products use capture geometry and timing. Their
                # independent process must also start when the renderer configuration is bad.
                recipe=Recipe() if outputs_only else from_environment(env),
                block=MAX_BLOCK
                if outputs_only
                else int(env.get("WEATHER_PIPELINE_BLOCK_FRAMES", str(MAX_BLOCK))),
                chunk_seconds=int(env.get("WEATHER_CAPTURE_CHUNK_SECONDS", "60")),
                metrics_port=int(env.get("METRICS_PORT", "9000")),
                skew_seconds=int(env.get("WEATHER_PREVIEW_SKEW_SECONDS", "30")),
                verify_read_mibps=int(
                    env.get("WEATHER_PIPELINE_VERIFY_READ_MIBPS", str(DEFAULT_VERIFY_READ_MIBPS))
                ),
                verify_budget_minutes=int(
                    env.get(
                        "WEATHER_PIPELINE_VERIFY_BUDGET_MINUTES",
                        str(DEFAULT_VERIFY_BUDGET_MINUTES),
                    )
                ),
            )
        except ValueError, OSError:
            raise ValueError("Invalid pipeline configuration") from None
        if (
            not config.staging.is_absolute()
            or not 1 <= config.block <= MAX_BLOCK
            or not 1 <= config.chunk_seconds <= 300
            or not 30 <= config.skew_seconds <= 600
            or not 0 <= config.verify_read_mibps <= 1024
            or not 10 <= config.verify_budget_minutes <= 90
            or not 1000 <= expected.cadence_ms <= 3_600_000
            or not 0 <= expected.phase_ms < expected.cadence_ms
            or not (0 < width <= 16384 and 0 < height <= 16384)
        ):
            raise ValueError("Invalid pipeline configuration")
        if outputs_only:
            return config
        try:
            region = load_regions(
                Path(env["WEATHER_KEOGRAM_REGIONS"]) if "WEATHER_KEOGRAM_REGIONS" in env else None
            ).region(camera, width, height)
        except (ValueError, OSError) as error:
            # A bad region never stops the camera's videos, stills or previews (#37).
            metrics.KEOGRAM_REGION_ERRORS.labels(camera).inc()
            LOG.error("Keogram region configuration refused (%s, %s)", camera, type(error).__name__)
            return replace(config, region_error=True)
        return replace(config, region=region)


class ReleaseAhead(RuntimeError):
    """The segment's release point is ahead of its durable blocks: an incident."""


class Worker:
    def __init__(
        self,
        config: PipelineConfig,
        engine: AsyncEngine,
        publisher: Publisher,
        weather: WeatherSummaryProvider,
        *,
        stages: Sequence[ChunkStage] = (),
        archive_hours: bool = False,
        housekeeping: Housekeeping | None = None,
        background_finalize: bool = False,
    ) -> None:
        self.config, self.engine, self.publisher, self.weather = config, engine, publisher, weather
        self.housekeeping = housekeeping
        self.catching_up = False
        self.stages = tuple(stages)
        # Created on the event loop: the keogram stage writes bins through it.
        self.keograms: Keograms | None = None
        self.index = ChunkIndex(config.staging, config.expected)
        self.hourly = (
            HourlyArchive(
                config.camera,
                engine,
                publisher,
                self.index,
                config.expected,
                config.chunk_seconds,
            )
            if archive_hours
            else None
        )
        self.renderers: dict[UUID, SegmentRenderer] = {}
        self.durable: set[UUID] = set()
        # Per-segment retry backoff: (consecutive failures, wall time of the next attempt).
        self.backoff: dict[UUID, tuple[int, datetime]] = {}
        self.mismatches: dict[UUID, BlockStats] = {}
        # #146: finalize complete segments off the loop (production); tests can run it inline.
        self.background_finalize = background_finalize
        self.finalizing: dict[UUID, asyncio.Task[None]] = {}
        self.finalize_lock = asyncio.Lock()
        # #78: operator poster choices for this camera, published after the videos.
        self.posters: Posters | None = None
        # #147: one line when the first loop after start has indexed the staged chunks.
        self.started = time.monotonic()
        self.indexed = False
        # #146: where the first loop after start spends its time, so a slow restart is
        # attributed (schedule read, renderer construction, index refresh, render, finalize).
        self.first_phases: dict[str, float] | None = {}

    def _phase(self, name: str, since: float) -> float:
        """Add the time since `since` to phase `name` while the first loop runs; returns now."""
        now = time.monotonic()
        if self.first_phases is not None:
            self.first_phases[name] = self.first_phases.get(name, 0.0) + now - since
        return now

    def render_allowed(self) -> bool:
        return self.housekeeping is None or self.housekeeping.render_allowed()

    def renderer(self, row: schedule.SegmentRow) -> SegmentRenderer:
        found = self.renderers.get(row.id)
        if found is None:
            # A segment with a release point finishes under the recipe its blocks used (#144):
            # a recipe change applies to segments that have not started.
            recipe = self.config.recipe
            stored = row.mezzanine_recipe
            if stored is not None and stored != recipe.id:
                with contextlib.suppress(ValueError):
                    # An id that does not parse keeps the configured recipe: _guard refuses it.
                    recipe = Recipe.from_id(stored, recipe)
            created = SegmentRenderer(
                row.job,
                staging=self.config.staging,
                expected=self.config.expected,
                recipe=recipe,
                index=self.index,
                block=self.config.block,
                chunk_seconds=self.config.chunk_seconds,
                stages=self.stages
                + ((self.keograms.stage,) if self.keograms and self.keograms.stage else ()),
            )
            self._guard(row, created)
            self.renderers[row.id] = found = created
            if created.rendered:
                through = created.geometry.owned(0, created.rendered)[1]
                metrics.rendered_through(self.config.camera, float(through))
            event(
                LOG,
                "segment_started",
                camera=self.config.camera,
                segment_id=str(row.id),
                cycle_date=row.job.cycle_date.isoformat(),
                segment=row.job.kind,
                recipe=created.recipe.id,
                resumed=row.mezzanine_through is not None,
            )
        return found

    def _guard(self, row: schedule.SegmentRow, renderer: SegmentRenderer) -> None:
        """Refuse to resume below the durable release point (#19): cleanup may already have
        deleted that input, so re-rendering it would replace frames with gaps. The renderer
        is not cached, so the next loop re-checks (e.g. once the share lists again)."""
        if row.mezzanine_through is None:
            return
        released = renderer.released_through()
        if row.mezzanine_recipe not in (None, renderer.recipe.id) or (
            released is None or utc(released) < row.mezzanine_through
        ):
            metrics.RELEASE_INCIDENTS.labels(self.config.camera).inc()
            LOG.error(
                "Durable blocks are behind the release point; not rendering (%s)",
                self.config.camera,
            )
            raise ReleaseAhead("On-disk mezzanine is behind segment.mezzanine_through")

    async def _finalize(
        self,
        row: schedule.SegmentRow,
        renderer: SegmentRenderer,
        now: datetime,
        progress: list[str],
    ) -> None:
        """Prepare, publish and catalog a complete segment; progress[0] names the stage."""
        camera = self.config.camera
        if row.id not in self.durable:
            await schedule.mark_durable(self.engine, row.id)
            self.durable.add(row.id)
        progress[0] = "prepare"
        await schedule.mark_processing(self.engine, row.id)
        weather = None
        revision = 0
        if not (renderer.directory / RESULT).exists():
            revision = (await schedule.current_video(self.engine, row.job)).revision
            progress[0] = "weather"
            try:
                weather = await self.weather.summary(row.job.starts_at, row.job.ends_at)
            except SourceUnavailable:
                # Retry a transient failure; never freeze it into result.json while
                # there is time. Past the patience window the sidecar records none.
                if now < row.job.ends_at + WEATHER_PATIENCE:
                    raise
            progress[0] = "prepare"
        rate = self.config.verify_read_mibps
        prepared = await asyncio.to_thread(
            prepare,
            renderer,
            weather=weather,
            expected_revision=revision,
            verify_bytes_per_second=rate * (1 << 20) if rate else None,
            verify_until=row.job.ends_at
            + timedelta(minutes=self.config.verify_budget_minutes),
            verify_ceiling_bytes_per_second=VERIFY_CEILING_MIBPS[camera] * (1 << 20),
        )
        progress[0] = "publish"
        try:
            outcome = await self._publish(row, renderer, prepared)
        except ProductChanged:
            metrics.OUTPUT_FAILURES.labels(camera, "publish").inc()
            await asyncio.to_thread(discard, renderer.directory)
            raise
        progress[0] = "catalog"
        result = prepared.result.model_dump(mode="json")
        published_at = await schedule.finish(self.engine, row.id, result, outcome=outcome)
        latency = (published_at - row.job.ends_at).total_seconds() if published_at else None
        metrics.SEGMENTS.labels(camera, outcome[0] if outcome else result["state"]).inc()
        event(
            LOG,
            "segment_finished",
            camera=camera,
            segment_id=str(row.id),
            cycle_date=row.job.cycle_date.isoformat(),
            segment=row.job.kind,
            state=str(outcome[0] if outcome else result["state"]),
            reason=result.get("reason"),
            slot_coverage=round(prepared.result.slots.fraction, 4),
            gap_frames=sum(b - a for a, b in prepared.result.exposure.gaps),
            frames=prepared.result.frames,
            late_seconds=round(latency) if latency is not None else None,
        )
        metrics.COVERAGE.labels(camera).set(prepared.result.slots.fraction)
        if latency is not None:
            metrics.LATENCY.labels(camera).observe(latency)
        self.renderers.pop(row.id, None)
        if self.keograms is not None and self.keograms.stage is not None:
            self.keograms.stage.forget(row.job)
        self.durable.discard(row.id)
        self.backoff.pop(row.id, None)

    def _failed(
        self, row: schedule.SegmentRow, now: datetime, stage: str, error: Exception
    ) -> None:
        camera = self.config.camera
        metrics.FAILURES.labels(camera, stage).inc()
        if isinstance(error, BlocksChanged):
            # Reload the durable JSON after a repair so verification uses fresh records.
            self.renderers.pop(row.id, None)
            if error.stats is not None:
                self.mismatches[row.id] = error.stats
        elif isinstance(error, FileExistsError) or (
            isinstance(error, OSError) and error.errno is not None
        ):
            # The share failed or holds a block this renderer does not know (a link that worked but
            # reported an error): start again from what is stored. A deferral has no errno.
            self.renderers.pop(row.id, None)
        # Back off so a deterministic failure never re-reads gigabytes every loop or
        # starves the camera's live segment: 10 s doubling to 30 min.
        failures = self.backoff.get(row.id, (0, now))[0] + 1
        delay = min(MAX_BACKOFF, LOOP_SECONDS * 2 ** min(failures - 1, 10))
        self.backoff[row.id] = (failures, now + timedelta(seconds=delay))
        # Never log paths, payloads or driver errors; the type and stage suffice. A
        # segment at the maximum backoff is stuck (#147).
        event(
            LOG,
            "segment_stuck" if delay >= MAX_BACKOFF else "segment_retry",
            logging.ERROR if delay >= MAX_BACKOFF else logging.WARNING,
            camera=camera,
            segment_id=str(row.id),
            stage=stage,
            error=type(error).__name__,
            # FFmpegError.stage and ValidationError.reason are fixed names (never
            # paths or driver text), so a stuck segment says which step fails.
            detail=getattr(error, "stage", None) or getattr(error, "reason", None),
            # FFmpegError.cause is a fixed token and .frame a count, never driver text.
            cause=getattr(error, "cause", None),
            frame=getattr(error, "frame", None),
            failures=failures,
            retry_seconds=round(delay),
        )

    def _start_finalize(self, row: schedule.SegmentRow, renderer: SegmentRenderer) -> None:
        """#146: finalize a complete segment in a task so the loop keeps indexing and rendering
        the camera's other segments. Single writer: this process is the camera's only writer
        (one replica, Recreate); a segment in self.finalizing is skipped by the render loop,
        a segment only gets here once its renderer is complete (render never advances it
        again), and finalize_lock runs one finalize at a time. A crash mid-finalize leaves the
        segment processing with its durable render, so the next start finalizes it again."""
        if row.id in self.finalizing:
            return

        async def finalize() -> None:
            progress = ["prepare"]
            try:
                async with self.finalize_lock:
                    await self._finalize(row, renderer, datetime.now(UTC), progress)
            except Exception as error:
                self._failed(row, datetime.now(UTC), progress[0], error)
            finally:
                self.finalizing.pop(row.id, None)

        self.finalizing[row.id] = asyncio.create_task(finalize())

    async def step(self, now: datetime) -> None:
        camera = self.config.camera
        keograms = self.config.region is not None or self.config.region_error
        if keograms and self.keograms is None:
            self.keograms = Keograms(
                self.engine, self.publisher, self.config.region, asyncio.get_running_loop(),
                frame_size=(self.config.expected.width, self.config.expected.height),
            )
        mark = time.monotonic()
        rows = await schedule.active(self.engine, camera, now)
        mark = self._phase("schedule", mark)
        live = {row.id for row in rows}
        for stale in set(self.renderers) - live:
            del self.renderers[stale]
        self.mismatches = {k: v for k, v in self.mismatches.items() if k in live}
        self.durable &= live
        self.backoff = {k: v for k, v in self.backoff.items() if k in live}
        current = epoch_seconds(now)
        for row in rows:
            if row.id in self.finalizing:
                continue  # #146: its finalize task is the one writer of this segment
            if row.id in self.backoff and now < self.backoff[row.id][1]:
                continue
            stage = "render"
            try:
                if row.id in self.mismatches:
                    # Check before reopening the renderer or indexing chunks. Keep the
                    # failure visible through the usual prepare metrics and backoff.
                    stage = "prepare"
                    failed = self.mismatches[row.id]
                    if await asyncio.to_thread(block_stats, failed) == failed:
                        raise BlocksChanged("Unchanged since block mismatch", failed)
                    del self.mismatches[row.id]
                    stage = "render"
                # A renderer created in this loop (after a restart) resumes from durable blocks;
                # its first index refresh sees those blocks' chunks for the first time, and
                # they are not late.
                resumed = row.id not in self.renderers
                mark = time.monotonic()
                if resumed and self.keograms is not None:
                    await self.keograms.prepare(row)
                renderer = self.renderer(row)
                mark = self._phase("renderer", mark)
                if not renderer.complete and not self.render_allowed():
                    # Render stop (>= 97 %, #19): add no mezzanine blocks to the share.
                    # Complete mezzanines still finalize and publish, which frees them.
                    metrics.PRESSURE_PAUSED.labels(camera).inc()
                    continue
                rendered_through = (
                    renderer.geometry.owned(0, renderer.rendered)[1] if renderer.rendered else None
                )
                # In a thread: after a restart this reads every staged chunk's header, up to a
                # minute (#473). Every reader of the index is awaited by this loop: no lock.
                for chunk in await asyncio.to_thread(
                    self.index.refresh,
                    renderer.geometry.start,
                    min(renderer.geometry.end, current),
                ):
                    if rendered_through is not None and not chunk.readded and not resumed:
                        late = sum(
                            1
                            for c in chunk.candidates
                            if renderer.geometry.start <= c.time < rendered_through
                        )
                        if late:
                            metrics.LATE.labels(camera).inc(late)
                mark = self._phase("refresh", mark)
                # One block at a time within a time budget, so housekeeping and the pressure
                # checks keep running while a backlog catches up (#19); the loop then
                # returns at once instead of sleeping.
                budget = time.monotonic() + RENDER_BUDGET_SECONDS
                while await asyncio.to_thread(renderer.advance, current, limit=1):
                    released = renderer.released_through()
                    if released is not None:
                        await schedule.mark_through(
                            self.engine, row.id, utc(released), renderer.recipe.id
                        )
                    # A durable block is progress: only consecutive failures back off further,
                    # so deferrals spread over a segment's blocks never add up to a late film.
                    self.backoff.pop(row.id, None)
                    if renderer.complete or not self.render_allowed():
                        break
                    if time.monotonic() >= budget:
                        self.catching_up = True
                        break
                mark = self._phase("render", mark)
                if not renderer.complete:
                    continue
                if self.background_finalize:
                    self._start_finalize(row, renderer)
                    continue
                progress = [stage]
                try:
                    await self._finalize(row, renderer, now, progress)
                finally:
                    stage = progress[0]
                mark = self._phase("finalize", mark)
            except Exception as error:
                mark = self._phase("failed", mark)
                self._failed(row, now, stage, error)
        if not self.indexed and rows:
            self.indexed = True
            phases = self.first_phases or {}
            # #146: a segment that completed while the pod was down is finalized (prepare,
            # publish, catalog) in this first loop; that work is reported on its own, so
            # index_ready is the start-to-indexed-and-rendering time without it.
            first_loop = time.monotonic() - self.started
            finalize = phases.get("finalize", 0.0)
            metrics.INDEX_READY.labels(camera).set(first_loop - finalize)
            metrics.FIRST_LOOP.labels(camera).set(first_loop)
            for name, seconds in phases.items():
                metrics.FIRST_LOOP_PHASE.labels(camera, name).set(seconds)
            metrics.FIRST_REFRESH.labels(camera, "listing").set(self.index.listing_seconds)
            metrics.FIRST_REFRESH.labels(camera, "headers").set(self.index.header_seconds)
            metrics.FIRST_REFRESH_CHUNKS.labels(camera).set(self.index.headers_parsed)
            self.first_phases = None
            # #146: the same seconds split by phase (fixed names, scalar fields).
            split: dict[str, Any] = {
                f"phase_{name}": round(seconds, 1) for name, seconds in sorted(phases.items())
            }
            event(
                LOG,
                "index_ready",
                camera=camera,
                seconds=round(first_loop - finalize, 1),
                first_loop_seconds=round(first_loop, 1),
                chunks=len(self.index.chunks),
                segments=len(rows),
                refresh_listing=round(self.index.listing_seconds, 1),
                refresh_headers=round(self.index.header_seconds, 1),
                headers_parsed=self.index.headers_parsed,
                **split,
            )
        if self.hourly is not None:
            try:
                await self.hourly.step(now)
            except Exception as error:
                metrics.STILL_FAILURES.labels(camera, "catalog").inc()
                LOG.error("Hourly pass failed (%s, %s)", camera, type(error).__name__)
        if self.keograms is not None:
            # After the videos: a keogram never delays or withdraws its video.
            try:
                await self.keograms.sweep(camera, now)
            except Exception as error:
                metrics.FAILURES.labels(camera, "keogram").inc()
                LOG.error("Pipeline keogram failed (%s, %s)", camera, type(error).__name__)
        # After the videos and keograms: a poster never delays or withdraws a video (#78).
        if self.posters is None and self.publisher is not None:
            self.posters = Posters(
                self.engine, self.publisher, self.publisher.store(MEDIA_BUCKET), camera
            )
        try:
            if self.posters is not None:
                await self.posters.sweep(now)
        except Exception as error:
            metrics.FAILURES.labels(camera, "poster").inc()
            LOG.error("Pipeline poster failed (%s, %s)", camera, type(error).__name__)
        # A segment in backoff (possibly stuck for days) must not hold every chunk since its
        # start in memory: only segments that render now set the prune floor.
        rendering = [r for r in rows if not (r.id in self.backoff and now < self.backoff[r.id][1])]
        if rendering:
            self.index.prune(min(epoch_seconds(r.job.starts_at) for r in rendering) - 3600)
        elif rows:
            # Every segment is backing off: keep only the last hour in memory.
            self.index.prune(current - 3600)

    async def _publish(
        self, row: schedule.SegmentRow, renderer: SegmentRenderer, prepared: Prepared
    ) -> tuple[str, str | None] | None:
        """Publish once; returns a state override for outcomes the result does not carry."""
        camera = self.config.camera
        try:
            await publish(self.publisher, prepared, renderer.directory)
            return None
        except catalog.Withdrawn:
            # A withdrawn video stays withdrawn: record it, never republish it.
            LOG.warning("Segment product was withdrawn; not republished (%s)", camera)
            return "unavailable", "withdrawn"
        except (catalog.RevisionConflict, catalog.StaleFence) as error:
            # Re-read what is committed: a deadline placeholder racing this commit (its newer
            # intent fences ours, or its commit moved the revision) converges right here.
            current = await schedule.current_video(self.engine, row.job)
            if not schedule.is_placeholder(current):
                if (
                    isinstance(error, catalog.StaleFence)
                    and current.revision == prepared.result.expected_revision
                ):
                    raise  # a newer attempt is still in flight: retry after it resolves
                # Someone else committed other content: terminal for this prepared result.
                LOG.warning("Segment video changed under the pipeline (%s)", camera)
                return "unavailable", "revision_conflict"
        # The deadline committed its database-only placeholder first: supersede it, recording
        # the new expected revision durably so a retry stays exactly-once.
        prepared = rebase(renderer, prepared, current.revision)
        try:
            await publish(self.publisher, prepared, renderer.directory)
        except catalog.Withdrawn:
            return "unavailable", "withdrawn"
        return None

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.catching_up = False
            try:
                await self.step(datetime.now(UTC))
            except Exception as error:
                metrics.FAILURES.labels(self.config.camera, "loop").inc()
                LOG.error("Pipeline loop failed (%s)", type(error).__name__)
            try:
                await asyncio.wait_for(stop.wait(), 0 if self.catching_up else LOOP_SECONDS)
            except TimeoutError:
                pass
        # A finalize in flight completes as it did inline (the pod's grace period bounds it);
        # a kill instead leaves it for the next start.
        await asyncio.gather(*self.finalizing.values(), return_exceptions=True)


async def _archive_hours(hourly: HourlyArchive, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await hourly.step(datetime.now(UTC))
        except Exception as error:
            metrics.STILL_FAILURES.labels(hourly.camera, "loop").inc()
            LOG.error("Hourly loop failed (%s, %s)", hourly.camera, type(error).__name__)
        try:
            await asyncio.wait_for(stop.wait(), LOOP_SECONDS)
        except TimeoutError:
            pass


async def main_async(config: PipelineConfig, *, outputs_only: bool = False) -> None:
    grant = CameraOutputGrant.from_environment(config.camera)
    if grant.owner != ("recovery" if outputs_only else "ordinary"):
        raise ValueError("Camera output grant does not match the selected pipeline mode")
    if not outputs_only:
        recipe = replace(config.recipe, encoder=await asyncio.to_thread(ffmpeg.version))
        config = replace(config, recipe=recipe)
    engine = create_database_engine(command_timeout=DATABASE_ANSWER_SECONDS)
    store = ObjectStore.from_environment(MEDIA_BUCKET)
    # The pipeline holds the only originals key (#38); no other identity can read the bucket.
    originals = ObjectStore.from_environment(ORIGINALS_BUCKET)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await wait_for_database(engine)
        async with engine.begin() as connection:
            await grant.guard(connection)
        publisher = Publisher(engine, {MEDIA_BUCKET: store, ORIGINALS_BUCKET: originals})
        previews = PreviewProducer(
            config.staging, config.expected, engine, skew=timedelta(seconds=config.skew_seconds)
        )
        if outputs_only:
            hourly = HourlyArchive(
                config.camera,
                engine,
                publisher,
                ChunkIndex(config.staging, config.expected),
                config.expected,
                config.chunk_seconds,
            )
            await asyncio.gather(previews.run(stop), _archive_hours(hourly, stop))
            return
        cleanup = Cleanup(
            config.camera,
            config.staging,
            SqlCatalog(engine),
            CleanupSettings.from_environment(),
            lag=timedelta(seconds=float(config.expected.max_lag)),
            expected=(
                config.expected.cadence_ms,
                config.expected.phase_ms,
                config.expected.width,
                config.expected.height,
            ),
        )
        # statvfs on a path that is the share itself: each pod mounts only its camera's
        # subPaths, so /staging is not on NFS.
        housekeeping = Housekeeping(
            cleanup, Pressure(config.camera, config.staging / "sealed" / config.camera)
        )
        worker = Worker(
            config,
            engine,
            publisher,
            AggregateWeather(engine),
            archive_hours=True,
            housekeeping=housekeeping,
            background_finalize=True,
        )
        # Previews (#39) and staging cleanup with the pressure level (#19) run beside the
        # renderer, so a long finalize never stalls them.
        await asyncio.gather(
            worker.run(stop), previews.run(stop), housekeeping.run(stop, LOOP_SECONDS)
        )
    finally:
        await store.aclose()
        await originals.aclose()
        await engine.dispose()


def run(camera: str, *, outputs_only: bool = False) -> None:
    configure("pipeline")
    try:
        config = PipelineConfig.from_environment(camera, outputs_only=outputs_only)
        start_http_server(config.metrics_port)
        if not outputs_only:
            metrics.zero_pipeline(config.camera)
        asyncio.run(main_async(config, outputs_only=outputs_only))
    except Exception as error:
        LOG.error("Pipeline startup failed (%s)", type(error).__name__)
        raise SystemExit(2) from None
