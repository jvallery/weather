# SPDX-License-Identifier: MIT
"""The preview producer: one camera's newest eligible sealed frame, about once a minute.

Runs beside the renderer in each `pipeline-<camera>` process (#15), with its own chunk cache
and the worker database role. Every tick it lists only `sealed/<camera>/` for the current and
previous UTC hour (never `tmp/`), reads each new sealed chunk once through the strict #15
intake, and keeps the newest frame whose bounds are plausible and whose
`capture_upper_bound + 600 s + skew_margin` has passed. A frame no newer than the last
published one is not republished, so a stopped camera ages honestly to unavailable. After an
outage it publishes the newest eligible frame once; it never replays the missed minutes. A
frame the collector flagged `duplicate_hash`, or whose sealed bytes equal the last published
frame's, is never published: a frozen or cached camera's old picture would otherwise get a new
request-time lower bound every minute and never age out.

A generation is the producer's UTC minute, so a camera gets at most one per minute. Its
two derivatives are installed as one immutable directory under `previews/<camera>/<generation>/`
after asserting the configured database grant. Both pointer rows share one `first_published_at`
from the database clock after the pair is durable. The CHECKs reject an ineligible row.
Rows past `expires_at` are deleted and files are removed about an hour after their generation.
"""

import asyncio
import hashlib
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from prometheus_client import Counter, Gauge
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from weather.pipeline.intake import Candidate, Expected, hour_name, parse_chunk, read_frame, utc
from weather.pipeline.output_grant import CameraOutputGrant

from . import bundles, policy
from .jpeg import derive

LOG = logging.getLogger("weather.preview")
TICK_SECONDS = 15
# Chunks whose seal is older than this cannot hold a frame young enough to publish.
LOOKBACK = policy.STALE + timedelta(minutes=5)
# Once a chunk has yielded an eligible frame, look at this many older chunks for a newer one
# (two writer incarnations can seal out of order), then stop.
EXTRA_CHUNKS = 2
GENERATIONS = Counter(
    "weather_preview_generations_total", "Preview generations published", ["camera"]
)
FAILURES = Counter(
    "weather_preview_failures_total",
    "Preview producer failures by stage (scan, derive, write, catalog, cleanup)",
    ["camera", "stage"],
)
AGE = Gauge(
    "weather_preview_age_seconds",
    "Now minus the capture lower bound of the newest published preview; -1 before the first",
    ["camera"],
)
CAPTURE_TIMESTAMP = Gauge(
    "weather_preview_capture_timestamp_seconds",
    "Unix capture lower bound of the newest published preview; -1 until loaded or published",
    ["camera"],
)
INSERT = """
    INSERT INTO weather.camera_preview (camera_id,generation,variant,width,height,bytes,sha256,
      source_sha256,path,captured_lower,captured_upper,public_not_before,first_published_at,
      expires_at)
    VALUES (:camera,:generation,:variant,:width,:height,:bytes,:sha256,:source,:path,
      CAST(:lower AS timestamptz),CAST(:upper AS timestamptz),CAST(:not_before AS timestamptz),
      CAST(:published AS timestamptz),CAST(:lower AS timestamptz) + interval '3600 seconds')
"""


def _seconds(value: datetime) -> int:
    return int(value.timestamp())


