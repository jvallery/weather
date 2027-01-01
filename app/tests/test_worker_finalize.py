# SPDX-License-Identifier: MIT
"""#146: a complete segment is finalized in a task, off the loop, with one writer per segment."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import uuid
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from prometheus_client import REGISTRY
from weather.pipeline import finalize, metrics, render, schedule
from weather.pipeline.finalize import RESULT, HashedBlocks
from weather.pipeline.intake import Expected, FrameDeferred
from weather.pipeline.recipe import Recipe
from weather.pipeline.render import SegmentJob
from weather.pipeline.worker import PipelineConfig, Worker
from weather.publish.model import ProductError, ProductFile
from weather.publish.publisher import Publisher, describe

CAMERA = "skycam_east"
NOW = datetime(2026, 10, 23, 18, 0, tzinfo=UTC)


def _row() -> schedule.SegmentRow:
    job = SegmentJob(CAMERA, date(2026, 10, 23), "daytime", 1, NOW, NOW, 120)
    return schedule.SegmentRow(id=uuid.uuid4(), state="processing", job=job)


def _worker(tmp_path: Path) -> Worker:
    config = PipelineConfig(
        camera=CAMERA, staging=tmp_path, expected=Expected(CAMERA, 2000, 0, 64, 48), recipe=Recipe()
    )
    return Worker(config, None, None, None, background_finalize=True)  # type: ignore[arg-type]


def _complete() -> Any:
    geometry = SimpleNamespace(start=Fraction(0), end=Fraction(10), owned=lambda *_: (0, 0))
    return SimpleNamespace(
        complete=True, rendered=None, geometry=geometry, advance=lambda *_, **__: 0
    )


def test_the_loop_returns_while_a_complete_segment_finalizes_and_never_starts_a_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _row()

    async def active(*_: object) -> list[schedule.SegmentRow]:
        return [row]

    monkeypatch.setattr(schedule, "active", active)
    worker = _worker(tmp_path)
    renderers: list[uuid.UUID] = []

    def renderer(segment: schedule.SegmentRow) -> Any:
        renderers.append(segment.id)
        return _complete()

    monkeypatch.setattr(worker, "renderer", renderer)
    release = asyncio.Event()
    calls: list[uuid.UUID] = []

    async def finalize(segment: schedule.SegmentRow, *_: object) -> None:
        calls.append(segment.id)
        await release.wait()

    monkeypatch.setattr(worker, "_finalize", finalize)

    async def scenario() -> None:
        await worker.step(NOW)  # returns with the finalize still running
        await asyncio.sleep(0)  # let the task start
        assert list(worker.finalizing) == [row.id] and calls == [row.id]
        task = worker.finalizing[row.id]
        await worker.step(NOW)  # the same segment again: skipped, not rendered or finalized
        await worker.step(NOW)
        assert worker.finalizing == {row.id: task} and calls == [row.id]
        assert renderers == [row.id]
        release.set()
        await task
        assert worker.finalizing == {}

    asyncio.run(scenario())


def test_one_finalize_runs_at_a_time_per_camera(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    running, peak, done = 0, 0, []

    async def finalize(segment: schedule.SegmentRow, *_: object) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        done.append(segment.id)

    worker._finalize = finalize  # type: ignore[method-assign]
    rows = [_row(), _row(), _row()]

    async def scenario() -> None:
        for row in rows:
            worker._start_finalize(row, _complete())
            worker._start_finalize(row, _complete())  # a repeat while in flight is ignored
        assert len(worker.finalizing) == 3
        await asyncio.gather(*worker.finalizing.values())

    asyncio.run(scenario())
    assert peak == 1 and sorted(done) == sorted(r.id for r in rows)


def test_a_failed_finalize_backs_off_with_its_stage_and_frees_the_segment(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    row = _row()

    async def finalize(
        segment: schedule.SegmentRow, renderer: Any, now: datetime, progress: list[str]
    ) -> None:
        progress[0] = "publish"
        raise RuntimeError("killed")

    worker._finalize = finalize  # type: ignore[method-assign]

    async def scenario() -> None:
        worker._start_finalize(row, _complete())
        await asyncio.gather(*worker.finalizing.values())

    asyncio.run(scenario())
    assert worker.finalizing == {}
    failures, retry_at = worker.backoff[row.id]
    assert failures == 1 and retry_at > NOW


def test_a_changed_block_drops_the_cached_renderer_so_a_repair_reloads(tmp_path: Path) -> None:
    from weather.pipeline.finalize import BlocksChanged

    worker = _worker(tmp_path)
    row = _row()
    worker.renderers[row.id] = _complete()

    async def finalize(
        segment: schedule.SegmentRow, renderer: Any, now: datetime, progress: list[str]
    ) -> None:
        progress[0] = "prepare"
        raise BlocksChanged("Mezzanine block changed on the staging share")

    worker._finalize = finalize  # type: ignore[method-assign]

    async def scenario() -> None:
        worker._start_finalize(row, worker.renderers[row.id])
        await asyncio.gather(*worker.finalizing.values())

    asyncio.run(scenario())
    assert row.id not in worker.renderers
    assert worker.backoff[row.id][0] == 1


@pytest.mark.parametrize("change", ["size", "mtime"])
def test_blocks_changed_unchanged_metadata_reads_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: str,
) -> None:
    worker = _worker(tmp_path)
    row = _row()
    rows = [row]
    blocks = [tmp_path / "first", tmp_path / "second"]
    for block in blocks:
        block.write_bytes(b"x")
    reads: list[int] = []

    async def active(*_: object) -> list[schedule.SegmentRow]:
        return rows

    async def finalize(
        segment: schedule.SegmentRow, renderer: Any, now: datetime, progress: list[str]
    ) -> None:
        progress[0] = "prepare"
        # No encoder needed. The verdict reads the unfed bytes and rejects the first block.
        source = HashedBlocks(blocks, ["0" * 64] * 2, on_read=lambda size, _: reads.append(size))
        source.close()
        source.verdict()

    monkeypatch.setattr(schedule, "active", active)
    monkeypatch.setattr(worker, "renderer", lambda _: _complete())
    monkeypatch.setattr(worker, "_finalize", finalize)

    async def attempt(when: datetime) -> None:
        await worker.step(when)
        await asyncio.gather(*worker.finalizing.values())

    async def scenario() -> None:
        await attempt(NOW)
        await attempt(worker.backoff[row.id][1])
        assert worker.backoff[row.id][0] == 2
        assert reads == [1]

        # Metadata-only retries still report a stuck prepare at maximum backoff.
        failures = metrics.FAILURES.labels(CAMERA, "prepare")
        before_count = failures._value.get()
        worker.backoff[row.id] = (10, NOW)
        await attempt(NOW)
        assert failures._value.get() == before_count + 1
        assert caplog.records[-1].message == "segment_stuck"
        assert caplog.records[-1].fields["error"] == "BlocksChanged"
        assert reads == [1]

        # A failed stat cannot clear the mismatch or allow another read.
        hidden = blocks[1].rename(tmp_path / "hidden")
        await attempt(worker.backoff[row.id][1])
        hidden.rename(blocks[1])
        await attempt(worker.backoff[row.id][1])
        assert reads == [1]

        # Even a change to a later block must allow another complete verification.
        second = blocks[1]
        before = second.stat()
        if change == "size":
            second.write_bytes(b"xx")
            os.utime(second, ns=(before.st_atime_ns, before.st_mtime_ns))
        else:
            os.utime(second, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        await attempt(worker.backoff[row.id][1])
        await attempt(worker.backoff[row.id][1])
        assert reads == [1, 1]

        rows.clear()
        await attempt(NOW)
        rows.append(row)
        await attempt(NOW)
        assert reads == [1, 1, 1]

    asyncio.run(scenario())


def test_another_failure_keeps_the_cached_renderer(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    row = _row()
    cached = _complete()
    worker.renderers[row.id] = cached

    async def finalize(
        segment: schedule.SegmentRow, renderer: Any, now: datetime, progress: list[str]
    ) -> None:
        progress[0] = "publish"
        raise RuntimeError("killed")

    worker._finalize = finalize  # type: ignore[method-assign]

    async def scenario() -> None:
        worker._start_finalize(row, cached)
        await asyncio.gather(*worker.finalizing.values())

    asyncio.run(scenario())
    assert worker.renderers[row.id] is cached


@pytest.mark.parametrize("offset", [None, -1, 1])
def test_film_without_capture_times_is_unavailable(tmp_path: Path, offset: int | None) -> None:
    job = SegmentJob(CAMERA, NOW.date(), "daytime", 1, NOW - timedelta(minutes=4), NOW, 120)
    row = schedule.SegmentRow(id=uuid.uuid4(), state="processing", job=job)
    renderer = _worker(tmp_path).renderer(row)
    # All slates. A capture bound, if present, still extends the embargo past segment end.
    upper = None if offset is None else render.micros(renderer.geometry.end + offset)
    for first in (0, 60):
        renderer.metas.append({
            "first": first,
            "last": first + 60,
            "frames": [{"slate": True, "coverage": 0}] * 60,
            "slots": {},
            "inputs": [],
            "max_upper": upper if first else None,
            "duplicates": 0,
            "reported_losses": 0,
        })
    prepared = finalize.prepare(renderer, weather=None, expected_revision=0)
    result = prepared.result
    assert result.slots.expected > 0 and result.slots.accepted == result.exposure.rendered == 0
    assert (result.state, result.reason) == ("unavailable", "insufficient_coverage")
    assert prepared.files == ()
    assert result.public_not_before == NOW + timedelta(seconds=630 + max(0, offset or 0))
    assert prepared.sidecar["public_not_before"] == result.public_not_before.isoformat()
    restarted = _worker(tmp_path).renderer(row)
    assert finalize.prepare(restarted, weather=None, expected_revision=0) == prepared


def test_finalize_hands_the_camera_ceiling_to_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import worker as module

    worker, row = _worker(tmp_path), _row()
    seen: dict[str, Any] = {}

    async def nothing(*_: object) -> Any:
        return SimpleNamespace(revision=0)

    def prepare(_: object, **options: Any) -> None:
        seen.update(options)
        raise RuntimeError("stop here")

    monkeypatch.setattr(schedule, "mark_durable", nothing)
    monkeypatch.setattr(schedule, "mark_processing", nothing)
    monkeypatch.setattr(schedule, "current_video", nothing)
    monkeypatch.setattr(worker, "weather", SimpleNamespace(summary=nothing))
    monkeypatch.setattr(module, "prepare", prepare)
    renderer: Any = SimpleNamespace(directory=tmp_path)
    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(worker._finalize(row, renderer, NOW, [""]))
    assert seen["verify_bytes_per_second"] == 16 * (1 << 20)
    assert seen["verify_ceiling_bytes_per_second"] == 16 * (1 << 20)
    assert sum(module.VERIFY_CEILING_MIBPS.values()) * (1 << 20) * 305 / 300 < 60e6


@pytest.mark.parametrize(
    ("error", "dropped"),
    [
        (OSError(errno.EIO, "share"), True),
        (FileExistsError("Durable block already exists"), True),
        (FrameDeferred(), False),
        (TimeoutError(), False),
    ],
)
def test_a_share_error_drops_the_cached_renderer(
    tmp_path: Path, error: Exception, dropped: bool
) -> None:
    worker, row = _worker(tmp_path), _row()
    worker.renderers[row.id] = _complete()
    worker._failed(row, datetime.now(UTC), "render", error)
    assert (row.id not in worker.renderers) is dropped


@pytest.mark.parametrize("damaged", ["web.mp4", "poster.jpg"])
def test_a_film_whose_file_changed_after_its_check_is_prepared_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged: str
) -> None:
    from weather.pipeline import worker as worker_module

    names = ("native.mp4", "web.mp4", "mobile.mp4", "poster.jpg")
    directory = tmp_path / "film"
    (directory / "out").mkdir(parents=True)
    renderer: Any = SimpleNamespace(directory=directory, complete=True)
    prepares = 0
    published: list[dict[str, str]] = []

    def prepare(*_: Any, **__: Any) -> Any:
        nonlocal prepares
        if not (directory / RESULT).exists():
            prepares += 1
            for name in names:
                (directory / "out" / name).write_bytes(name.encode() * 50)
            (directory / RESULT).write_text("{}")
        checks = [
            SimpleNamespace(
                role=name.split(".")[0],
                sha256=hashlib.sha256(name.encode() * 50).hexdigest(),
                bytes=len(name) * 50,
            )
            for name in names
        ]
        result = SimpleNamespace(
            camera=CAMERA, cycle_date=NOW.date(), segment="daytime", frames=120,
            starts_at=NOW - timedelta(hours=2), ends_at=NOW - timedelta(hours=1),
            public_not_before=NOW, state="published", reason=None, expected_revision=0,
            renditions=checks[:3], posters=checks[3:],
            sidecar_sha256=hashlib.sha256(ProductFile.sidecar({}).data or b"").hexdigest(),
            slots=SimpleNamespace(fraction=1.0),
            exposure=SimpleNamespace(gaps=[]),
            model_dump=lambda mode: {"state": "published"},
        )
        files = tuple(
            {
                "role": name.split(".")[0], "extension": name.split(".")[1],
                "path": f"out/{name}", "width": 1920, "height": 870,
            }
            for name in names
        )
        return SimpleNamespace(result=result, sidecar={}, files=files)

    class Store(Publisher):
        async def stage(self, product: Any, **_: Any) -> Any:
            published.append({f.role: (await describe(product, f)).sha256 for f in product.files})

        async def commit(self, *_: Any, **__: Any) -> Any:
            return None

    async def done(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(revision=0)

    async def finish(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(worker_module, "prepare", prepare)
    for name in ("mark_durable", "mark_processing", "current_video"):
        monkeypatch.setattr(schedule, name, done)
    monkeypatch.setattr(schedule, "finish", finish)
    worker, row = _worker(tmp_path), _row()
    worker.publisher = Store(None, {})  # type: ignore[arg-type]
    worker.weather = SimpleNamespace(summary=done)  # type: ignore[assignment]

    def counted() -> float:
        labels = {"camera": CAMERA, "stage": "publish"}
        name = "weather_pipeline_output_verify_failures_total"
        return REGISTRY.get_sample_value(name, labels) or 0

    before = counted()

    async def scenario() -> None:
        prepare()
        path = directory / "out" / damaged
        path.write_bytes(b"X" + path.read_bytes()[1:])  # one byte, after the check
        with pytest.raises(ProductError, match="changed"):
            await worker._finalize(row, renderer, NOW, [""])
        assert published == [] and counted() == before + 1
        assert not (directory / RESULT).exists()
        await worker._finalize(row, renderer, NOW, [""])

    asyncio.run(scenario())
    assert prepares == 2 and len(published) == 1
    assert published[0][damaged.split(".")[0]] == (
        hashlib.sha256(damaged.encode() * 50).hexdigest()
    )


def test_an_output_the_share_returns_differently_is_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "web.mp4"
    path.write_bytes(b"film" * 100)
    good = finalize._stored_output(path, CAMERA)
    assert good == hashlib.sha256(b"film" * 100).hexdigest()
    monkeypatch.setattr(render, "drop_cached", lambda p: p.write_bytes(b"Film" * 100))
    with pytest.raises(finalize.OutputReadbackError):
        finalize._stored_output(path, CAMERA)
