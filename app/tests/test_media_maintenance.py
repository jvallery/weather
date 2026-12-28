# SPDX-License-Identifier: MIT
"""The scheduled process must distinguish unknown, failed and genuinely empty passes."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from prometheus_client import CollectorRegistry, generate_latest
from weather.publish import catalog, maintenance, metrics
from weather.publish.model import MEDIA_BUCKET, ORIGINALS_BUCKET
from weather.scheduler import lifecycle


def test_pending_age_has_no_sample_until_observed_and_zero_is_real() -> None:
    gauge = metrics.PendingAge()
    registry = CollectorRegistry()
    registry.register(gauge)
    name = b"weather_publish_oldest_pending_seconds "
    assert registry.get_sample_value("weather_publish_oldest_pending_seconds") is None
    gauge.set(123)
    assert name + b"123.0" in generate_latest(registry)
    gauge.set(0)
    assert name + b"0.0" in generate_latest(registry)
    gauge.clear()
    assert registry.get_sample_value("weather_publish_oldest_pending_seconds") is None


@pytest.mark.parametrize("failure", ["counts", "exception", "timeout", "suppressed", "cancelled"])
def test_failed_stage_never_advances_last_success(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    success = SimpleNamespace(labels=lambda _: SimpleNamespace(set_to_current_time=lambda: None))
    calls: list[str] = []
    success.labels = lambda _: SimpleNamespace(set_to_current_time=lambda: calls.append("success"))
    monkeypatch.setattr(maintenance, "LAST_SUCCESS", success)

    async def operation() -> dict[str, Any]:
        if failure == "counts":
            return {"committed": 2, "errors": 1}
        if failure == "exception":
            raise RuntimeError("unavailable")
        if failure == "cancelled":
            raise asyncio.CancelledError
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if failure != "suppressed":
                raise
        return {}

    async def check() -> None:
        if failure == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await maintenance.stage("reconcile", operation, 0.01)
        else:
            assert not await maintenance.stage("reconcile", operation, 0.01)

    outcome = {"counts": "error", "exception": "error",
               "timeout": "timeout", "suppressed": "timeout", "cancelled": "cancelled"}[failure]
    before = maintenance.PASSES.labels("reconcile", outcome)._value.get()
    asyncio.run(check())
    assert calls == []
    assert maintenance.PASSES.labels("reconcile", outcome)._value.get() == before + 1


@pytest.mark.parametrize("failure", ["counts", "timeout"])
def test_partial_reconcile_does_not_skip_previews_or_database_observation(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    async def reconcile_result(*args: Any, **kwargs: Any) -> dict[str, int]:
        if failure == "timeout":
            await asyncio.Event().wait()
        return {"committed": 2, "errors": 1}

    reconcile = AsyncMock(side_effect=reconcile_result)
    expire = AsyncMock(return_value={"candidates": {}, "expired": 0})
    gc = AsyncMock(return_value={"errors": 0, "deleted": 0})
    pending = AsyncMock(return_value={"oldest_pending_seconds": 50})
    monkeypatch.setattr(maintenance, "reconcile", reconcile)
    monkeypatch.setattr(lifecycle, "expire", expire)
    monkeypatch.setattr(lifecycle, "gc", gc)
    monkeypatch.setattr(maintenance, "observe_pending", pending)
    engine: Any = object()
    stores: Any = {MEDIA_BUCKET: object(), ORIGINALS_BUCKET: object()}
    # Even future flag changes cannot make this role delete or expire anything.
    settings = lifecycle.LifecycleSettings(
        gc_enabled=True, retention_enabled=True, hourly_deletion_enabled=True,
    )
    assert not asyncio.run(maintenance.run_pass(engine, stores, settings, timeout=0.3))
    reconcile.assert_awaited_once_with(engine, stores, intents_only=True)
    expire.assert_awaited_once_with(engine, settings, dry_run=True)
    assert gc.await_count == 2
    for bucket in stores:
        gc.assert_any_await(engine, stores[bucket], settings, dry_run=True)
    pending.assert_awaited_once_with(engine)


class ReadOnlyDatabase:
    def __init__(self) -> None:
        self.queries: list[str] = []

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[ReadOnlyDatabase]:
        yield self

    async def execute(self, query: object, params: object = None) -> Any:
        sql = str(query).strip()
        assert sql.startswith(("SELECT", "WITH"))
        assert not any(word in sql for word in ("UPDATE ", "INSERT ", "DELETE "))
        self.queries.append(sql)
        row = SimpleNamespace(object_key="video/test.mp4")
        return SimpleNamespace(scalar_one=lambda: 0, all=lambda: [row])


def test_explicit_gc_preview_needs_no_recovery_configuration_and_cannot_write() -> None:
    engine: Any = ReadOnlyDatabase()
    store: Any = SimpleNamespace(bucket=MEDIA_BUCKET, delete=AsyncMock())
    settings = lifecycle.LifecycleSettings(gc_enabled=True)
    result = asyncio.run(lifecycle.gc(engine, store, settings, dry_run=True))
    assert result == {"orphan_candidates": 1, "tombstone_candidates": 1,
                      "deleted": 0, "kept_after_audit": 0, "errors": 0}
    assert len(engine.queries) == 4
    store.delete.assert_not_awaited()
    with pytest.raises(lifecycle.GcRefused, match="pitr_window_missing"):
        asyncio.run(lifecycle.gc(engine, store, settings))


def test_explicit_expiry_preview_cannot_write(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = SimpleNamespace(rule="video", asset_class="video")
    monkeypatch.setattr(lifecycle, "expiry_candidates", AsyncMock(return_value=[candidate]))
    engine: Any = ReadOnlyDatabase()
    settings = lifecycle.LifecycleSettings(retention_enabled=True, hourly_deletion_enabled=True)
    result = asyncio.run(lifecycle.expire(engine, settings, dry_run=True))
    assert result == {"candidates": {"video:video": 1}, "expired": 0}
    assert engine.queries == []


def test_failed_database_read_clears_previous_pending_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gauge = metrics.PendingAge()
    gauge.set(0)
    monkeypatch.setattr(metrics, "OLDEST_PENDING", gauge)
    monkeypatch.setattr(catalog, "oldest_pending_seconds", AsyncMock(side_effect=RuntimeError))
    engine: Any = ReadOnlyDatabase()
    with pytest.raises(RuntimeError):
        asyncio.run(maintenance.observe_pending(engine))
    assert gauge.value is None


def test_database_timeout_clears_previous_pending_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    gauge = metrics.PendingAge()
    gauge.set(0)
    monkeypatch.setattr(metrics, "OLDEST_PENDING", gauge)

    async def blocked(*args: Any) -> float:
        await asyncio.Event().wait()
        return 0

    monkeypatch.setattr(catalog, "oldest_pending_seconds", blocked)
    engine: Any = ReadOnlyDatabase()
    assert not asyncio.run(maintenance.stage(
        "pending", lambda: maintenance.observe_pending(engine), 0.01,
    ))
    assert gauge.value is None


def test_serve_is_serial_and_stops_without_starting_another_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def check() -> None:
        stop = asyncio.Event()

        async def run_pass(*args: Any, **kwargs: Any) -> bool:
            nonlocal calls
            calls += 1
            stop.set()
            return True

        monkeypatch.setattr(maintenance, "run_pass", run_pass)
        engine: Any = object()
        await maintenance.serve(engine, {}, lifecycle.LifecycleSettings(), stop)

    asyncio.run(check())
    assert calls == 1