class PreviewProducer:
    def __init__(
        self,
        staging: Path,
        expected: Expected,
        engine: AsyncEngine,
        *,
        skew: timedelta = policy.DEFAULT_SKEW,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if skew < policy.DEFAULT_SKEW:
            raise ValueError("Preview skew margin is below the database floor")
        self.camera = expected.camera
        self.grant = CameraOutputGrant.from_environment(self.camera)
        self.expected, self.engine, self.skew, self.clock = expected, engine, skew, clock
        self.sealed = staging / "sealed" / self.camera
        self.directory = staging / "previews" / self.camera
        # path -> (mtime_ns, size, candidates); sealed chunks never change.
        self.cache: dict[Path, tuple[int, int, list[Candidate]]] = {}
        self.loaded = False
        self.generation = 0
        self.last: tuple[datetime, datetime] | None = None  # (lower, upper) last published
        self.last_source: str | None = None  # sha256 of the last published sealed frame
        self.cleaned = 0  # the minute of the last cleanup
        AGE.labels(self.camera).set(-1)
        CAPTURE_TIMESTAMP.labels(self.camera).set(-1)

    # ---- selection (runs in a thread: NFS calls may block) -----------------------------------

    def _usable(self, candidate: Candidate, now: datetime) -> bool:
        if (
            candidate.reject is not None
            or candidate.upper is None
            or candidate.lower is None
            or candidate.duplicate
            or candidate.sha256 == self.last_source
        ):
            return False
        lower, upper = utc(candidate.lower), utc(candidate.upper)
        if not policy.publishable(lower, upper, now, self.skew):
            return False
        return self.last is None or upper > self.last[1]

    def select(self, now: datetime) -> Candidate | None:
        """The newest eligible frame in recently sealed chunks; OSError means retry later."""
        seconds = _seconds(now)
        entries: list[tuple[int, Path, int]] = []
        for hour in sorted({hour_name(seconds - 3600), hour_name(seconds)}):
            try:
                scanned = list(os.scandir(self.sealed / hour))
            except FileNotFoundError:
                continue
            for entry in scanned:
                if not entry.name.endswith(".tar") or not entry.is_file(follow_symlinks=False):
                    continue
                stat = entry.stat(follow_symlinks=False)
                entries.append((stat.st_mtime_ns, Path(entry.path), stat.st_size))
        oldest = (seconds - LOOKBACK.total_seconds()) * 1_000_000_000
        entries = sorted((e for e in entries if e[0] >= oldest), reverse=True)
        best: Candidate | None = None
        after_hit = 0
        for mtime, path, size in entries:
            cached = self.cache.get(path)
            if cached is None or cached[:2] != (mtime, size):
                try:
                    candidates = parse_chunk(path, self.expected).candidates
                except ValueError:
                    candidates = []  # invalid chunk: never retried, never used
                self.cache[path] = (mtime, size, candidates)
            for candidate in self.cache[path][2]:
                if self._usable(candidate, now) and (
                    best is None or (candidate.upper, candidate.slot) > (best.upper, best.slot)
                ):
                    best = candidate
            if best is not None:
                after_hit += 1
                if after_hit > EXTRA_CHUNKS:
                    break
        listed = {path for _, path, _ in entries}
        self.cache = {path: value for path, value in self.cache.items() if path in listed}
        return best

    async def _lock(self, connection: AsyncConnection) -> None:
        await self.grant.guard(connection)
        await connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:camera, 39))"),
            {"camera": self.camera},
        )

    async def _load(self, connection: AsyncConnection) -> None:
        row = (
            await connection.execute(
                text(
                    "SELECT generation,captured_lower,captured_upper,source_sha256 "
                    "FROM weather.camera_preview WHERE camera_id=:camera "
                    "ORDER BY generation DESC LIMIT 1"
                ),
                {"camera": self.camera},
            )
        ).first()
        if row is not None:
            self.generation = int(row.generation)
            self.last = (row.captured_lower, row.captured_upper)
            self.last_source = row.source_sha256
            CAPTURE_TIMESTAMP.labels(self.camera).set(row.captured_lower.timestamp())
        self.loaded = True

    async def _commit(
        self, generation: int, candidate: Candidate, derivatives: list[bundles.Derivative]
    ) -> bool:
        assert candidate.lower is not None and candidate.upper is not None
        lower, upper = utc(candidate.lower), utc(candidate.upper)
        not_before = upper + policy.MIN_DELAY + self.skew
        async with self.engine.begin() as connection:
            await self._lock(connection)
            await self._load(connection)
            if generation <= self.generation or not self._usable(candidate, self.clock()):
                return False
            if not await asyncio.to_thread(
                bundles.install, self.directory, generation, derivatives
            ):
                # An older disconnected writer installed different bytes before losing its
                # catalog transaction. Preserve both that minute and all existing pointers.
                FAILURES.labels(self.camera, "write").inc()
                return False
            # A slow share can outlive a capture's freshness or the database connection.
            # Observe the primary once after the bytes are durable and before exposing them.
            published = (await connection.execute(text("SELECT clock_timestamp()"))).scalar_one()
            if not self._usable(candidate, published):
                return False
            for variant, data, width, height in derivatives:
                await connection.execute(
                    text(INSERT),
                    {
                        "camera": self.camera,
                        "generation": generation,
                        "variant": variant,
                        "width": width,
                        "height": height,
                        "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "source": candidate.sha256,
                        "path": f"previews/{self.camera}/{generation}/{variant}.jpg",
                        "lower": lower,
                        "upper": upper,
                        "not_before": not_before,
                        "published": published,
                    },
                )
        self.generation, self.last = generation, (lower, upper)
        self.last_source = candidate.sha256
        # Export only committed capture time, never loop time: time() minus this value
        # keeps ageing even when the coroutine stalls but the metrics thread still serves.
        CAPTURE_TIMESTAMP.labels(self.camera).set(lower.timestamp())
        return True

    async def step(self) -> bool:
        """Publish at most one generation; True when one was committed."""
        now = self.clock()
        generation = _seconds(now) // 60
        stage = "catalog"
        published = False
        try:
            if not self.loaded:
                async with self.engine.connect() as connection:
                    await self._load(connection)
            if generation > self.generation:
                stage = "scan"
                candidate = await asyncio.to_thread(self.select, now)
                if candidate is not None:
                    stage = "derive"
                    derivatives = await asyncio.to_thread(lambda: derive(read_frame(candidate)))
                    stage = "catalog"
                    published = await self._commit(generation, candidate, derivatives)
                    if published:
                        GENERATIONS.labels(self.camera).inc()
        except Exception as error:
            FAILURES.labels(self.camera, stage).inc()
            # Never log paths, payloads or driver errors.
            LOG.error("Preview %s failed (%s, %s)", stage, self.camera, type(error).__name__)
            # A commit whose acknowledgement was lost must not be followed by new bytes under
            # the same generation's file names: re-read the newest generation first.
            self.loaded = False
        if self.last is not None:
            AGE.labels(self.camera).set((now - self.last[0]).total_seconds())
        if generation > self.cleaned:
            self.cleaned = generation
            await self._cleanup()
        return published

    async def _cleanup(self) -> None:
        try:
            async with self.engine.begin() as connection:
                await self._lock(connection)
                now = (await connection.execute(text("SELECT clock_timestamp()"))).scalar_one()
                await connection.execute(
                    text(
                        "DELETE FROM weather.camera_preview "
                        "WHERE camera_id=:camera AND expires_at <= clock_timestamp()"
                    ),
                    {"camera": self.camera},
                )
                await asyncio.to_thread(bundles.clean, self.directory, now)
        except Exception as error:
            FAILURES.labels(self.camera, "cleanup").inc()
            LOG.error("Preview cleanup failed (%s, %s)", self.camera, type(error).__name__)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.step()
            try:
                await asyncio.wait_for(stop.wait(), TICK_SECONDS)
            except TimeoutError:
                pass
