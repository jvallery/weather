# SPDX-License-Identifier: MIT
"""Keogram bins in the catalog, boundary assembly, publication through #18 and status.

Bins stream into `keogram_bin` from the render thread before each block becomes durable
(`BinStore`), so a raw chunk's keogram duty is done with its block. After the segment's video
is finalized, `Keograms.sweep` assembles the PNG and thumbnail from the bins alone (the raw
chunks may be gone), publishes them as product `keogram`, and, once the commit returns the
read-back assets, deletes the segment's bins and records the status. The video is never held
back or withdrawn by a keogram: it publishes with its keogram `pending`, and its sidecar gets
the final keogram status as a sidecar-only revision.
"""

import asyncio
import json
import logging
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from weather.publish import catalog
from weather.publish.model import EMBARGO, Product, ProductFile
from weather.publish.objects import StoreError
from weather.publish.publisher import Publisher, ReadbackFailed

from . import metrics, schedule
from .keogram import (
    BINS,
    Assembled,
    KeogramError,
    KeogramStage,
    Region,
    Sample,
    assemble,
    instant,
    micros,
    sidecar,
)
from .render import SegmentJob

LOG = logging.getLogger("weather.pipeline")
MAX_ATTEMPTS = 3
SINK_TIMEOUT = 120
PUBLISH_DEADLINE = timedelta(hours=1)


def connectivity(error: BaseException) -> bool:
    """Lost connectivity, which the block retries (the video needs the database too). Any other
    error, including a data error asyncpg reports as a plain DBAPIError, fails the keogram."""
    return isinstance(error, (OperationalError, TimeoutError, OSError)) or (
        isinstance(error, DBAPIError) and error.connection_invalidated
    )


def retryable(error: BaseException) -> bool:
    """Transport failures and publication races do not exhaust the data-error budget."""
    if connectivity(error) or isinstance(
        error, (catalog.RevisionConflict, catalog.StaleFence, catalog.IntentExpired)
    ):
        return True
    if isinstance(error, StoreError):
        if error.operation in {"bucket configuration", "credential load"}:
            return False
        return error.status is None or error.status in {408, 425, 429} or error.status >= 500
    return isinstance(error, ReadbackFailed) and error.reason == "missing_object"


SEGMENT = """SELECT id FROM weather.segment WHERE camera_id=:camera AND cycle_date=:cycle_date
             AND kind=:kind AND revision=:revision"""


def _segment(job: SegmentJob) -> dict[str, Any]:
    return {
        "camera": job.camera,
        "cycle_date": job.cycle_date,
        "kind": job.kind,
        "revision": job.revision,
    }


async def fail(
    connection: AsyncConnection, segment_id: UUID, reason: str, *, state: str = "failed"
) -> None:
    """Stop automatic work without discarding the only surviving observations."""
    await connection.execute(
        text("""
        UPDATE weather.keogram SET state=:state,reason=:reason,updated_at=clock_timestamp()
        WHERE segment_id=:id AND state='pending'
    """),
        {"id": segment_id, "state": state, "reason": reason},
    )


def recorded_region(
    version: str | None, record: Any, frame_size: tuple[int, int] | None
) -> Region | None:
    """Only a pair of SQL NULLs is unpinned. Reject coercions and missing fields."""
    if version is None and record is None:
        return None
    region = Region.model_validate_json(json.dumps(record), strict=True)
    if region.version != version or region.record() != record:
        raise ValueError("Inconsistent keogram region")
    if frame_size is not None:
        region.check(*frame_size)
    return region


