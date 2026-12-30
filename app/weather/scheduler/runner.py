# SPDX-License-Identifier: MIT
"""Single-concurrency scheduler with bounded leases and source-owned handlers."""

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime

from prometheus_client import Counter, Gauge, start_http_server
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from weather.ai import store as analysis
from weather.db import jobs
from weather.db.connection import create_database_engine, wait_for_database
from weather.logs import configure, event
from weather.scheduler import handlers
from weather.scheduler.outbox import dispatch
from weather.scheduler.registry import JobContext, Registry

LOG = logging.getLogger("weather.scheduler")
CLAIMED = Counter("weather_jobs_claimed_total", "Claimed durable jobs")
FAILED = Counter("weather_jobs_failed_total", "Failed job attempts", ["reason"])
TERMINAL_FAILED = Counter(
    "weather_jobs_terminal_failures_total",
    "Committed terminal job failures",
    ["kind", "reason"],
)
LOST = Counter("weather_job_leases_lost_total", "Lost or expired job leases")
OUTBOX_FAILED = Counter("weather_outbox_dispatch_failures_total", "Outbox dispatch failures")
TICK_FAILED = Counter("weather_scheduler_tick_failures_total", "Periodic tick failures")
TICK_SECONDS = 60
# The longest wait for one database answer: a server that vanished silently ends one step, not the
# loop.
DATABASE_ANSWER_SECONDS = 60
ALIVE = Gauge(
    "weather_scheduler_database_ready",
    "Scheduler's most recent database operation worked",
)
LOOP_BEAT = Gauge(
    "weather_scheduler_loop_heartbeat_timestamp_seconds",
    "Unix time of the scheduler main loop's most recent heartbeat (#225)",
)
# Process-local liveness signal (#225): the main loop, and the per-job lease heartbeat while a
# bounded job runs inline, touch this file; the exec liveness probe restarts the pod when it goes
# stale. An HTTP check of the metrics port is not enough, because its thread keeps answering while
# the event loop is stuck. Empty disables the file (tests, CLI tools).
HEARTBEAT_FILE = os.environ.get("SCHEDULER_HEARTBEAT_FILE", "")


def zero_terminal_failures(registry: Registry) -> None:
    """Expose a baseline for every source-registered kind before claiming work."""
    for kind in registry.kinds():
        TERMINAL_FAILED.labels(kind=kind, reason="handler")
        TERMINAL_FAILED.labels(kind=kind, reason="attempts_exhausted")


async def claim_job(
    engine: AsyncEngine, kinds: Collection[str], *, expire: bool = False
) -> jobs.Job | None:
    """Count exhausted leases only after their failed transition commits."""
    exhausted: list[str] = []
    async with engine.begin() as connection:
        if expire:
            await jobs.expire(connection)
        job = await jobs.claim(connection, kinds=kinds, exhausted=exhausted)
    for kind in exhausted:
        if kind in kinds:
            TERMINAL_FAILED.labels(kind=kind, reason="attempts_exhausted").inc()
    return job


def beat() -> None:
    """Record that the event loop made progress; a write failure lets the probe fail closed."""
    LOOP_BEAT.set_to_current_time()
    if not HEARTBEAT_FILE:
        return
    try:
        with open(HEARTBEAT_FILE, "a"):
            pass
        os.utime(HEARTBEAT_FILE, None)
    except OSError:
        LOG.error("Scheduler heartbeat file write failed")


async def _heartbeat(
    engine: AsyncEngine,
    job: jobs.Job,
    owner_task: asyncio.Task[None],
    alive: Callable[[], None],
) -> None:
    try:
        while True:
            await asyncio.sleep(15)
            # A running job holds the main loop until its deadline (asyncio.timeout bounds it),
            # so the lease heartbeat keeps the liveness file fresh meanwhile.
            alive()
            async with engine.begin() as connection:
                if not await jobs.heartbeat(connection, job):
                    owner_task.cancel()
                    return
    except Exception:
        owner_task.cancel()


