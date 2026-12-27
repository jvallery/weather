# SPDX-License-Identifier: MIT
"""Single-process intent recovery and read-only lifecycle previews with durable scrapes."""

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any

from prometheus_client import Counter, Gauge, start_http_server
from sqlalchemy.ext.asyncio import AsyncEngine

from weather.db.connection import create_database_engine, wait_for_database
from weather.logs import configure
from weather.scheduler import lifecycle

from . import catalog, metrics
from .model import MEDIA_BUCKET, ORIGINALS_BUCKET
from .objects import ObjectStore
from .reconcile import reconcile

LOG = logging.getLogger(__name__)
PASSES = Counter(
    "weather_media_maintenance_passes_total", "Completed maintenance stages",
    ["stage", "result"],
)
LAST_SUCCESS = Gauge(
    "weather_media_maintenance_last_success_timestamp_seconds",
    "Last complete error-free maintenance stage", ["stage"],
)
LAST_ATTEMPT = Gauge(
    "weather_media_maintenance_last_attempt_timestamp_seconds",
    "Last maintenance stage start", ["stage"],
)
DURATION = Gauge(
    "weather_media_maintenance_duration_seconds", "Last maintenance stage duration", ["stage"],
)


async def observe_pending(engine: AsyncEngine) -> dict[str, Any]:
    try:
        async with engine.connect() as connection:
            age = await catalog.oldest_pending_seconds(connection)
        metrics.OLDEST_PENDING.set(age)
        return {"oldest_pending_seconds": age}
    except BaseException:
        metrics.OLDEST_PENDING.clear()
        raise


async def stage(
    name: str, operation: Callable[[], Awaitable[dict[str, Any]]], timeout: float,
) -> bool:
    """Keep counts on partial failures; never advance success on errors or cancellation."""
    start = time.monotonic()
    LAST_ATTEMPT.labels(name).set_to_current_time()
    outcome = "error"
    try:
        async with asyncio.timeout(timeout) as deadline:
            counts = await operation()
        if deadline.expired():
            # A dependency may catch cancellation; that must not turn a timeout into success.
            raise TimeoutError
        outcome = "error" if counts.get("errors") else "success"
        LOG.info("Maintenance stage %s %s: %s", name, outcome, counts)
        if outcome == "success":
            LAST_SUCCESS.labels(name).set_to_current_time()
        return outcome == "success"
    except TimeoutError:
        outcome = "timeout"
        LOG.error("Maintenance stage %s timed out", name)
        return False
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception as error:
        # Exception text may contain an endpoint or a database connection string.
        LOG.error("Maintenance stage %s failed (%s)", name, type(error).__name__)
        return False
    finally:
        PASSES.labels(name, outcome).inc()
        DURATION.labels(name).set(time.monotonic() - start)


async def run_pass(
    engine: AsyncEngine, stores: Mapping[str, ObjectStore],
    settings: lifecycle.LifecycleSettings, *, timeout: float = 90,
) -> bool:
    """Reserve time for every independent stage, including the database observation.

    Recovery gets 2/3 of the outer budget; the four read-only stages share the rest.
    Explicit dry_run=True is mandatory even if an environment flag is changed later.
    """
    async def bounded() -> dict[str, Any]:
        try:
            success = await _stages(engine, stores, settings, timeout)
            return {"errors": int(not success)}
        except asyncio.CancelledError:
            # The final observation may have been skipped by the outer deadline.
            metrics.OLDEST_PENDING.clear()
            raise

    return await stage("cycle", bounded, timeout)


async def _stages(
    engine: AsyncEngine, stores: Mapping[str, ObjectStore],
    settings: lifecycle.LifecycleSettings, timeout: float,
) -> bool:
    results = [await stage(
        "reconcile", lambda: reconcile(engine, stores, intents_only=True), timeout * 2 / 3,
    )]
    budget = timeout / 12
    results.append(await stage(
        "expire", lambda: lifecycle.expire(engine, settings, dry_run=True), budget,
    ))
    for name, bucket in (("gc_media", MEDIA_BUCKET), ("gc_originals", ORIGINALS_BUCKET)):
        results.append(await stage(
            name, partial(lifecycle.gc, engine, stores[bucket], settings, dry_run=True), budget,
        ))
    results.append(await stage("pending", lambda: observe_pending(engine), budget))
    return all(results)


async def serve(
    engine: AsyncEngine, stores: Mapping[str, ObjectStore],
    settings: lifecycle.LifecycleSettings, stop: asyncio.Event,
    *, interval: float = 120, timeout: float = 90,
) -> None:
    if not 0 < timeout < interval <= 300:
        raise ValueError("Maintenance requires 0 < timeout < interval <= 300 seconds")
    while not stop.is_set():
        started = time.monotonic()
        await run_pass(engine, stores, settings, timeout=timeout)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), max(0.001, interval - (time.monotonic() - started)))


async def run() -> None:
    interval = float(os.environ.get("WEATHER_MEDIA_MAINTENANCE_INTERVAL_SECONDS", "120"))
    timeout = float(os.environ.get("WEATHER_MEDIA_MAINTENANCE_PASS_TIMEOUT_SECONDS", "90"))
    if not 0 < timeout < interval <= 300:
        raise ValueError("Invalid maintenance cadence")
    settings = lifecycle.LifecycleSettings.from_environment()
    engine = create_database_engine(
        pool_size=1, pool_timeout=5, server_settings={"statement_timeout": "5000"},
    )
    stores: dict[str, ObjectStore] = {}
    stop = asyncio.Event()
    current = asyncio.current_task()
    assert current is not None
    loop = asyncio.get_running_loop()

    def shutdown() -> None:
        stop.set()
        current.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown)
    try:
        for bucket in (MEDIA_BUCKET, ORIGINALS_BUCKET):
            stores[bucket] = ObjectStore.from_environment(bucket)
        await wait_for_database(engine)
        await serve(engine, stores, settings, stop, interval=interval, timeout=timeout)
    except asyncio.CancelledError:
        if not stop.is_set():
            raise
    finally:
        for store in stores.values():
            await store.aclose()
        await engine.dispose()


def main() -> None:
    configure("media-maintenance")
    try:
        port = int(os.environ.get("METRICS_PORT", "9000"))
        if not 1 <= port <= 65535:
            raise ValueError("Invalid metrics port")
        start_http_server(port)
        asyncio.run(run())
    except Exception as error:
        LOG.error("Maintenance startup failed (%s)", type(error).__name__)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
