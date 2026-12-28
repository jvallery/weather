# SPDX-License-Identifier: MIT
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from weather.db import jobs
from weather.scheduler import runner
from weather.scheduler.registry import JobContext, Registry


def test_heartbeat_loss_cancels_handler_without_completing_and_counts_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_sleep = asyncio.sleep

    class Engine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[None]:
            yield None

    async def expired(connection: Any, job: jobs.Job) -> bool:
        return False

    async def no_delay(seconds: float) -> None:
        await real_sleep(0)

    def loss_count() -> float:
        return next(
            sample.value
            for metric in runner.LOST.collect()
            for sample in metric.samples
            if sample.name == "weather_job_leases_lost_total"
        )

    async def check() -> None:
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def stalled(context: JobContext) -> None:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        registry = Registry()
        registry.register("stalled", stalled)
        job = jobs.Job(uuid4(), "stalled", {}, datetime.now(UTC) + timedelta(minutes=10), 1)
        before = loss_count()
        with pytest.raises(asyncio.CancelledError):
            await runner._run_job(Engine(), registry, job)  # type: ignore[arg-type]
        assert entered.is_set() and cancelled.is_set()
        assert loss_count() - before == 1

    monkeypatch.setattr(jobs, "heartbeat", expired)
    monkeypatch.setattr(runner.asyncio, "sleep", no_delay)
    asyncio.run(check())


def test_beat_touches_heartbeat_file_and_sets_gauge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    import os
    import time

    target = tmp_path / "heartbeat"
    monkeypatch.setattr(runner, "HEARTBEAT_FILE", str(target))
    runner.beat()
    assert target.exists()
    os.utime(target, (1, 1))
    runner.beat()
    assert time.time() - target.stat().st_mtime < 60
    stamp = next(
        sample.value
        for metric in runner.LOOP_BEAT.collect()
        for sample in metric.samples
        if sample.name == "weather_scheduler_loop_heartbeat_timestamp_seconds"
    )
    assert time.time() - stamp < 60


def test_beat_without_file_only_sets_gauge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "HEARTBEAT_FILE", "")
    runner.beat()


@pytest.mark.parametrize("failure", ["tick", "outbox"])
def test_periodic_failure_rolls_back_and_keeps_dispatching_and_running_jobs(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    now = datetime(2026, 1, 2, 12, tzinfo=UTC)
    moments = [100.0, 129.0, 130.0, 159.0, 160.0, 190.0]
    lap = 0
    ticks: list[float] = []
    dispatches: list[float] = []
    transactions: list[str] = []
    connection = object()

    class Clock:
        @staticmethod
        def now(tz: object) -> datetime:
            return now

    class Engine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[object]:
            transactions.append("begin")
            try:
                yield connection
            except RuntimeError:
                transactions.append("rollback")
                raise
            else:
                transactions.append("commit")

    async def tick(c: object, moment: datetime) -> None:
        assert c is connection and moment == now
        ticks.append(moments[lap])
        if failure == "tick" and len(ticks) == 1:
            raise RuntimeError("synthetic tick failure")

    async def dispatch(c: object, routes: Registry) -> None:
        assert c is connection
        dispatches.append(moments[lap])
        if failure == "outbox" and len(dispatches) == 1:
            raise RuntimeError("synthetic outbox failure")

    async def check() -> None:
        nonlocal lap
        stop = asyncio.Event()
        routes = Registry()
        routes.register("test.job", AsyncMock())
        job = jobs.Job(UUID(int=1), "test.job", {}, now + timedelta(hours=1), 1)
        engine = Engine()

        async def run(e: object, r: Registry, claimed: jobs.Job) -> None:
            nonlocal lap
            assert e is engine and r is routes and claimed is job
            lap += 1
            if lap == len(moments):
                stop.set()

        claim = AsyncMock(return_value=job)
        execute = AsyncMock(side_effect=run)
        tick_failed, outbox_failed, alive = Mock(), Mock(), Mock()
        heartbeats = 0

        def beat() -> None:
            nonlocal heartbeats
            heartbeats += 1
            if heartbeats > len(moments):
                stop.set()

        async def unexpected_wait(awaitable: Any, *, timeout: float) -> None:
            # A regression may skip execution or be caught by serve's error isolation.
            # End deterministically rather than relying on a real timeout to rescue it.
            awaitable.close()
            stop.set()
            raise TimeoutError

        wait = AsyncMock(side_effect=unexpected_wait)
        monkeypatch.setattr(runner, "datetime", Clock)
        monkeypatch.setattr(
            runner,
            "time",
            SimpleNamespace(monotonic=lambda: moments[min(lap, len(moments) - 1)]),
        )
        monkeypatch.setattr(runner, "beat", beat)
        monkeypatch.setattr(
            runner,
            "asyncio",
            SimpleNamespace(
                CancelledError=asyncio.CancelledError,
                current_task=asyncio.current_task,
                wait_for=wait,
            ),
        )
        monkeypatch.setattr(runner, "tick", tick)
        monkeypatch.setattr(runner, "dispatch", dispatch)
        monkeypatch.setattr(runner, "claim_job", claim)
        monkeypatch.setattr(runner, "_run_job", execute)
        monkeypatch.setattr(runner, "TICK_FAILED", tick_failed)
        monkeypatch.setattr(runner, "OUTBOX_FAILED", outbox_failed)
        monkeypatch.setattr(runner, "ALIVE", alive)
        await runner.serve(engine, routes, stop)  # type: ignore[arg-type]
        wait.assert_not_awaited()
        assert heartbeats == len(moments)
        assert lap == len(moments)
        assert claim.await_count == execute.await_count == len(moments)
        assert all(
            call.args == (engine, routes.kinds()) and call.kwargs == {"expire": True}
            for call in claim.await_args_list
        )
        assert ticks == ([100.0, 130.0, 190.0] if failure == "tick" else [100.0, 160.0])
        assert dispatches == (moments if failure == "tick" else [100.0, 130.0, 159.0, 160.0, 190.0])
        assert tick_failed.inc.call_count == (1 if failure == "tick" else 0)
        assert outbox_failed.inc.call_count == (1 if failure == "outbox" else 0)
        assert transactions.count("rollback") == 1
        assert transactions.count("commit") == len(ticks) + len(dispatches) - 1
        assert alive.set.call_args_list == [((1,), {})] * len(moments)

    asyncio.run(check())