async def write_bins(
    connection: AsyncConnection,
    job: SegmentJob,
    region: Region,
    samples: list[Sample],
    failed: str | None,
) -> None:
    """Merge one block's bins: a stored bin is replaced only by a nearer (then earlier, then
    lower-ID) capture, so re-rendered blocks and bins split across blocks converge."""
    await connection.execute(
        text(f"""
        INSERT INTO weather.keogram (segment_id) SELECT id FROM ({SEGMENT}) s
        ON CONFLICT (segment_id) DO NOTHING
    """),
        _segment(job),
    )
    # A segment that missed its deadline and renders late gets its keogram back.
    await connection.execute(
        text(f"""
        UPDATE weather.keogram SET state='pending',reason=NULL,updated_at=clock_timestamp()
        WHERE segment_id=({SEGMENT}) AND state='unavailable' AND reason='deadline_missed'
    """),
        _segment(job),
    )
    # The first block records the region; every later block must use the same one.
    await connection.execute(
        text(f"""
        UPDATE weather.keogram AS k SET region_version=:version,region=CAST(:region AS jsonb),
          updated_at=clock_timestamp()
        WHERE segment_id=({SEGMENT}) AND region_version IS NULL AND region IS NULL
          AND state='pending'
          AND NOT EXISTS (SELECT 1 FROM weather.keogram_bin b WHERE b.segment_id=k.segment_id)
    """),
        {**_segment(job), "version": region.version, "region": json.dumps(region.record())},
    )
    row = (
        await connection.execute(
            text(f"""
        SELECT k.segment_id,k.state,k.region_version,k.region FROM weather.keogram k
        WHERE k.segment_id=({SEGMENT})
    """),
            _segment(job),
        )
    ).one_or_none()
    if row is None or row.state != "pending":
        return
    segment_id = cast(UUID, row.segment_id)
    if failed is not None:
        await fail(connection, segment_id, failed)
        return
    if row.region_version != region.version or row.region != region.record():
        # The region changed mid-segment: never mix two regions in one keogram.
        await fail(connection, segment_id, "region_changed")
        return
    if not samples:
        return
    await connection.execute(
        text("""
        INSERT INTO weather.keogram_bin AS b (segment_id,bin,distance,captured_at,capture_id,
          capture_upper_bound,uncertainty_ms,strip)
        SELECT CAST(:id AS uuid),* FROM unnest(CAST(:bins AS smallint[]),
          CAST(:distances AS bigint[]),CAST(:captured AS timestamptz[]),CAST(:ids AS text[]),
          CAST(:uppers AS timestamptz[]),
          CAST(:uncertainty AS double precision[]),CAST(:strips AS bytea[]))
        ON CONFLICT (segment_id,bin) DO UPDATE SET distance=EXCLUDED.distance,
          captured_at=EXCLUDED.captured_at,capture_id=EXCLUDED.capture_id,
          capture_upper_bound=EXCLUDED.capture_upper_bound,
          uncertainty_ms=EXCLUDED.uncertainty_ms,strip=EXCLUDED.strip
        WHERE (EXCLUDED.distance,EXCLUDED.captured_at,EXCLUDED.capture_id)
            < (b.distance,b.captured_at,b.capture_id)
    """),
        {
            "id": segment_id,
            "bins": [s.bin for s in samples],
            "distances": [s.distance for s in samples],
            "captured": [instant(s.captured) for s in samples],
            "ids": [s.capture_id for s in samples],
            "uppers": [instant(s.upper) for s in samples],
            "uncertainty": [s.uncertainty_ms for s in samples],
            "strips": [s.strip for s in samples],
        },
    )


class BinStore:
    """The keogram stage's sink, called from the render thread; it runs on the event loop.

    Connectivity errors propagate, so the block is retried (the video needs the database
    too). Any other database error fails only this segment's keogram."""

    def __init__(self, engine: AsyncEngine, loop: asyncio.AbstractEventLoop) -> None:
        self.engine, self.loop = engine, loop

    def __call__(
        self, job: SegmentJob, region: Region, samples: list[Sample], failed: str | None
    ) -> None:
        future = asyncio.run_coroutine_threadsafe(
            self.write(job, region, samples, failed), self.loop
        )
        future.result(timeout=SINK_TIMEOUT)

    async def write(
        self, job: SegmentJob, region: Region, samples: list[Sample], failed: str | None
    ) -> None:
        try:
            async with self.engine.begin() as connection:
                await write_bins(connection, job, region, samples, failed)
        except Exception as error:
            if connectivity(error):
                raise
            metrics.KEOGRAMS.labels(job.camera, "failed").inc()
            LOG.error("Keogram bins refused (%s, %s)", job.camera, type(error).__name__)
            async with self.engine.begin() as connection:
                segment = (await connection.execute(text(SEGMENT), _segment(job))).scalar()
                if segment is not None:
                    await fail(connection, segment, "store")


@dataclass(frozen=True)
class Due:
    segment_id: UUID
    state: str
    reason: str | None
    attempts: int
    expected_revision: int | None
    video_synced: bool
    finalized: bool
    current: bool
    region: Region | None
    public_not_before: datetime | None
    job: SegmentJob


def _assembly_region(
    version: str | None, record: Any, frame_size: tuple[int, int] | None
) -> Region | None:
    # A corrupt row must not block status sync or assembly of the rest of the batch.
    try:
        return recorded_region(version, record, frame_size)
    except ValueError:
        return None


