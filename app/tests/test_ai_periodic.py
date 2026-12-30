# SPDX-License-Identifier: MIT
"""Upkeep failures must not starve analysis jobs or later evidence intervals."""

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
import yaml
from weather.ai import analyze, runner
from weather.api.source import SourceUnavailable
from weather.scheduler.registry import Registry

NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("failure", ["error", "timeout"])
@pytest.mark.parametrize("step", ["tick", "evidence"])
def test_periodic_failure_backs_off_and_jobs_keep_running(
    monkeypatch: pytest.MonkeyPatch, failure: str, step: str
) -> None:
    async def scenario() -> None:
        stop = asyncio.Event()
        calls = 0
        cancelled = False

        async def failing(*args: Any, **kwargs: Any) -> None:
            if failure == "error":
                raise ValueError("synthetic")
            nonlocal cancelled
            try:
                await asyncio.Event().wait()
            finally:
                cancelled = True

        upkeep = AsyncMock(side_effect=failing)
        healthy = AsyncMock()
        monkeypatch.setattr(runner, "tick", upkeep if step == "tick" else healthy)
        analyzer = SimpleNamespace(
            profile_id="configured-profile",
            check_evidence=upkeep if step == "evidence" else healthy,
        )
        monkeypatch.setattr(runner, "TICK_TIMEOUT_SECONDS", 0.001)
        monkeypatch.setattr(runner, "EVIDENCE_TIMEOUT_SECONDS", 0.001)

        async def claim(*args: Any, **kwargs: Any) -> object:
            nonlocal calls
            calls += 1
            if calls == 2:
                stop.set()
            return object()

        monkeypatch.setattr(runner, "claim_job", claim)
        execute = AsyncMock()
        monkeypatch.setattr(runner, "_run_job", execute)
        metric = runner.PERIODIC_FAILURES.labels(step, failure)
        before = metric._value.get()
        await asyncio.wait_for(runner.serve(Mock(), Registry(), analyzer, stop), timeout=1)
        assert calls == execute.await_count == 2
        assert upkeep.await_count == healthy.await_count == 1
        assert metric._value.get() == before + 1
        assert cancelled is (failure == "timeout")
        if step == "tick":
            assert upkeep.call_args.kwargs == {"profile_id": "configured-profile"}

    asyncio.run(scenario())


class Engine:
    def __init__(self, connection: Any) -> None:
        self.connection = connection

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:
        yield self.connection

    connect = begin


def test_tick_queues_a_bounded_batch_for_the_configured_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = object()
    for name in ("purge_raw", "expire", "nightly"):
        monkeypatch.setattr(runner.store, name, AsyncMock(return_value=0))
    monkeypatch.setattr(runner.store, "queue_depth", AsyncMock(return_value=(0, 0)))
    enqueue = AsyncMock()
    monkeypatch.setattr(runner.documents, "enqueue_missing", enqueue)
    asyncio.run(runner.tick(Engine(connection), NOW, profile_id="configured-profile"))
    enqueue.assert_awaited_once_with(connection, "configured-profile", NOW, limit=100)


@pytest.mark.parametrize(
    ("failures", "visited", "refreshed"),
    [({1}, 6, 5), ({1, 2, 3, 4, 5, 6}, 3, 0), ({1, 2, 4, 5}, 6, 2)],
)
@pytest.mark.parametrize("failure", ["unavailable", "timeout"])
def test_evidence_skips_failed_intervals_but_bounds_consecutive_source_failures(
    monkeypatch: pytest.MonkeyPatch,
    failures: set[int],
    visited: int,
    refreshed: int,
    failure: str,
) -> None:
    rows = [
        {
            "video_id": UUID(int=i),
            "publication_id": UUID(int=i + 10),
            "revision": 2,
            "starts_at": NOW + timedelta(hours=i),
            "ends_at": NOW + timedelta(hours=i + 1),
            "evidence_hash": "old",
        }
        for i in range(1, 7)
    ]
    updates: list[dict[str, Any]] = []

    class Connection:
        async def execute(self, statement: Any, params: dict[str, Any]) -> Any:
            sql = str(statement)
            if sql.startswith("SELECT"):
                assert "ORDER BY a.evidence_checked_at NULLS FIRST" in sql
                return SimpleNamespace(mappings=lambda: rows)
            # A failed read cannot mark a newer revision/publication checked.
            assert "revision=:revision" in sql and "publication_id=:publication" in sql
            updates.append(params)

    async def read_packet(source: Any, nonce: str, start: datetime, end: datetime) -> Any:
        index = int((start - NOW).total_seconds() / 3600)
        if index in failures:
            if failure == "timeout":
                await asyncio.Event().wait()
            raise SourceUnavailable()
        return SimpleNamespace(evidence_hash="changed")

    read = AsyncMock(side_effect=read_packet)
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(analyze, "read_packet", read)
    monkeypatch.setattr(analyze, "EVIDENCE_READ_TIMEOUT_SECONDS", 0.001)
    monkeypatch.setattr(analyze.store, "request_refresh", refresh)
    analyzer = analyze.Analyzer(
        Engine(Connection()), Mock(), Mock(), Mock(), Mock(), profile_id="test"
    )
    before = analyze.EVIDENCE_FAILURES._value.get()
    assert asyncio.run(analyzer.check_evidence(NOW)) == refreshed
    assert read.await_count == visited and refresh.await_count == refreshed
    assert updates == [
        {"now": NOW, "video": r["video_id"], "revision": 2, "publication": r["publication_id"]}
        for r in rows[:visited]
        if r["video_id"].int in failures
    ]
    assert analyze.EVIDENCE_FAILURES._value.get() == before + len(updates)


