# SPDX-License-Identifier: MIT
"""The failure metric must describe committed transitions, not attempted writes."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from prometheus_client import CollectorRegistry, Counter, generate_latest
from weather.ai import runner as intel
from weather.ai.analyze import register as register_analysis
from weather.db import jobs
from weather.scheduler import runner
from weather.scheduler.registry import JobContext, Registry
from weather.search.documents import register as register_search


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> CollectorRegistry:
    metrics = CollectorRegistry()
    monkeypatch.setattr(
        runner,
        "TERMINAL_FAILED",
        Counter(
            "weather_jobs_terminal_failures_total", "Terminal", ["kind", "reason"], registry=metrics
        ),
    )
    monkeypatch.setattr(
        runner,
        "FAILED",
        Counter("weather_jobs_failed_total", "Attempts", ["reason"], registry=metrics),
    )
    return metrics


@pytest.mark.parametrize("consumer", [runner, intel], ids=["scheduler", "intel"])
def test_initialized_exposition_for_only_the_consumers_registered_kinds(
    consumer: Any, metrics: CollectorRegistry
) -> None:
    async def check() -> None:
        if consumer is runner:
            registry = runner.installed_registry()
        else:
            registry = Registry()
            register_analysis(registry, Mock())
            register_search(registry, Mock(), slot=Mock())
        stop = asyncio.Event()
        stop.set()
        if consumer is runner:
            await consumer.serve(Mock(), registry, stop)
        else:
            await consumer.serve(Mock(), registry, Mock(), stop)
        samples = [
            sample
            for metric in metrics.collect()
            for sample in metric.samples
            if sample.name == "weather_jobs_terminal_failures_total"
        ]
        assert {sample.labels["kind"] for sample in samples} == registry.kinds()
        assert samples and all(sample.value == 0 for sample in samples)
        assert all(set(sample.labels) == {"kind", "reason"} for sample in samples)
        assert {sample.labels["reason"] for sample in samples} == {"handler", "attempts_exhausted"}
        exposition = generate_latest(metrics).decode()
        for kind in registry.kinds():
            assert (
                f'weather_jobs_terminal_failures_total{{kind="{kind}",reason="handler"}} 0.0'
                in exposition
            )

    asyncio.run(check())


@pytest.mark.parametrize("commit_error", [False, True])
def test_exhausted_claim_metrics_follow_commit_and_bound_kind(
    monkeypatch: pytest.MonkeyPatch, metrics: CollectorRegistry, commit_error: bool
) -> None:
    def count() -> float:
        return metrics.get_sample_value(
            "weather_jobs_terminal_failures_total",
            {"kind": "test.registered", "reason": "attempts_exhausted"},
        ) or 0

    class Engine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[None]:
            yield None
            assert count() == 0
            if commit_error:
                raise RuntimeError("synthetic commit failure")

    async def claim(*args: Any, **kwargs: Any) -> None:
        kwargs["exhausted"].extend(["test.registered", "test.registered", "unknown"])

    async def check() -> None:
        monkeypatch.setattr(jobs, "claim", claim)
        if commit_error:
            with pytest.raises(RuntimeError):
                await runner.claim_job(Engine(), {"test.registered"})  # type: ignore[arg-type]
        else:
            assert await runner.claim_job(Engine(), {"test.registered"}) is None  # type: ignore[arg-type]
        assert count() == (0 if commit_error else 2)
        assert "unknown" not in generate_latest(metrics).decode()

    asyncio.run(check())


@pytest.mark.parametrize("consumer", [runner, intel], ids=["scheduler", "intel"])
@pytest.mark.parametrize(
    "outcome,attempt,terminal,attempts",
    [
        ("retry", 1, 0, 1),
        ("retry", 4, 0, 1),
        ("final", 5, 1, 1),
        ("final", 6, 1, 1),
        ("stale", 5, 0, 1),
        ("rollback", 5, 0, 1),
        ("commit_error", 5, 0, 1),
        ("success", 5, 0, 0),
        ("lease_lost", 5, 0, 0),
        ("repeated", 5, 1, 2),
        ("unregistered", 5, 0, 1),
    ],
)
def test_consumers_count_only_committed_owned_final_failures(
    monkeypatch: pytest.MonkeyPatch,
    metrics: CollectorRegistry,
    consumer: Any,
    outcome: str,
    attempt: int,
    terminal: int,
    attempts: int,
) -> None:
    async def check() -> None:
        stop = asyncio.Event()
        kind = "test.registered"
        job = jobs.Job(
            uuid4(),
            "unknown" if outcome == "unregistered" else kind,
            {"private": "never-a-label"},
            datetime.now(UTC) + timedelta(minutes=10),
            attempt,
        )
        writes = 0
        committed = False
        baseline = 0.0

        def count() -> float:
            return (
                metrics.get_sample_value(
                    "weather_jobs_terminal_failures_total", {"kind": kind, "reason": "handler"}
                )
                or 0
            )

        class Engine:
            @asynccontextmanager
            async def begin(self) -> AsyncIterator[None]:
                nonlocal committed
                before = writes
                yield None
                if writes > before:
                    # The UPDATE succeeded, but the transaction has not exited yet.
                    assert count() == baseline
                    if outcome == "commit_error":
                        raise RuntimeError("synthetic commit failure")
                    committed = True

        async def fail(connection: Any, failed: jobs.Job, **kwargs: Any) -> bool:
            nonlocal writes
            writes += 1
            assert failed == job
            assert kwargs == {
                "reason": "handler",
                "retry": attempt < 5,
                "delay_seconds": min(300, 5 * 2 ** min(attempt, 6)),
            }
            if outcome == "rollback":
                raise RuntimeError("synthetic update failure")
            return outcome != "stale" and not committed

        async def handler(context: JobContext) -> None:
            if outcome == "success":
                await context.commit()
                return
            if outcome == "lease_lost":
                raise jobs.LeaseLost("synthetic lease loss")
            raise ValueError("private message never labels the counter")

        async def claim(*args: Any, **kwargs: Any) -> jobs.Job:
            assert kwargs["kinds"] == {kind}
            stop.set()
            return job

        registry = Registry()
        registry.register(kind, handler)
        monkeypatch.setattr(jobs, "fail", fail)
        monkeypatch.setattr(jobs, "claim", claim)
        monkeypatch.setattr(JobContext, "commit", AsyncMock())
        monkeypatch.setattr(consumer, "tick", AsyncMock())
        monkeypatch.setattr(runner, "dispatch", AsyncMock())
        monkeypatch.setattr(jobs, "expire", AsyncMock())
        monkeypatch.setattr(runner, "beat", Mock())

        async def serve_once() -> None:
            if consumer is runner:
                await consumer.serve(Engine(), registry, stop)
            else:
                await consumer.serve(Engine(), registry, Mock(check_evidence=AsyncMock()), stop)

        await serve_once()
        if outcome == "repeated":
            assert committed and count() == 1
            baseline = count()
            stop.clear()
            await serve_once()
        assert count() == terminal
        assert (
            metrics.get_sample_value("weather_jobs_failed_total", {"reason": "handler"}) or 0
        ) == attempts
        assert writes == attempts
        assert "unknown" not in generate_latest(metrics).decode()
        assert "private" not in generate_latest(metrics).decode()
        if outcome in {"rollback", "commit_error"}:
            assert not committed
            assert next(iter(consumer.ALIVE.collect())).samples[0].value == 0

    asyncio.run(check())