async def due(
    engine: AsyncEngine, camera: str, frame_size: tuple[int, int] | None = None
) -> list[Due]:
    """This camera's keograms with work left: a pending keogram whose video is finalized or
    was superseded by a newer revision; or a final
    status not yet in its finalized video's sidecar (never before: the video's own publish must
    not race a sidecar revision, nor the sidecar claim a keogram that is still embargoed)."""
    async with engine.connect() as connection:
        rows = await connection.execute(
            text("""
            SELECT k.segment_id,k.state,k.reason,k.attempts,k.expected_revision,k.video_synced,
              k.region_version,k.region,k.public_not_before,
              s.finalized_at IS NOT NULL AS finalized,s.current,
              s.cycle_date,s.kind,s.revision,s.starts_at,s.ends_at,s.frames
            FROM weather.keogram k JOIN weather.segment s ON s.id=k.segment_id
            WHERE s.camera_id=:camera
              AND ((k.state='pending' AND (NOT s.current OR s.finalized_at IS NOT NULL))
                   OR (s.current AND k.state<>'pending' AND NOT k.video_synced
                       AND s.finalized_at IS NOT NULL
                       AND (k.public_not_before IS NULL
                            OR k.public_not_before <= clock_timestamp())))
            ORDER BY k.updated_at,s.starts_at,k.segment_id LIMIT 12
        """),
            {"camera": camera},
        )
        return [
            Due(
                segment_id=cast(UUID, row.segment_id),
                state=str(row.state),
                reason=row.reason,
                attempts=int(row.attempts),
                expected_revision=row.expected_revision,
                video_synced=bool(row.video_synced),
                finalized=bool(row.finalized),
                current=bool(row.current),
                region=_assembly_region(row.region_version, row.region, frame_size),
                public_not_before=row.public_not_before,
                job=SegmentJob(
                    camera=camera,
                    cycle_date=row.cycle_date,
                    kind=str(row.kind),
                    revision=int(row.revision),
                    starts_at=row.starts_at,
                    ends_at=row.ends_at,
                    frames=int(row.frames),
                ),
            )
            for row in rows
        ]


async def load_bins(engine: AsyncEngine, segment_id: UUID) -> list[Sample]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            text("""
            SELECT bin,distance,captured_at,capture_id,capture_upper_bound,uncertainty_ms,strip
            FROM weather.keogram_bin WHERE segment_id=:id ORDER BY bin
        """),
            {"id": segment_id},
        )
        return [
            Sample(
                bin=int(row.bin),
                distance=int(row.distance),
                captured=micros(row.captured_at),
                capture_id=str(row.capture_id),
                upper=micros(row.capture_upper_bound),
                uncertainty_ms=row.uncertainty_ms,
                strip=bytes(row.strip),
            )
            for row in rows
        ]


def keogram_identity(job: SegmentJob) -> Product:
    return Product.keogram(
        camera_id=job.camera,
        cycle_date=job.cycle_date,
        segment=job.kind,
        source_start=job.starts_at,
        source_end=job.ends_at,
        public_not_before=job.ends_at + EMBARGO,
        files=(),
    )


def embargo(job: SegmentJob, assembled: Assembled) -> datetime:
    """The newest bin's capture upper bound + 600 s + 30 s skew, and never before the segment
    end + 630 s that the catalog guards on every public product."""
    return max(job.ends_at, instant(assembled.upper)) + EMBARGO