def test_external_evidence_cancellation_does_not_mark_a_failed_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        entered = asyncio.Event()

        async def read_packet(*args: Any) -> None:
            entered.set()
            await asyncio.Event().wait()

        read = AsyncMock(side_effect=read_packet)
        monkeypatch.setattr(analyze, "read_packet", read)
        row = {"starts_at": NOW, "ends_at": NOW + timedelta(hours=1)}
        connection = SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(mappings=lambda: [row]))
        )
        analyzer = analyze.Analyzer(
            Engine(connection), Mock(), Mock(), Mock(), Mock(), profile_id="test"
        )
        before = analyze.EVIDENCE_FAILURES._value.get()
        task = asyncio.create_task(analyzer.check_evidence(NOW))
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert connection.execute.await_count == 1  # Selection only, no checked-time write.
        assert analyze.EVIDENCE_FAILURES._value.get() == before

    asyncio.run(scenario())


def _probe(path: Path) -> int:
    """The deployment's own liveness command, against another file."""
    documents = yaml.safe_load_all((ROOT / "deploy/k8s/intel/intel.yaml").read_text())
    pod = next(d for d in documents if d["kind"] == "Deployment")["spec"]["template"]["spec"]
    container = pod["containers"][0]
    env = {item["name"]: item["value"] for item in container["env"] if "value" in item}
    assert any(
        env["INTEL_HEARTBEAT_FILE"].startswith(mount["mountPath"] + "/")
        for mount in container["volumeMounts"]
        if mount["name"] == "work"
    )
    command = container["livenessProbe"]["exec"]["command"]
    assert env["INTEL_HEARTBEAT_FILE"] in command[-1]
    script = command[-1].replace(env["INTEL_HEARTBEAT_FILE"], str(path))
    return subprocess.run([sys.executable, *command[1:-1], script], check=False).returncode


def test_a_stopped_loop_fails_the_liveness_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    heartbeat = tmp_path / "heartbeat"
    assert _probe(heartbeat) == 0  # still starting
    monkeypatch.setattr(runner, "HEARTBEAT_FILE", str(heartbeat))
    monkeypatch.setattr(runner, "tick", AsyncMock())
    claims = 0

    async def claim(*_: Any, **__: Any) -> None:
        nonlocal claims
        claims += 1
        if claims == 2:
            await asyncio.Event().wait()  # a database that never answers

    async def no_wait(awaitable: Any, timeout: float) -> None:
        awaitable.close()
        await asyncio.sleep(0)

    monkeypatch.setattr(runner, "claim_job", claim)
    analyzer: Any = SimpleNamespace(profile_id="none", check_evidence=AsyncMock())

    async def scenario() -> None:
        monkeypatch.setattr(runner.asyncio, "wait_for", no_wait)
        loop = asyncio.create_task(runner.serve(Mock(), Registry(), analyzer, asyncio.Event()))
        while claims < 2:
            await asyncio.sleep(0)
        assert _probe(heartbeat) == 0  # it was alive until now
        os.utime(heartbeat, (time.time() - 301,) * 2)
        for _ in range(20):
            await asyncio.sleep(0)
        assert _probe(heartbeat) == 1  # nothing touches the file again
        loop.cancel()
        monkeypatch.undo()
        await asyncio.wait({loop}, timeout=1)

    asyncio.run(scenario())


def test_a_running_job_keeps_the_intel_heartbeat_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[Any] = []
    stop = asyncio.Event()

    async def run_job(*_: Any, alive: Any) -> None:
        given.append(alive)
        stop.set()

    monkeypatch.setattr(runner, "tick", AsyncMock())
    monkeypatch.setattr(runner, "claim_job", AsyncMock(return_value=object()))
    monkeypatch.setattr(runner, "_run_job", run_job)
    analyzer: Any = SimpleNamespace(profile_id="none", check_evidence=AsyncMock())
    asyncio.run(runner.serve(Mock(), Registry(), analyzer, stop))
    assert given == [runner.beat]