async def _run_job(
    engine: AsyncEngine,
    registry: Registry,
    job: jobs.Job,
    *,
    alive: Callable[[], None] = beat,
) -> None:
    """`alive` records the process's liveness while the job runs (intel has its own)."""
    current = asyncio.current_task()
    assert current is not None
    context = JobContext(engine, job)
    heartbeat = asyncio.create_task(_heartbeat(engine, job, current, alive))
    try:
        handler = registry.handler(job.kind)
        remaining = (job.deadline - datetime.now(UTC)).total_seconds()
        async with asyncio.timeout(max(0, remaining)):
            result = await handler(context)
            if not context.committed:
                await context.commit(result=result)
        event(LOG, "job_finished", kind=job.kind, attempt=job.attempt, state="succeeded")
    except jobs.LeaseLost:
        LOST.inc()
        event(LOG, "job_lease_lost", logging.WARNING, kind=job.kind, attempt=job.attempt)
    except asyncio.CancelledError:
        # Heartbeat loss or shutdown cannot authorize a completion.
        LOST.inc()
        raise
    except Exception as error:
        FAILED.labels("handler").inc()
        retry = job.attempt < jobs.MAX_ATTEMPTS
        delay = min(300, 5 * 2 ** min(job.attempt, 6))
        # Never log exceptions/SQL URLs, payloads, source IDs or private data. A retry is a
        # warning; the last attempt is an error (#147).
        event(
            LOG,
            "job_failed",
            logging.WARNING if retry else logging.ERROR,
            kind=job.kind,
            attempt=job.attempt,
            error=type(error).__name__,
            retry=retry,
            retry_seconds=delay if retry else None,
        )
        async with engine.begin() as connection:
            updated = await jobs.fail(
                connection, job, reason="handler", retry=retry, delay_seconds=delay
            )
        # The fenced UPDATE is evidence only after the transaction commits. Unknown kinds
        # cannot be claimed, but keep this label bounded even if called with an invalid job.
        if updated and not retry and job.kind in registry.kinds():
            TERMINAL_FAILED.labels(kind=job.kind, reason="handler").inc()
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat


async def tick(connection: AsyncConnection, now: datetime) -> None:
    """Idempotent periodic work: deterministic job keys, then bounded retention."""
    await handlers.periodic(connection, now)
    await jobs.prune(connection)
    # Private AI replies expire after 24 h even while intel is disabled (#23).
    await analysis.purge_raw(connection)


async def serve(engine: AsyncEngine, registry: Registry, stop: asyncio.Event) -> None:
    zero_terminal_failures(registry)
    kinds = registry.kinds()
    next_tick = next_outbox = 0.0
    while not stop.is_set():
        beat()
        try:
            if time.monotonic() >= next_tick:
                try:
                    async with engine.begin() as connection:
                        await tick(connection, datetime.now(UTC))
                    next_tick = time.monotonic() + TICK_SECONDS
                except Exception as error:
                    TICK_FAILED.inc()
                    LOG.error("Scheduler tick failed (%s)", type(error).__name__)
                    next_tick = time.monotonic() + 30
            if time.monotonic() >= next_outbox:
                try:
                    async with engine.begin() as connection:
                        await dispatch(connection, registry)
                    next_outbox = time.monotonic() + 1
                except Exception as error:
                    OUTBOX_FAILED.inc()
                    LOG.error("Outbox dispatch failed (%s)", type(error).__name__)
                    next_outbox = time.monotonic() + 30
            job = await claim_job(engine, kinds, expire=True)
            ALIVE.set(1)
            if job is not None:
                CLAIMED.inc()
                await _run_job(engine, registry, job)
                continue
        except asyncio.CancelledError:
            if stop.is_set():
                return
            # A lost per-job lease cancels that attempt, not the scheduler process.
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
        except Exception as error:
            ALIVE.set(0)
            LOG.error("Scheduler database operation failed (%s)", type(error).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=1)


def installed_registry() -> Registry:
    registry = Registry()
    handlers.register(registry)
    return registry


def scheduler_engine() -> AsyncEngine:
    return create_database_engine(command_timeout=DATABASE_ANSWER_SECONDS)


async def run() -> None:
    engine = scheduler_engine()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        beat()
        await wait_for_database(engine)
        await serve(engine, installed_registry(), stop)
    finally:
        await engine.dispose()


def main() -> None:
    from weather.pipeline import metrics as pipeline_metrics

    configure("scheduler")
    try:
        port = int(os.environ.get("METRICS_PORT", "9000"))
        if not 1 <= port <= 65535:
            raise ValueError("metrics port")
        start_http_server(port)
        pipeline_metrics.zero_scheduler()
        asyncio.run(run())
    except Exception as error:
        LOG.error("Scheduler startup failed (%s)", type(error).__name__)
        raise SystemExit(2) from None