class Keograms:
    """One camera's keogram stage plus the boundary work that follows its videos."""

    def __init__(
        self,
        engine: AsyncEngine,
        publisher: Publisher,
        region: Region | None,
        loop: asyncio.AbstractEventLoop,
        frame_size: tuple[int, int] | None = None,
    ) -> None:
        """`region` None means the region configuration was refused: nothing is extracted and
        every finished segment's keogram fails with reason `region_config`."""
        self.engine, self.publisher, self.region = engine, publisher, region
        self.frame_size = frame_size
        self.stage = (
            KeogramStage(region, BinStore(engine, loop), connectivity)
            if region is not None
            else None
        )
        self.backoff: dict[UUID, datetime] = {}

    async def prepare(self, row: schedule.SegmentRow) -> None:
        """Resolve once before opening a renderer. A failed read defers the whole block."""
        if self.stage is None:
            return
        async with self.engine.connect() as connection:
            pin = (await connection.execute(
                text("SELECT region_version,region FROM weather.keogram WHERE segment_id=:id"),
                {"id": row.id},
            )).one_or_none()
        if pin is None:
            return
        try:
            region = recorded_region(pin.region_version, pin.region, self.frame_size)
            if region is not None:
                self.stage.regions[row.job.key] = region
        except ValueError:
            metrics.KEOGRAM_REGION_ERRORS.labels(row.job.camera).inc()
            self.stage.failed[row.job.key] = "region_changed"

    async def sweep(self, camera: str, now: datetime) -> None:
        for item in await due(self.engine, camera, self.frame_size):
            if now < self.backoff.get(item.segment_id, now):
                continue
            try:
                # Rotate every attempted row, including failed sidecar syncs, behind work
                # not yet tried. An old outage must not monopolize the twelve-row batch.
                async with self.engine.begin() as connection:
                    await connection.execute(
                        text("UPDATE weather.keogram SET updated_at=clock_timestamp() "
                             "WHERE segment_id=:id"),
                        {"id": item.segment_id},
                    )
                await self.process(item)
                self.backoff.pop(item.segment_id, None)
            except Exception as error:
                metrics.FAILURES.labels(camera, "keogram").inc()
                LOG.error("Keogram failed (%s, %s)", camera, type(error).__name__)
                self.backoff[item.segment_id] = now + timedelta(seconds=60)
                if (
                    item.state == "pending"
                    and not retryable(error)
                    and await self._attempt_failed(item)
                ):
                    # Final: the video's sidecar says so now (or on a later pass).
                    try:
                        await self.sync_video(item, "failed", "publish_failed")
                    except Exception as sync_error:
                        LOG.error("Keogram status sync failed (%s)", type(sync_error).__name__)

    async def _attempt_failed(self, item: Due) -> bool:
        """Count a failed attempt; returns True when it made the keogram `failed`."""
        async with self.engine.begin() as connection:
            attempts = (
                await connection.execute(
                    text("""
                UPDATE weather.keogram SET attempts=attempts+1,updated_at=clock_timestamp()
                WHERE segment_id=:id AND state='pending' RETURNING attempts
            """),
                    {"id": item.segment_id},
                )
            ).scalar()
            if attempts is None or attempts < MAX_ATTEMPTS:
                return False
            await fail(connection, item.segment_id, "publish_failed")
        metrics.KEOGRAMS.labels(item.job.camera, "failed").inc()
        return True

    async def process(self, item: Due) -> None:
        state, reason, embargoed = item.state, item.reason, item.public_not_before
        if state == "pending":
            state, reason, embargoed = await self.finish(item)
        # The video's sidecar never names a keogram that is still embargoed; a later pass does.
        visible = embargoed is None or embargoed <= datetime.now(UTC)
        if (
            item.current and item.finalized and state != "pending"
            and not item.video_synced and visible
        ):
            await self.sync_video(item, state, reason)

    async def _final(
        self, item: Due, reason: str, state: str = "failed"
    ) -> tuple[str, str | None, None]:
        async with self.engine.begin() as connection:
            await fail(connection, item.segment_id, reason, state=state)
        metrics.KEOGRAMS.labels(item.job.camera, state).inc()
        return state, reason, None

    async def finish(self, item: Due) -> tuple[str, str | None, datetime | None]:
        job = item.job
        if not item.current:
            # A clock correction replaced this segment revision; its successor gets its own.
            return await self._final(item, "superseded")
        if not item.finalized:
            # Late finalization can still use these bins after the raw chunks are gone.
            # Publishing now would freeze an incomplete image while more blocks arrive.
            return "pending", None, None
        if self.stage is None:
            return await self._final(item, "region_config")
        lost = self.stage.failed.get(job.key)
        if lost is not None:
            # Bins this process could not store: the keogram cannot be complete.
            return await self._final(item, lost)
        samples = await load_bins(self.engine, item.segment_id)
        if not samples:
            return await self._final(item, "no_observations", "unavailable")
        region = item.region
        if region is None:
            return await self._final(item, "region_changed")
        assembled = await asyncio.to_thread(assemble, samples, region.height)
        state, reason = assembled.state
        public_not_before = embargo(job, assembled)
        document = sidecar(job, region, samples, assembled, public_not_before)
        expected = await self._expected_revision(item)
        with tempfile.TemporaryDirectory(prefix="keogram-") as directory:
            root = Path(directory)
            (root / "keogram.png").write_bytes(assembled.png)
            (root / "thumbnail.png").write_bytes(assembled.thumbnail)
            product = Product.keogram(
                camera_id=job.camera,
                cycle_date=job.cycle_date,
                segment=job.kind,
                source_start=job.starts_at,
                source_end=job.ends_at,
                public_not_before=public_not_before,
                state=state,
                reason=reason,
                files=(
                    ProductFile(
                        "keogram",
                        "png",
                        path=root / "keogram.png",
                        width=assembled.width,
                        height=assembled.height,
                    ),
                    ProductFile(
                        "keogram_thumb",
                        "png",
                        path=root / "thumbnail.png",
                        width=assembled.thumb_width,
                        height=assembled.thumb_height,
                    ),
                    ProductFile.sidecar(document),
                ),
            )
            try:
                committed = await self.publisher.publish(
                    product,
                    expected_revision=expected,
                    deadline=datetime.now(UTC) + PUBLISH_DEADLINE,
                )
            except catalog.Withdrawn:
                # Its video was withdrawn: stop publishing, but retain the observations.
                await self._resolve(item, "unavailable", "withdrawn", None, None)
                return "unavailable", "withdrawn", None
            except catalog.RevisionConflict:
                # Another revision committed under us: the next attempt builds on it.
                async with self.engine.begin() as connection:
                    await connection.execute(
                        text("""
                    UPDATE weather.keogram SET expected_revision=NULL WHERE segment_id=:id
                """),
                        {"id": item.segment_id},
                    )
                raise
        if not {"keogram", "keogram_thumb", "sidecar"} <= set(committed.assets):
            raise KeogramError("Committed keogram lacks an asset")
        await self._resolve(item, state, reason, assembled, public_not_before)
        metrics.KEOGRAMS.labels(job.camera, state).inc()
        metrics.KEOGRAM_MISSING_BINS.labels(job.camera).set(BINS - assembled.observed)
        metrics.KEOGRAM_LAG.labels(job.camera).observe(
            (datetime.now(UTC) - job.ends_at).total_seconds()
        )
        return state, reason, public_not_before

    async def _expected_revision(self, item: Due) -> int:
        """Recorded once, before the first upload, so a retry after a lost acknowledgement is
        recognized by #18 as the same content instead of becoming a second revision."""
        if item.expected_revision is not None:
            return item.expected_revision
        async with self.engine.begin() as connection:
            current = await catalog.current(connection, keogram_identity(item.job))
            stored = (
                await connection.execute(
                    text("""
                UPDATE weather.keogram SET expected_revision=COALESCE(expected_revision,:rev)
                WHERE segment_id=:id RETURNING expected_revision
            """),
                    {"id": item.segment_id, "rev": current.revision},
                )
            ).scalar_one()
        return int(stored)

    async def _resolve(
        self,
        item: Due,
        state: str,
        reason: str | None,
        assembled: Assembled | None,
        public_not_before: datetime | None,
    ) -> None:
        """Record the final status; only verified publication releases the bins."""
        async with self.engine.begin() as connection:
            await connection.execute(
                text("""
                UPDATE weather.keogram SET state=:state,reason=:reason,observed=:observed,
                  gaps=CAST(:gaps AS jsonb),lineage_sha256=:lineage,
                  capture_upper_bound=:upper,public_not_before=:pnb,updated_at=clock_timestamp()
                WHERE segment_id=:id AND state='pending'
            """),
                {
                    "id": item.segment_id,
                    "state": state,
                    "reason": reason,
                    "observed": assembled.observed if assembled else None,
                    "gaps": json.dumps([list(g) for g in assembled.gaps]) if assembled else None,
                    "lineage": assembled.lineage if assembled else None,
                    "upper": instant(assembled.upper) if assembled else None,
                    "pnb": public_not_before,
                },
            )
            if assembled is not None:
                await connection.execute(
                    text("DELETE FROM weather.keogram_bin WHERE segment_id=:id"),
                    {"id": item.segment_id},
                )

    async def sync_video(self, item: Due, state: str, reason: str | None) -> None:
        """Put the final keogram status in the video's sidecar (a sidecar-only revision)."""
        job = item.job
        wanted = {"state": state, "reason": reason}
        current = await schedule.current_video(self.engine, job)
        document = None
        async with self.engine.connect() as connection:
            if "sidecar" in current.assets and not current.withdrawn:
                raw = (
                    await connection.execute(
                        text("SELECT sidecar FROM weather.media_asset WHERE id=:id"),
                        {"id": current.assets["sidecar"][0]},
                    )
                ).scalar()
                document = json.loads(bytes(raw)) if raw is not None else None
        if document is not None and document.get("keogram") != wanted:
            document["keogram"] = wanted
            try:
                await self.publisher.publish_sidecar(
                    kind="video",
                    camera_id=job.camera,
                    cycle_date=job.cycle_date,
                    segment=job.kind,
                    document=document,
                    deadline=datetime.now(UTC) + PUBLISH_DEADLINE,
                )
            except catalog.Withdrawn:
                pass
        async with self.engine.begin() as connection:
            await connection.execute(
                text("""
                UPDATE weather.keogram SET video_synced=true,updated_at=clock_timestamp()
                WHERE segment_id=:id
            """),
                {"id": item.segment_id},
            )
