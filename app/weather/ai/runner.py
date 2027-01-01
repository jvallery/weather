# SPDX-License-Identifier: MIT
"""The `intel` role: analysis and embedding jobs, one at a time, plus its periodic upkeep.

It claims only `analysis.describe`, `analysis.synthesize` and `search.embed`; the scheduler
stays the only outbox dispatcher. Every Cortex call (chat or embedding) takes the cross-process
advisory slot, so any number of intel replicas keep one call in flight. The tick purges raw
responses past 24 h, queues nightly retries, fails heads pending for 7 days and checks recent
revisions for changed measurements.
"""

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from prometheus_client import Counter, Gauge, start_http_server
from sqlalchemy.ext.asyncio import AsyncEngine

from weather.db.connection import create_database_engine, wait_for_database
from weather.logs import configure
from weather.media.garage import media_store
from weather.pipeline.summary import AggregateWeather
from weather.scheduler.registry import Registry
from weather.scheduler.runner import _run_job, claim_job, zero_terminal_failures
from weather.search import documents
from weather.search.cortex import DEFAULT_PROFILE, PROFILES, Embedder

from . import store
from .analyze import Analyzer, register
from .client import CORTEX_BASE_URL, Cortex, check_base_url, load_key
from .media import GarageMedia
from .slot import CortexSlot

LOG = logging.getLogger("weather.ai")
TICK_SECONDS = 60
EVIDENCE_SECONDS = 900
TICK_TIMEOUT_SECONDS = 30
EVIDENCE_TIMEOUT_SECONDS = 60
PERIODIC_BACKOFF_SECONDS = 30
EMBEDDING_BATCH = 100
# One statement may run for 60 s on the server; only a server that vanished silently takes longer.
STATEMENT_SECONDS = 60
DATABASE_ANSWER_SECONDS = 70
QUEUE = Gauge("weather_ai_queue_depth", "Queued or running analysis jobs")
OLDEST = Gauge("weather_ai_oldest_pending_seconds", "Age of the oldest pending analysis")
PURGED = Gauge("weather_ai_raw_purged_last", "Raw responses purged by the last tick")
ALIVE = Gauge("weather_intel_database_ready", "Intel's most recent database operation worked")
LOOP_BEAT = Gauge(
    "weather_intel_loop_heartbeat_timestamp_seconds",
    "Unix time of the intel main loop's most recent heartbeat",
)
# The liveness probe restarts the container when this file goes stale: while the loop stands still,
# the metrics port keeps answering and every other gauge keeps its last value. Empty: no file.
HEARTBEAT_FILE = os.environ.get("INTEL_HEARTBEAT_FILE", "")
PERIODIC_FAILURES = Counter(
    "weather_intel_periodic_failures_total", "Failed periodic upkeep steps", ["step", "reason"]
)


def beat() -> None:
    """Record that the loop made progress."""
    LOOP_BEAT.set_to_current_time()
    if not HEARTBEAT_FILE:
        return
    try:
        Path(HEARTBEAT_FILE).touch()
    except OSError:
        LOG.error("Intel heartbeat file write failed")


async def tick(engine: AsyncEngine, now: datetime, *, profile_id: str) -> None:
    async with engine.begin() as connection:
        PURGED.set(await store.purge_raw(connection))
        await store.expire(connection, now)
        await store.nightly(connection, now)
        await documents.enqueue_missing(connection, profile_id, now, limit=EMBEDDING_BATCH)
        depth, oldest = await store.queue_depth(connection)
    QUEUE.set(depth)
    OLDEST.set(oldest)


async def _periodic(
    step: str, action: Callable[[], Awaitable[object]], *, interval: float, timeout: float
) -> float:
    """A failed or stalled upkeep pass backs off without skipping the job claim."""
    try:
        async with asyncio.timeout(timeout):
            await action()
    except Exception as error:
        reason = "timeout" if isinstance(error, TimeoutError) else "error"
        PERIODIC_FAILURES.labels(step, reason).inc()
        LOG.error("Intel %s failed (%s)", step, type(error).__name__)
        return time.monotonic() + PERIODIC_BACKOFF_SECONDS
    return time.monotonic() + interval


async def serve(
    engine: AsyncEngine, registry: Registry, analyzer: Analyzer, stop: asyncio.Event
) -> None:
    zero_terminal_failures(registry)
    kinds = registry.kinds()
    next_tick = next_evidence = 0.0
    while not stop.is_set():
        beat()
        try:
            if time.monotonic() >= next_tick:
                next_tick = await _periodic(
                    "tick",
                    lambda: tick(engine, datetime.now(UTC), profile_id=analyzer.profile_id),
                    interval=TICK_SECONDS,
                    timeout=TICK_TIMEOUT_SECONDS,
                )
            if time.monotonic() >= next_evidence:
                next_evidence = await _periodic(
                    "evidence",
                    lambda: analyzer.check_evidence(datetime.now(UTC)),
                    interval=EVIDENCE_SECONDS,
                    timeout=EVIDENCE_TIMEOUT_SECONDS,
                )
            job = await claim_job(engine, kinds)
            ALIVE.set(1)
            if job is not None:
                await _run_job(engine, registry, job, alive=beat)
                continue
        except asyncio.CancelledError:
            if stop.is_set():
                return
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
        except Exception as error:
            ALIVE.set(0)
            LOG.error("Intel loop failed (%s)", type(error).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=1)


def intel_engine() -> AsyncEngine:
    # One loop connection, the inference slot's session and a short raw-response write.
    return create_database_engine(
        pool_size=4,
        command_timeout=DATABASE_ANSWER_SECONDS,
        server_settings={
            "application_name": "weather-intel",
            "statement_timeout": str(STATEMENT_SECONDS * 1000),
        },
    )


async def run() -> None:
    base = check_base_url(os.environ.get("WEATHER_CORTEX_BASE_URL"))
    profile = os.environ.get("WEATHER_SEARCH_PROFILE", DEFAULT_PROFILE)
    if profile not in PROFILES:
        raise ValueError("Unknown embedding profile")
    key = load_key()
    store_ = media_store()
    if key is None or store_ is None:
        # Ships disabled until weather-cortex and weather-media-s3-reader-v2 exist (#23, #50).
        raise RuntimeError("Cortex key or media reader key missing")
    engine = intel_engine()
    cortex = Cortex(key, base_url=base)
    embedder = Embedder(base, key, PROFILES[profile])
    slot = CortexSlot(engine)
    scratch = Path(os.environ.get("TMPDIR", "/tmp"))
    analyzer = Analyzer(
        engine,
        cortex,
        slot,
        GarageMedia(store_, scratch),
        AggregateWeather(engine),
        profile_id=profile,
    )
    registry = Registry()
    register(registry, analyzer)
    documents.register(registry, embedder, slot=slot)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        beat()
        await wait_for_database(engine)
        await serve(engine, registry, analyzer, stop)
    finally:
        await cortex.aclose()
        await embedder.aclose()
        await store_.aclose()
        await engine.dispose()


def main() -> None:
    configure("intel")
    try:
        port = int(os.environ.get("METRICS_PORT", "9000"))
        if not 1 <= port <= 65535:
            raise ValueError("metrics port")
        start_http_server(port)
        asyncio.run(run())
    except Exception as error:
        LOG.error("Intel startup failed (%s)", type(error).__name__)
        raise SystemExit(2) from None


__all__ = ["CORTEX_BASE_URL", "main", "serve", "tick"]
