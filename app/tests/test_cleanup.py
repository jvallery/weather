# SPDX-License-Identifier: MIT
"""Staging cleanup (#19): the four-condition rule, crash idempotence, tmp and render sweeps,
watermarks with a fake statvfs and the GC grace guard. The SQL catalog runs against real
PostgreSQL in test_cleanup_integration.py; here an in-memory catalog stands in for it."""

import asyncio
import contextlib
import errno
import itertools
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from weather.pipeline import synthetic
from weather.publish.objects import StoreError
from weather.scheduler import cleanup as cleanup_module
from weather.scheduler import lifecycle
from weather.scheduler.cleanup import (
    CONDITION_QUERIES,
    ChunkRow,
    Cleanup,
    CleanupSettings,
    Deletion,
    Facts,
    Housekeeping,
    Mode,
    RenderState,
    SegmentSpan,
    chunk_identity,
    decide,
    mezzanine_released,
    preview_passed,
    remove,
    render_deletable,
)
from weather.scheduler.lifecycle import GcRefused, LifecycleSettings, check_grace
from weather.scheduler.pressure import Level, Pressure, Watermarks

CAMERA = "skycam_east"
NS = synthetic.NS
W, H = 16, 8
T0 = datetime(2026, 10, 23, 15, 0, tzinfo=UTC)
LAG = timedelta(seconds=6)
REQUIRED = dict.fromkeys(("keogram", "hourly"), Mode.REQUIRED)
EXPECTED = (2000, 0, W, H)  # cadence_ms, phase_ms, width, height of the corpus


@pytest.mark.parametrize("failure", ["timeout", "cancel", "audit"])
def test_gc_uncertain_delete_quarantines_reuse_after_restart(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """Server completion outlives the client and follows the attempted publication."""
    from weather.publish import catalog

    class Database:
        def __init__(self) -> None:
            self.events: list[tuple[str, str]] = []
            self.pending: list[tuple[str, str]] = []
            self.locked = False
            self.attempts: dict[uuid.UUID, Any] = {}

        @contextlib.asynccontextmanager
        async def connect(self) -> AsyncIterator[Any]:
            yield self

        @contextlib.asynccontextmanager
        async def begin(self) -> AsyncIterator[Any]:
            self.pending = []
            before = {key: SimpleNamespace(**vars(row)) for key, row in self.attempts.items()}
            try:
                yield self
                self.events.extend(self.pending)
            except BaseException:
                self.attempts = before
                raise
            finally:
                self.pending = []
                self.locked = False

        async def execute(self, statement: Any, params: Any) -> Any:
            sql = str(statement)
            if "pg_advisory_xact_lock" in sql or "pg_try_advisory_xact_lock" in sql:
                self.locked = True
                return SimpleNamespace(scalar_one=lambda: True)
            unresolved = [row for row in self.attempts.values() if row.completed_at is None]
            if "SELECT count(*) FROM weather.object_delete" in sql:
                return SimpleNamespace(scalar_one=lambda: len(unresolved))
            if "SELECT count(*) FROM weather.object_put" in sql:
                return SimpleNamespace(scalar_one=lambda: 0)
            if "SELECT EXISTS (SELECT 1 FROM weather.object_delete" in sql:
                return SimpleNamespace(scalar_one=lambda: any(
                    row.object_key == params["key"] for row in unresolved
                ))
            if "INSERT INTO weather.object_delete" in sql:
                assert self.locked
                attempt = uuid.uuid4()
                self.attempts[attempt] = SimpleNamespace(
                    object_key=params["key"], action=params["action"], bucket=params["bucket"],
                    asset_id=params["asset"], reason=params["reason"], actor=params["actor"],
                    completed_at=None,
                )
                return SimpleNamespace(scalar_one=lambda: attempt)
            if "SELECT * FROM weather.object_delete" in sql:
                return SimpleNamespace(one=lambda: self.attempts[params["id"]])
            if "UPDATE weather.object_delete" in sql:
                self.attempts[params["id"]].completed_at = T0
                return None
            if sql == lifecycle.STILL_UNREFERENCED:
                assert self.locked
                return SimpleNamespace(scalar_one=lambda: True)
            assert sql in (lifecycle.GC_ORPHANS, lifecycle.GC_TOMBSTONES)
            keys = [] if sql == lifecycle.GC_TOMBSTONES else [
                key for key in ("first", "second")
                if ("gc_deleted", key) not in self.events
                and not any(row.object_key == key for row in unresolved)
                and (params["only"] is None or params["only"] == key)
            ]
            return SimpleNamespace(all=lambda: [SimpleNamespace(object_key=k) for k in keys])

    db = Database()

    async def event(connection: Any, action: str, bucket: str, key: str, *args: Any) -> None:
        assert connection.locked
        connection.pending.append((action, key))
        if failure == "audit" and key == "first":
            raise RuntimeError("process lost before audit commit")

    class Store:
        bucket = "weather-media"
        objects = {"first", "second"}
        calls: list[str]

        def __init__(self) -> None:
            self.release = asyncio.Event()
            self.remote: asyncio.Task[None] | None = None
            self.calls = []

        async def delete(self, key: str) -> None:
            assert not db.locked  # The durable decision has already committed.
            assert any(row.object_key == key for row in db.attempts.values())
            self.calls.append(key)
            if key == "first" and failure != "audit":
                async def delayed() -> None:
                    await self.release.wait()
                    self.objects.discard(key)

                self.remote = asyncio.create_task(delayed())
                if failure == "cancel":
                    raise asyncio.CancelledError
                raise StoreError("delete")  # Server work continues after client timeout.
            self.objects.discard(key)

    monkeypatch.setattr(lifecycle, "_event", event)

    async def check() -> None:
        store = Store()
        settings = LifecycleSettings(
            gc_enabled=True, pitr_window_days=30, b2_version_retention_days=40
        )
        if failure == "timeout":
            first = await lifecycle.gc(db, store, settings)  # type: ignore[arg-type]
            assert first["deleted"] == 1 and first["errors"] == 1
        else:
            with pytest.raises(asyncio.CancelledError if failure == "cancel" else RuntimeError):
                await lifecycle.gc(db, store, settings)  # type: ignore[arg-type]
        # A new publisher cannot commit against bytes the original DELETE can still remove.
        async with db.begin() as connection:
            with pytest.raises(catalog.DeleteBlocked):
                await asyncio.wait_for(catalog.lock_objects(connection, ["first"]), timeout=1)
        if store.remote is not None:
            assert "first" in store.objects
            store.release.set()
            await store.remote
        assert "first" not in store.objects
        # A restarted lifecycle pass sends no second request for the uncertain attempt.
        second = await lifecycle.gc(db, store, settings)  # type: ignore[arg-type]
        assert second["deleted"] == (0 if failure == "timeout" else 1)
        assert store.calls.count("first") == 1
        assert db.events == [("gc_deleted", "second")]
        assert [row.object_key for row in db.attempts.values() if row.completed_at is None] == [
            "first"
        ]
        assert not store.objects
        async with db.begin() as connection:
            with pytest.raises(catalog.DeleteBlocked):
                await catalog.lock_objects(connection, ["first"])
        async with db.begin() as connection:
            await catalog.lock_objects(connection, ["second"])
        assert (await lifecycle.gc(db, store, settings))["deleted"] == 0  # type: ignore[arg-type]

    asyncio.run(check())


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def row(start: float, end: float, newest: float | None = None) -> ChunkRow:
    return ChunkRow(
        id=uuid.uuid4(),
        camera=CAMERA,
        name=f"sealed/{CAMERA}/x/{start}.tar",
        window_start=at(start),
        window_end=at(end),
        newest_capture_at=at(newest if newest is not None else end),
        frames=30,
        bytes=1,
        manifest_sha256="0" * 64,
    )


# The four-condition table ---------------------------------------------------------------------


def test_four_condition_table_keeps_the_chunk_if_any_one_condition_is_unmet() -> None:
    for mezzanine, keogram, hourly, preview in itertools.product((True, False), repeat=4):
        facts = Facts(mezzanine=mezzanine, keogram=keogram, hourly=hourly, preview=preview)
        unmet = decide(facts, REQUIRED)
        expected = next(
            (
                name
                for name, ok in zip(
                    ("mezzanine", "keogram", "hourly", "preview"),
                    (mezzanine, keogram, hourly, preview),
                    strict=True,
                )
                if not ok
            ),
            None,
        )
        assert unmet == expected
    # Deleted only when all four hold.
    assert decide(Facts(True, True, True, True), REQUIRED) is None


def test_an_unwired_feature_keeps_every_chunk_unless_declared_vacuous() -> None:
    unwired = Facts(mezzanine=True, keogram=None, hourly=None, preview=True)
    assert decide(unwired, REQUIRED) == "keogram"
    assert decide(unwired, {**REQUIRED, "keogram": Mode.VACUOUS}) == "hourly"
    vacuous = dict.fromkeys(REQUIRED, Mode.VACUOUS)
    assert decide(unwired, vacuous) is None
    # The mezzanine condition can never be waived: no mode for it exists.
    assert decide(Facts(False, True, True, True), vacuous) == "mezzanine"
    with pytest.raises(ValueError):
        CleanupSettings(modes={**REQUIRED, "mezzanine": Mode.VACUOUS})
    # #38's hourly and #37's keogram queries are registered. Both default to required, and a
    # registered condition can no longer be waived.
    from weather.scheduler.cleanup import hourly_finalized, keogram_committed

    assert CONDITION_QUERIES == {"keogram": keogram_committed, "hourly": hourly_finalized}
    with pytest.raises(ValueError, match="wired"):
        Cleanup(
            CAMERA,
            Path("/staging"),
            FakeCatalog(at(0)),
            CleanupSettings(modes={**REQUIRED, "hourly": Mode.VACUOUS}),
            lag=LAG,
            expected=EXPECTED,
        )
    defaults = CleanupSettings.from_environment({})
    assert defaults.enabled is False and dict(defaults.modes) == REQUIRED


def test_mezzanine_release_is_a_slot_key_and_needs_the_whole_read_range_covered() -> None:
    chunk = row(10, 11)
    open_segment = [SegmentSpan(at(0), at(600), at(11), False)]
    assert mezzanine_released(chunk, open_segment, LAG)
    behind = [SegmentSpan(at(0), at(600), at(10.99), False)]
    assert not mezzanine_released(chunk, behind, LAG)
    assert not mezzanine_released(chunk, [SegmentSpan(at(0), at(600), None, False)], LAG)
    # No frozen schedule over the chunk (site Secret missing): a later segment may read it.
    assert not mezzanine_released(chunk, [], LAG)
    # A schedule gap inside the read range keeps it too.
    gap = [SegmentSpan(at(0), at(10.5), None, True), SegmentSpan(at(10.6), at(600), at(20), False)]
    assert not mezzanine_released(chunk, gap, LAG)
    # A superseding segment that ends before the lag tail is not enough on its own.
    short = [SegmentSpan(at(0), chunk.window_end, None, True)]
    assert not mezzanine_released(chunk, short, LAG)


def test_a_dusk_spanning_chunk_is_kept_until_both_segments_release_it() -> None:
    dusk = at(30)
    chunk = row(29.5, 30.5)
    day = SegmentSpan(at(-600), dusk, dusk, True)  # complete daytime mezzanine
    night_new = SegmentSpan(dusk, at(700), None, False)
    night_early = SegmentSpan(dusk, at(700), at(30.2), False)
    night_past = SegmentSpan(dusk, at(700), at(31), False)
    assert not mezzanine_released(chunk, [day, night_new], LAG)
    assert not mezzanine_released(chunk, [day, night_early], LAG)
    assert mezzanine_released(chunk, [day, night_past], LAG)
    # Daytime not yet complete: its release point is before the chunk's end.
    day_open = SegmentSpan(at(-600), dusk, at(29.9), False)
    assert not mezzanine_released(chunk, [day_open, night_past], LAG)
    # A chunk ending exactly at dusk still has frames whose source time is past dusk.
    edge = row(29, 30)
    assert not mezzanine_released(edge, [day, night_new], LAG)
    assert mezzanine_released(edge, [day, night_early], LAG)


def test_preview_window_is_1800_seconds_plus_one_refresh_after_the_newest_capture() -> None:
    chunk = row(0, 1, newest=1.1)
    newest = chunk.newest_capture_at
    assert not preview_passed(chunk, newest + timedelta(seconds=1860), 60)
    assert preview_passed(chunk, newest + timedelta(seconds=1860, microseconds=1), 60)


def test_render_directory_release_rule() -> None:
    now = at(24 * 60)
    seg = uuid.uuid4()

    def state(**kw: object) -> RenderState:
        base = RenderState(seg, True, "published", now - timedelta(hours=1), True, True)
        return replace(base, **kw)  # type: ignore[arg-type]

    assert render_deletable(state(), now)
    # Finalized but the renditions are not committed (and read back): keep the mezzanine.
    assert not render_deletable(state(published=False), now)
    assert render_deletable(state(published=False, state="unavailable"), now)
    # Unfinalized: the pipeline may still render it until LATE_RENDER after its end.
    assert not render_deletable(state(finalized=False, state="unavailable"), now)
    # LATE_RENDER plus a one-hour margin for the pipeline pod's clock.
    almost = now - timedelta(hours=12, minutes=59)
    assert not render_deletable(state(finalized=False, state="unavailable", ends_at=almost), now)
    late = now - timedelta(hours=13, seconds=1)
    # A segment never started (no release point) may go once the pipeline dropped it.
    assert render_deletable(state(finalized=False, state="unavailable", ends_at=late), now)
    # Started but unfinalized (a deadline-missed partial mezzanine, complete or not): its
    # blocks may be the only copy of released input. Kept however late, whatever the state.
    for kept in ("unavailable", "published", "partial", "processing"):
        for current in (True, False):
            assert not render_deletable(
                state(finalized=False, state=kept, ends_at=late - timedelta(days=30),
                      started=True, current=current),
                now,
            )
    assert not render_deletable(state(finalized=False, state="processing", ends_at=late), now)
    assert render_deletable(
        state(finalized=False, state="processing", ends_at=late, current=False), now
    )


# An in-memory catalog -------------------------------------------------------------------------


@dataclass
class Stored:
    row: ChunkRow
    state: str = "present"


class FakeCatalog:
    def __init__(self, now: datetime) -> None:
        self.clock = now
        self.rows: dict[str, Stored] = {}
        self.segments: list[SegmentSpan] = []
        self.keogram: bool | None = True
        self.hourly: bool | None = True
        self.deletions: dict[str, Deletion] = {}
        self.unlinked_names: set[str] = set()
        self.render_states: dict[tuple[date, str, int], RenderState] = {}
        self.busy = False
        # Decisions that are visible, though no standby is known to have them.
        self.unreplicated: set[str] = set()
        self.standby = True
        self.barriers: list[set[uuid.UUID]] = []

    @contextlib.asynccontextmanager
    async def locked(self, camera: str) -> AsyncIterator[bool]:
        yield not self.busy

    async def now(self) -> datetime:
        return self.clock

    async def known(self, names: Sequence[str]) -> set[str]:
        return {n for n in names if n in self.rows}

    async def present(self, camera: str) -> list[ChunkRow]:
        return sorted(
            (s.row for s in self.rows.values() if s.state == "present"),
            key=lambda r: r.window_start,
        )

    async def register(self, rows: Sequence[ChunkRow]) -> list[ChunkRow]:
        added = []
        for r in rows:
            if r.name not in self.rows:
                stored = replace(r, id=uuid.uuid4())
                self.rows[r.name] = Stored(stored)
                added.append(stored)
        return added

    async def missing(self, ids: Sequence[uuid.UUID]) -> None:
        for s in self.rows.values():
            if s.row.id in ids and s.state == "present":
                s.state = "missing"

    async def facts(
        self,
        camera: str,
        chunks: Sequence[ChunkRow],
        now: datetime,
        lag: timedelta,
        refresh_seconds: int,
    ) -> dict[uuid.UUID, Facts]:
        return {
            c.id: Facts(
                mezzanine_released(c, self.segments, lag),
                self.keogram,
                self.hourly,
                preview_passed(c, now, refresh_seconds),
            )
            for c in chunks
            if c.id is not None
        }

    async def pending(self, camera: str) -> list[Deletion]:
        return [d for d in self.deletions.values() if d.name not in self.unlinked_names]

    async def durable(self, ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        self.barriers.append(set(ids))
        if not self.standby:
            raise TimeoutError
        self.unreplicated.clear()
        return {d.id for d in await self.pending(CAMERA) if d.id is not None and d.id in ids}

    def fail_over(self) -> None:
        """The primary is lost, and with it every decision that no standby has."""
        for name in self.unreplicated:
            del self.deletions[name]
            if name in self.rows:
                self.rows[name].state = "present"
        self.unreplicated.clear()
        self.standby = True

    async def decide(self, deletion: Deletion) -> Deletion | None:
        if deletion.name in self.deletions:
            return None
        decided = replace(deletion, id=uuid.uuid4())
        self.deletions[deletion.name] = decided
        if deletion.chunk_id is not None:
            stored = self.rows[deletion.name]
            assert stored.state == "present"
            stored.state = "deleted"
        if not self.standby:
            self.unreplicated.add(deletion.name)
            raise TimeoutError
        return decided

    async def unlinked(self, deletion: Deletion) -> None:
        self.unlinked_names.add(deletion.name)

    async def renders(
        self, camera: str, keys: Sequence[tuple[date, str, int]]
    ) -> dict[tuple[date, str, int], RenderState]:
        return {k: self.render_states[k] for k in keys if k in self.render_states}

    async def oldest_unfinalized(self, camera: str, now: datetime) -> float:
        return self.unfinalized_age

    unfinalized_age = 0.0


def frames(start: datetime, seconds: range) -> list[synthetic.Frame]:
    return [
        synthetic.Frame(int(start.timestamp() + s) * NS, synthetic.solid(W, H, s % 200))
        for s in seconds
    ]


def corpus(staging: Path) -> list[Path]:
    """Ten one-minute chunks from T0 at 0.5 Hz."""
    return synthetic.write_chunks(
        staging,
        CAMERA,
        frames(T0, range(0, 600, 2)),
        geometry=(W, H),
        cadence_ms=2000,
    )


def make(
    staging: Path, catalog: FakeCatalog, *, enabled: bool = True, **kw: object
) -> Cleanup:
    expected = kw.pop("expected", EXPECTED)
    settings = CleanupSettings(enabled=enabled, **kw)  # type: ignore[arg-type]
    return Cleanup(CAMERA, staging, catalog, settings, lag=LAG, expected=expected)  # type: ignore[arg-type]


def run(coroutine: object) -> dict[str, int]:
    return asyncio.run(coroutine)  # type: ignore[arg-type]


def sealed(staging: Path) -> set[str]:
    return {p.name for p in (staging / "sealed" / CAMERA).rglob("*.tar")}


# The pass -------------------------------------------------------------------------------------


def test_chunk_identity_reads_the_manifest_and_binds_the_window(tmp_path: Path) -> None:
    [first, *_] = corpus(tmp_path)
    name = str(first.relative_to(tmp_path))
    identity = chunk_identity(tmp_path, name, CAMERA)
    assert identity.window_start == T0 and identity.window_end == at(1)
    assert identity.frames == 30 and identity.bytes == first.stat().st_size
    # The last capture (58.15 s) precedes the window end, which bounds it from below.
    assert identity.newest_capture_at == identity.window_end
    with pytest.raises(ValueError):
        chunk_identity(tmp_path, name, "skycam_west")


def test_numeric_geometry_keeps_the_chunk_and_later_work(tmp_path: Path) -> None:
    first, *later = corpus(tmp_path)
    # Keep the TAR member length unchanged while damaging just the settings.
    geometry = f'"geometry":[{W},{H}]'.encode()
    damaged = first.read_bytes().replace(geometry, b'"geometry":1'.ljust(len(geometry)), 1)
    assert damaged != first.read_bytes()
    first.write_bytes(damaged)
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    for expected in (len(later), 0):
        report = run(make(tmp_path, catalog).run())
        assert report["unindexed"] == 1
        assert report.get("deleted_chunk", 0) == expected
        assert sealed(tmp_path) == {first.name}
        assert first.read_bytes() == damaged


def test_dry_run_inventories_and_evaluates_but_deletes_nothing(tmp_path: Path) -> None:
    paths = corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    before = sealed(tmp_path)
    report = run(make(tmp_path, catalog, enabled=False).run())
    assert report["inventoried"] == len(paths) and report["eligible"] == len(paths)
    assert "deleted_chunk" not in report and sealed(tmp_path) == before
    assert not catalog.deletions
    # An enabled cleanup still honours an explicit dry run.
    report = run(make(tmp_path, catalog).run(dry_run=True))
    assert sealed(tmp_path) == before and not catalog.deletions


def test_eligible_chunks_are_deleted_with_an_audit_row_and_metadata_kept(tmp_path: Path) -> None:
    paths = corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    # The segment has released only the first five minutes.
    catalog.segments = [SegmentSpan(at(-60), at(600), at(5), False)]
    report = run(make(tmp_path, catalog).run())
    assert report["deleted_chunk"] == 5 and report["pinned_mezzanine"] == 5
    assert sealed(tmp_path) == {p.name for p in paths[5:]}
    for path in paths[:5]:
        name = str(path.relative_to(tmp_path))
        decision = catalog.deletions[name]
        assert decision.kind == "chunk"
        assert decision.sha256 == catalog.rows[name].row.manifest_sha256
        assert catalog.rows[name].state == "deleted" and name in catalog.unlinked_names
    # A second pass is a no-op.
    again = run(make(tmp_path, catalog).run())
    assert "deleted_chunk" not in again and again["inventoried"] == 0


@pytest.mark.parametrize("unmet", ["keogram", "hourly", "preview"])
def test_each_later_condition_alone_keeps_every_chunk(tmp_path: Path, unmet: str) -> None:
    corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60) if unmet != "preview" else at(20))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    if unmet == "keogram":
        catalog.keogram = False
    if unmet == "hourly":
        catalog.hourly = None  # #38 not wired yet
    before = sealed(tmp_path)
    report = run(make(tmp_path, catalog).run())
    assert report[f"pinned_{unmet}"] == 10 and sealed(tmp_path) == before


def test_files_without_a_catalog_row_are_never_touched(tmp_path: Path) -> None:
    corpus(tmp_path)
    hour = tmp_path / "sealed" / CAMERA / "2026-10-23T15Z"
    (hour / "garbage.tar").write_bytes(b"not a tar")
    (hour / "notes.txt").write_text("operator")
    (tmp_path / "sealed" / CAMERA / "lost+found").mkdir()
    # A well-formed chunk of another camera filed under this one.
    synthetic.write_chunks(
        tmp_path / "other", "skycam_west", frames(T0, range(0, 60, 2)), geometry=(W, H),
        cadence_ms=2000,
    )
    [foreign] = (tmp_path / "other").rglob("*.tar")
    os.rename(foreign, hour / "foreign.tar")
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    report = run(make(tmp_path, catalog).run())
    assert report["deleted_chunk"] == 10 and report["unindexed"] == 4
    assert {p.name for p in hour.iterdir()} == {"garbage.tar", "notes.txt", "foreign.tar"}


def test_a_crash_between_decision_and_unlink_reruns_cleanly(tmp_path: Path) -> None:
    paths = corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    calls = 0

    def crashing(staging: Path, deletion: Deletion) -> bool:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("share went away mid-pass")
        return remove(staging, deletion)

    with pytest.raises(OSError):
        run(Cleanup(CAMERA, tmp_path, catalog, CleanupSettings(enabled=True), lag=LAG,
                    expected=EXPECTED, remover=crashing).run())
    # Two unlinked, the third decided but not unlinked.
    assert len(catalog.deletions) == 3 and len(catalog.unlinked_names) == 2
    # An operator (or a hard kill) already removed the decided file: still a no-op.
    pending = next(n for n in catalog.deletions if n not in catalog.unlinked_names)
    (tmp_path / pending).unlink()
    report = run(make(tmp_path, catalog).run())
    assert report["resumed"] == 1 and sealed(tmp_path) == set()
    assert len(catalog.deletions) == len(paths) == len(catalog.unlinked_names)
    # Removing an already-gone target directly is a no-op too.
    assert remove(tmp_path, catalog.deletions[pending])


def test_a_chunk_whose_content_changed_is_never_deleted(tmp_path: Path) -> None:
    paths = corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, False)]
    run(make(tmp_path, catalog).run())  # inventory only: nothing released yet
    assert sealed(tmp_path) == {p.name for p in paths}
    # Rewrite one chunk with other frames under the same name.
    target = paths[0]
    synthetic.write_chunks(
        tmp_path / "other", CAMERA, frames(T0, range(0, 60, 2))[:5], geometry=(W, H),
        cadence_ms=2000,
    )
    [replacement] = (tmp_path / "other").rglob("*.tar")
    os.replace(replacement, target)
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    report = run(make(tmp_path, catalog).run())
    assert report["identity_mismatch"] == 1 and target.exists()
    assert report["deleted_chunk"] == len(paths) - 1


def test_a_vanished_chunk_is_marked_missing_and_its_row_kept(tmp_path: Path) -> None:
    paths = corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    run(make(tmp_path, catalog, enabled=False).run())
    paths[0].unlink()
    report = run(make(tmp_path, catalog, enabled=False).run())
    assert report["missing"] == 1
    assert catalog.rows[str(paths[0].relative_to(tmp_path))].state == "missing"
    # A root that is suddenly empty or unmounted marks nothing missing: only rows whose own
    # hour directory was listed can be.
    import shutil

    shutil.rmtree(tmp_path / "sealed")
    report = run(make(tmp_path, catalog, enabled=False).run())
    assert report["missing"] == 0 and report["unlisted"] == len(paths) - 1
    assert sum(s.state == "present" for s in catalog.rows.values()) == len(paths) - 1


def test_other_incarnations_stale_tmp_files_go_and_the_live_one_stays(tmp_path: Path) -> None:
    now = at(24 * 60)
    tmp = tmp_path / "tmp" / CAMERA
    tmp.mkdir(parents=True)
    old_start = int((now - timedelta(hours=8)).timestamp()) * NS
    stale = tmp / f"{old_start}_{old_start + 60 * NS}__deadpod-abc-3.tar"
    stale.write_bytes(b"x" * 100)
    old = (now - timedelta(hours=7)).timestamp()
    os.utime(stale, (old, old))
    live_start = int((now - timedelta(seconds=30)).timestamp()) * NS
    live = tmp / f"{live_start}_{live_start + 60 * NS}__livepod-def-9.tar"
    live.write_bytes(b"y")
    # An old name but a fresh mtime (a writer still appending) is left alone as well.
    busy = tmp / f"{old_start}_{old_start + 60 * NS}__busypod-ghi-1.tar"
    busy.write_bytes(b"z")
    stray = tmp / "unrelated.tar"
    stray.write_bytes(b"?")
    os.utime(stray, (old, old))
    catalog = FakeCatalog(now)
    report = run(make(tmp_path, catalog, enabled=False).run())
    assert report["tmp_stale"] == 1 and stale.exists()
    report = run(make(tmp_path, catalog).run())
    assert report["deleted_tmp"] == 1 and not stale.exists()
    assert live.exists() and busy.exists() and stray.exists()
    decision = catalog.deletions[f"tmp/{CAMERA}/{stale.name}"]
    assert decision.kind == "tmp" and decision.bytes == 100


def test_render_directories_go_only_after_publish_readback(tmp_path: Path) -> None:
    now = at(24 * 60)
    root = tmp_path / "render" / CAMERA
    names = {
        "published": "2026-10-22_daytime_r1-v1",
        "unpublished": "2026-10-22_overnight_r1-v1",
        "unknown": "2026-10-21_daytime_r1-v1",
        "odd": "scratch",
    }
    for name in names.values():
        (root / name / "blocks").mkdir(parents=True)
        (root / name / "blocks" / "00000.mkv").write_bytes(b"m" * 10)
    catalog = FakeCatalog(now)
    published = RenderState(uuid.uuid4(), True, "published", now - timedelta(hours=3), True, True)
    catalog.render_states = {
        (date(2026, 10, 22), "daytime", 1): published,
        # Finalized as published, but no committed publication with all renditions yet.
        (date(2026, 10, 22), "overnight", 1): replace(published, published=False),
    }
    report = run(make(tmp_path, catalog).run())
    assert report["deleted_render"] == 1
    assert {p.name for p in root.iterdir()} == {names["unpublished"], names["unknown"], "scratch"}
    assert catalog.deletions[f"render/{CAMERA}/{names['published']}"].segment_id == (
        published.segment_id
    )


def test_a_held_lock_skips_the_pass(tmp_path: Path) -> None:
    corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    catalog.busy = True
    assert run(make(tmp_path, catalog).run()) == {"skipped_locked": 1}
    assert not catalog.rows


# Watermarks -----------------------------------------------------------------------------------


@dataclass
class FakeStat:
    f_blocks: int
    f_bavail: int


class FakeShare:
    def __init__(self) -> None:
        self.used = 0.0
        self.error = False

    def __call__(self, path: Path) -> FakeStat:
        if self.error:
            raise OSError("ESTALE")
        return FakeStat(1000, round(1000 * (1 - self.used)))


def test_watermarks_70_85_90_with_resume_below_75(tmp_path: Path) -> None:
    share = FakeShare()
    pressure = Pressure(CAMERA, tmp_path, statvfs=share)
    trace = []
    for used in (0.5, 0.70, 0.84, 0.85, 0.89, 0.90, 0.80, 0.76, 0.75, 0.74, 0.71, 0.69):
        share.used = used
        trace.append(pressure.update())
    N, A, U, S = Level.NORMAL, Level.ALERT, Level.URGENT, Level.STOP
    assert trace == [N, A, A, U, U, S, S, S, S, A, A, N]
    assert not Pressure(CAMERA, tmp_path, statvfs=share).urgent
    # Below 75% but the failed dependency (cleanup) is still unhealthy: hold.
    share.used = 0.86
    pressure.update()
    share.used = 0.60
    assert pressure.update(dependency_healthy=False) is U
    assert not pressure.optional_allowed()
    assert pressure.update(dependency_healthy=True) is N and pressure.optional_allowed()
    # A failed statvfs never relaxes the level.
    share.used = 0.95
    pressure.update()
    share.error = True
    with pytest.raises(OSError):
        pressure.update()
    assert pressure.level is S
    with pytest.raises(ValueError):
        Watermarks(alert=0.8, resume=0.75)



async def tick(housekeeping: Housekeeping, monotonic: float) -> None:
    """#146: a due pass runs in the background; tests wait for it."""
    await housekeeping.tick(monotonic)
    await housekeeping.wait()

def test_pressure_never_deletes_pinned_input_and_runs_cleanup_every_loop(
    tmp_path: Path,
) -> None:
    paths = corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), at(3), False)]
    share = FakeShare()
    share.used = 0.97
    pressure = Pressure(CAMERA, tmp_path, statvfs=share)
    cleanup = make(tmp_path, catalog, interval_seconds=300)
    housekeeping = Housekeeping(cleanup, pressure)

    async def loops() -> None:
        await tick(housekeeping, 0.0)
        # Urgent pressure: a loop 10 s later does not clean again (at most once a minute),
        # one 60 s later does, inside the normal interval.
        catalog.segments = [SegmentSpan(at(-60), at(600), at(4), False)]
        await tick(housekeeping, 10.0)
        assert sealed(tmp_path) == {p.name for p in paths[3:]}
        await tick(housekeeping, 60.0)

    asyncio.run(loops())
    assert pressure.level is Level.STOP
    # Exactly the released chunks went; every pinned one is still there.
    assert sealed(tmp_path) == {p.name for p in paths[4:]}
    # Normal pressure waits for the interval.
    share.used = 0.10
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    asyncio.run(tick(housekeeping, 20.0))
    assert pressure.level is Level.NORMAL and len(sealed(tmp_path)) == 6
    asyncio.run(tick(housekeeping, 360.0))
    assert sealed(tmp_path) == set()


def test_housekeeping_survives_a_failing_share(tmp_path: Path) -> None:
    share = FakeShare()
    share.error = True
    catalog = FakeCatalog(at(0))
    cleanup = make(tmp_path, catalog)

    def broken(*_: object) -> tuple[list[str], int]:
        raise OSError("EIO")

    housekeeping = Housekeeping(cleanup, Pressure(CAMERA, tmp_path, statvfs=share))
    original = cleanup_module.scan_sealed
    cleanup_module.scan_sealed = broken  # type: ignore[assignment]
    try:
        asyncio.run(tick(housekeeping, 0.0))
    finally:
        cleanup_module.scan_sealed = original
    assert cleanup.healthy is False


def test_statvfs_failures_are_logged_with_their_errno_once_per_interval(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#19: statvfs failures were counted but never logged, so Loki could not say whether
    they were the 30 s timeout or an OSError. One warning per camera per 5 minutes names the
    exception type and errno, never the staging path."""
    staging = tmp_path / "staging-share"

    def stale(path: Path) -> FakeStat:
        raise OSError(errno.ETIMEDOUT, "Connection timed out", str(path))

    now = [1000.0]
    housekeeping = Housekeeping(
        make(tmp_path, FakeCatalog(at(0))), Pressure(CAMERA, staging, statvfs=stale)
    )
    housekeeping.clock = lambda: now[0]
    failures = cleanup_module.FAILURES.labels(CAMERA, "statvfs")
    before = failures._value.get()
    caplog.set_level(logging.WARNING, logger="weather.cleanup")

    def lines() -> list[dict[str, Any]]:
        return [
            r.fields  # type: ignore[attr-defined]
            for r in caplog.records
            if getattr(r, "fields", {}).get("event") == "staging_statvfs_failed"
        ]

    asyncio.run(housekeeping._level())
    now[0] += 10
    asyncio.run(housekeeping._level())
    assert failures._value.get() == before + 2  # every failure still counts
    assert lines() == [
        {
            "event": "staging_statvfs_failed",
            "camera": CAMERA,
            "error": "TimeoutError",  # OSError(ETIMEDOUT) is built as its subclass
            "errno": "ETIMEDOUT",
        }
    ]
    assert str(staging) not in caplog.text
    # The 30 s wait_for timeout: a TimeoutError without an errno, logged after the interval.
    now[0] += cleanup_module.STATVFS_LOG_INTERVAL
    housekeeping._log_statvfs_failure(TimeoutError())
    assert lines()[-1] == {
        "event": "staging_statvfs_failed",
        "camera": CAMERA,
        "error": "TimeoutError",
        "errno": None,
    }
    assert len(lines()) == 2


def test_cleanup_keeps_running_while_a_finalize_holds_the_render_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2026-11-05: a daytime finalize held the render loop for 57-80 minutes and, ticked from
    that loop, no cleanup pass ran meanwhile (WeatherStagingCleanupStale). Housekeeping now
    ticks on its own loop, so passes continue while a render step is busy."""
    corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    cleanup = make(tmp_path, catalog, interval_seconds=300)
    housekeeping = Housekeeping(cleanup, Pressure(CAMERA, tmp_path, statvfs=FakeShare()))
    passes: list[float] = []
    original = cleanup.run

    second_pass = threading.Event()

    async def counted(**kwargs: Any) -> dict[str, int]:
        passes.append(time.monotonic())
        if len(passes) >= 2:
            second_pass.set()
        return await original(**kwargs)

    monkeypatch.setattr(cleanup, "run", counted)
    ticks = iter(range(0, 10**9, 400))  # every tick is a full interval after the last

    async def scenario() -> None:
        stop = asyncio.Event()

        async def render_loop() -> None:
            # One long step: the encode runs in a thread and the loop awaits it. The step
            # lasts until housekeeping has run twice (capped), not a fixed wall-clock time,
            # so a contended CI runner cannot end the step before the second pass.
            await asyncio.to_thread(second_pass.wait, 30)
            stop.set()

        await asyncio.gather(
            render_loop(), housekeeping.run(stop, 0.01, clock=lambda: float(next(ticks)))
        )

    asyncio.run(scenario())
    assert len(passes) >= 2
    assert sealed(tmp_path) == set()


# GC grace guard -------------------------------------------------------------------------------


def test_gc_refuses_without_recovery_windows_or_with_short_grace() -> None:
    for settings, reason in (
        (LifecycleSettings(b2_version_retention_days=40), "pitr_window_missing"),
        (LifecycleSettings(pitr_window_days=30), "b2_version_retention_missing"),
        (
            LifecycleSettings(pitr_window_days=30, b2_version_retention_days=84),
            "grace_too_short",
        ),
        (
            LifecycleSettings(grace_days=36, pitr_window_days=30, b2_version_retention_days=1),
            "grace_too_short",
        ),
    ):
        with pytest.raises(GcRefused) as refused:
            check_grace(settings)
        assert refused.value.reason == reason
    check_grace(LifecycleSettings(pitr_window_days=30, b2_version_retention_days=83))
    check_grace(LifecycleSettings(pitr_window_days=30, b2_version_retention_days=40))
    defaults = LifecycleSettings.from_environment({})
    assert (defaults.gc_enabled, defaults.retention_enabled, defaults.hourly_deletion_enabled) == (
        False,
        False,
        False,
    )
    assert defaults.grace_days == 90 and defaults.pitr_window_days is None
    with pytest.raises(ValueError):
        LifecycleSettings.from_environment({"WEATHER_GC_ENABLED": "maybe"})


def test_rendering_continues_at_the_collector_stop_and_pauses_only_at_97_percent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The share can never fill: the collectors stop payloads at 90 % on their own, and the
    pipeline keeps rendering there (rendering is what releases input) but adds no mezzanine
    block past 97 %, whatever the cleanup conditions. It resumes below 97 %."""
    from weather.pipeline import metrics as pipeline_metrics
    from weather.pipeline import schedule
    from weather.pipeline.intake import Expected
    from weather.pipeline.recipe import Recipe
    from weather.pipeline.render import SegmentJob, SegmentRenderer
    from weather.pipeline.worker import PipelineConfig, Worker

    job = SegmentJob(CAMERA, date(2026, 10, 23), "daytime", 1, T0, at(60), 120)
    row = schedule.SegmentRow(id=uuid.uuid4(), state="processing", job=job)

    async def active(*_: object) -> list[schedule.SegmentRow]:
        return [row]

    advanced: list[object] = []

    def advance(self: SegmentRenderer, now: object, *, limit: int | None = None) -> int:
        advanced.append(now)
        return 0

    monkeypatch.setattr(schedule, "active", active)
    monkeypatch.setattr(SegmentRenderer, "advance", advance)
    share = FakeShare()
    pressure = Pressure(CAMERA, tmp_path, statvfs=share)
    catalog = FakeCatalog(at(24 * 60))  # keogram/hourly unwired: nothing is ever released
    catalog.keogram = catalog.hourly = None
    housekeeping = Housekeeping(make(tmp_path, catalog), pressure)
    config = PipelineConfig(
        camera=CAMERA, staging=tmp_path, expected=Expected(CAMERA, 2000, 0, W, H), recipe=Recipe()
    )
    worker = Worker(config, None, None, None, housekeeping=housekeeping)  # type: ignore[arg-type]
    paused = pipeline_metrics.PRESSURE_PAUSED.labels(CAMERA)._value.get()

    def loop(used: float) -> None:
        share.used = used

        async def once() -> None:
            await tick(housekeeping, 0.0)
            await worker.step(at(30))

        asyncio.run(once())

    loop(0.93)
    assert pressure.level is Level.STOP and len(advanced) == 1
    loop(0.98)
    assert len(advanced) == 1 and not worker.backoff
    assert pipeline_metrics.PRESSURE_PAUSED.labels(CAMERA)._value.get() == paused + 1
    loop(0.96)
    assert len(advanced) == 2


def test_a_registered_query_can_no_longer_be_waived(monkeypatch: pytest.MonkeyPatch) -> None:
    async def keogram_committed(*_: object) -> set[uuid.UUID]:
        return set()

    monkeypatch.setitem(CONDITION_QUERIES, "keogram", keogram_committed)
    waived = {**REQUIRED, "keogram": Mode.VACUOUS}
    with pytest.raises(ValueError, match="wired"):
        Cleanup(
            CAMERA,
            Path("/staging"),
            FakeCatalog(at(0)),
            CleanupSettings(modes=waived),
            lag=LAG,
            expected=EXPECTED,
        )
    # Even if a vacuous mode slips through, a wired answer is always evaluated.
    assert decide(Facts(True, False, True, True), waived) == "keogram"
    assert decide(Facts(True, None, True, True), waived) is None


def test_chunks_captured_with_other_settings_are_never_released(tmp_path: Path) -> None:
    """A capture.json cadence or geometry mismatch makes every frame a `settings` reject; the
    slates the renderer writes must not release the input."""
    corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    before = sealed(tmp_path)
    for expected in ((1000, 0, W, H), (2000, 333, W, H), (2000, 0, W * 2, H)):
        report = run(make(tmp_path, catalog, expected=expected).run())
        assert report["pinned_config"] == 10 and sealed(tmp_path) == before
    assert run(make(tmp_path, catalog).run())["deleted_chunk"] == 10


def test_deletion_targets_from_the_database_are_revalidated(tmp_path: Path) -> None:
    [chunk, *_] = corpus(tmp_path)
    name = str(chunk.relative_to(tmp_path))
    from weather.scheduler.cleanup import UnsafeTarget

    bad = [
        Deletion(kind="render", camera=CAMERA, name=f"sealed/{CAMERA}", bytes=0, reason="x"),
        Deletion(kind="tmp", camera=CAMERA, name=name, bytes=0, reason="x"),
        Deletion(kind="render", camera=CAMERA, name="render/skycam_west/2026-10-22_daytime_r1-v1",
                 bytes=0, reason="x"),
        Deletion(kind="chunk", camera=CAMERA, name="sealed/skycam_east/../../etc/x.tar",
                 bytes=0, reason="x", sha256="0" * 64),
    ]
    for deletion in bad:
        with pytest.raises(UnsafeTarget):
            remove(tmp_path, deletion)
    # A symlinked camera render directory pointing at sealed input is refused too.
    (tmp_path / "render").mkdir()
    os.symlink(tmp_path / "sealed" / CAMERA, tmp_path / "render" / CAMERA)
    hour = chunk.parent.name
    (tmp_path / "sealed" / CAMERA / "2026-10-22_daytime_r1-v1").mkdir()
    linked = Deletion(
        kind="render", camera=CAMERA, name=f"render/{CAMERA}/2026-10-22_daytime_r1-v1",
        bytes=0, reason="x", segment_id=uuid.uuid4(),
    )
    with pytest.raises(UnsafeTarget):
        remove(tmp_path, linked)
    assert (tmp_path / "sealed" / CAMERA / hour).is_dir() and chunk.exists()
    # In a pass, an unsafe pending row is refused and counted, and the pass carries on.
    catalog = FakeCatalog(at(24 * 60))
    catalog.deletions[linked.name] = replace(linked, id=uuid.uuid4())
    report = run(make(tmp_path, catalog).run())
    assert report["unsafe_target"] == 1 and chunk.exists()


def test_renderer_refuses_to_resume_below_the_durable_release_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart that cannot see its durable blocks (lost, or a failed listing) must not
    resume at frame 0 over input cleanup may already have deleted."""
    from weather.pipeline import metrics as pipeline_metrics
    from weather.pipeline import schedule
    from weather.pipeline.intake import Expected
    from weather.pipeline.recipe import Recipe
    from weather.pipeline.render import SegmentJob, SegmentRenderer
    from weather.pipeline.worker import PipelineConfig, ReleaseAhead, Worker

    job = SegmentJob(CAMERA, date(2026, 10, 23), "daytime", 1, T0, at(60), 120)
    config = PipelineConfig(
        camera=CAMERA, staging=tmp_path, expected=Expected(CAMERA, 2000, 0, W, H), recipe=Recipe()
    )
    worker = Worker(config, None, None, None)  # type: ignore[arg-type]
    incidents = pipeline_metrics.RELEASE_INCIDENTS.labels(CAMERA)._value.get()
    ahead = schedule.SegmentRow(
        id=uuid.uuid4(), state="processing", job=job, mezzanine_through=at(10),
        mezzanine_recipe=Recipe().id,
    )
    with pytest.raises(ReleaseAhead):
        worker.renderer(ahead)
    assert ahead.id not in worker.renderers
    assert pipeline_metrics.RELEASE_INCIDENTS.labels(CAMERA)._value.get() == incidents + 1
    # Another recipe's release point is refused as well.
    other = replace(ahead, id=uuid.uuid4(), mezzanine_recipe="t360")
    with pytest.raises(ReleaseAhead):
        worker.renderer(other)
    # No release point yet: renders normally.
    fresh = replace(ahead, id=uuid.uuid4(), mezzanine_through=None, mezzanine_recipe=None)
    assert worker.renderer(fresh).rendered == 0
    # A failing listing raises instead of reading as "no blocks".
    real = os.scandir

    def failing(path: object) -> object:
        if str(path).endswith("blocks"):
            raise OSError("ESTALE")
        return real(path)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "scandir", failing)
    with pytest.raises(OSError):
        SegmentRenderer(
            job, staging=tmp_path, expected=config.expected, recipe=Recipe(),
            index=worker.index,
        )


def test_empty_hour_directories_go_only_when_old_by_name_and_mtime(tmp_path: Path) -> None:
    from weather.scheduler.cleanup import remove_empty_hours

    root = tmp_path / "sealed" / CAMERA
    old, fresh = root / "2026-10-20T03Z", root / "2026-10-20T04Z"
    old.mkdir(parents=True)
    fresh.mkdir()
    stamp = datetime(2026, 10, 20, 6, tzinfo=UTC).timestamp()
    os.utime(old, (stamp, stamp))
    remove_empty_hours(tmp_path, CAMERA, datetime(2026, 10, 21, tzinfo=UTC))
    assert not old.exists() and fresh.exists()


def test_reconcile_refuses_a_missing_bucket_before_reading_the_catalog() -> None:
    from weather.scheduler.lifecycle import ReconcileAborted, reconcile_objects

    class Gone:
        bucket = "weather-media"

        async def bucket_exists(self) -> bool:
            return False

    with pytest.raises(ReconcileAborted) as aborted:
        asyncio.run(reconcile_objects(None, Gone()))  # type: ignore[arg-type]
    assert aborted.value.reason == "bucket_missing"


def test_hour_slots_cover_every_hour_a_chunks_frames_can_be_selected_for() -> None:
    from weather.scheduler.cleanup import hour_slots

    hour = datetime(2026, 10, 23, 15, tzinfo=UTC)
    inside = replace(row(0, 1), window_start=hour + timedelta(minutes=20),
                     window_end=hour + timedelta(minutes=21))
    assert hour_slots(inside, LAG) == [hour]
    # Slots just before the hour can carry frames captured after it: both hours count.
    edge = replace(row(0, 1), window_start=hour + timedelta(minutes=59),
                   window_end=hour + timedelta(hours=1))
    assert hour_slots(edge, LAG) == [hour, hour + timedelta(hours=1)]
    assert hour_slots(edge, timedelta(0)) == [hour]


def test_a_finalized_segment_reads_nothing_more_and_releases_its_chunks() -> None:
    """`weather pipeline abandon` (or any finalized result) ends a segment's reads, so its
    partial release point no longer pins input."""
    chunk = row(10, 11)
    partial = SegmentSpan(at(0), at(600), at(5), False)
    assert not mezzanine_released(chunk, [partial], LAG)
    assert mezzanine_released(chunk, [replace(partial, finalized=True)], LAG)


def test_stuck_unfinalized_segments_are_visible(tmp_path: Path) -> None:
    from weather.scheduler.cleanup import OLDEST_UNFINALIZED, UNFINALIZED_BYTES

    root = tmp_path / "render" / CAMERA / "2026-10-22_daytime_r1-v1" / "blocks"
    root.mkdir(parents=True)
    (root / "00000.mkv").write_bytes(b"m" * 100)
    catalog = FakeCatalog(at(24 * 60))
    catalog.unfinalized_age = 7200.0
    catalog.render_states = {
        (date(2026, 10, 22), "daytime", 1): RenderState(
            uuid.uuid4(), False, "unavailable", at(0), False, False, started=True
        )
    }
    report = run(make(tmp_path, catalog).run())
    assert "render_eligible" not in report and root.exists()
    assert UNFINALIZED_BYTES.labels(CAMERA)._value.get() == 100
    assert OLDEST_UNFINALIZED.labels(CAMERA)._value.get() == 7200.0


def test_rendering_yields_after_its_budget_and_backoff_rows_leave_the_prune_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weather.pipeline import schedule
    from weather.pipeline import worker as worker_module
    from weather.pipeline.intake import Expected
    from weather.pipeline.recipe import Recipe
    from weather.pipeline.render import SegmentJob, SegmentRenderer
    from weather.pipeline.worker import PipelineConfig, Worker

    stuck = schedule.SegmentRow(
        id=uuid.uuid4(),
        state="unavailable",
        job=SegmentJob(CAMERA, date(2026, 10, 20), "daytime", 1, at(-3000), at(-2400), 120),
    )
    live = schedule.SegmentRow(
        id=uuid.uuid4(),
        state="processing",
        job=SegmentJob(CAMERA, date(2026, 10, 23), "daytime", 1, T0, at(60), 120),
    )

    async def active(*_: object) -> list[schedule.SegmentRow]:
        return [stuck, live]

    blocks: list[object] = []

    def advance(self: SegmentRenderer, now: object, *, limit: int | None = None) -> int:
        assert limit == 1
        blocks.append(now)
        return 1

    floors: list[object] = []
    monkeypatch.setattr(schedule, "active", active)
    monkeypatch.setattr(SegmentRenderer, "advance", advance)
    monkeypatch.setattr(SegmentRenderer, "released_through", lambda self: None)
    monkeypatch.setattr(worker_module, "RENDER_BUDGET_SECONDS", 0)
    config = PipelineConfig(
        camera=CAMERA, staging=tmp_path, expected=Expected(CAMERA, 2000, 0, W, H), recipe=Recipe()
    )
    worker = Worker(config, None, None, None)  # type: ignore[arg-type]
    monkeypatch.setattr(worker.index, "prune", floors.append)
    now = at(30)
    worker.backoff[stuck.id] = (3, now + timedelta(minutes=10))
    asyncio.run(worker.step(now))
    # One block, then the budget ends the segment's turn and the loop restarts at once.
    assert len(blocks) == 1 and worker.catching_up
    # The stuck segment in backoff does not hold the index back to its start.
    from weather.timemodel._instant import epoch_seconds

    assert floors == [epoch_seconds(live.job.starts_at) - 3600]


def test_chunks_parsed_again_after_a_prune_are_marked_readded(tmp_path: Path) -> None:
    """A segment back from backoff re-reads chunks the index pruned; they are not late."""
    from fractions import Fraction

    from weather.pipeline.intake import ChunkIndex, Expected

    corpus(tmp_path)
    index = ChunkIndex(tmp_path, Expected(CAMERA, 2000, 0, W, H))
    start, end = Fraction(int(T0.timestamp())), Fraction(int(at(10).timestamp()))
    first = index.refresh(start, end)
    assert first and not any(c.readded for c in first)
    index.prune(end + 1)
    assert not index.chunks
    again = index.refresh(start, end)
    assert len(again) == len(first) and all(c.readded for c in again)
    assert not index.forgotten


def test_only_reasons_that_prove_no_input_finalize_an_hour() -> None:
    # `no_segment` is the backlog's terminal record for an hour no frozen segment covers; an
    # outage (`selection_expired`) or a withdrawal never releases the hour's raw chunks.
    assert set(cleanup_module.NO_INPUT) == {"no_capture", "no_eligible_capture", "no_segment"}
    assert not {"selection_expired", "withdrawn"} & set(cleanup_module.NO_INPUT)


# Abandoned render directories and orphan files -------------------------------------------------


def aged(path: Path, when: datetime) -> None:
    """Set the mtime of `path` and everything under it (deepest first) to `when`."""
    stamp = when.timestamp()
    for root, dirs, files in os.walk(path, topdown=False):
        for name in (*files, *dirs):
            os.utime(os.path.join(root, name), (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp))


def test_abandoned_render_rule_never_names_a_directory_the_pipeline_can_still_open() -> None:
    from weather.scheduler.cleanup import abandoned, render_live

    now = at(24 * 60)
    late = now - timedelta(days=30)

    def state(**kw: object) -> RenderState:
        base = RenderState(uuid.uuid4(), True, "processing", late, False, False, True, "v1")
        return replace(base, **kw)  # type: ignore[arg-type]

    # A current started segment stays selected until it finalizes, however late: never.
    for kept in ("scheduled", "processing", "unavailable", "published", "partial"):
        assert render_live(state(state=kept), "v1", now)
        assert abandoned(state(state=kept), "v1", now) is None
    # Scheduled or processing is selected whether or not it finalized or started.
    assert abandoned(state(state="scheduled", finalized=True, started=False), "v1", now) is None
    # Not started and within LATE_RENDER plus the clock margin of its end: still selectable.
    recent = state(
        state="unavailable",
        started=False,
        recipe=None,
        ends_at=now - timedelta(hours=12, minutes=59),
    )
    assert abandoned(recent, "v1", now) is None
    # No release point yet: any recipe directory may be the one it resumes.
    assert abandoned(state(recipe=None), "other", now) is None
    # Never selected again.
    assert abandoned(None, "v1", now) == "no_segment"
    # Supersession stops scheduling, but never releases the only copy of input frames.
    assert abandoned(state(current=False), "v1", now) is None
    assert abandoned(state(current=False, recipe=None), "v1", now) is None
    assert abandoned(state(current=False), "v0", now) == "superseded"
    assert abandoned(state(), "v0", now) == "other_recipe"
    withdrawn = state(state="published", finalized=True, published=False)
    assert abandoned(withdrawn, "v1", now) == "unpublished"
    # What the release rule already deletes is not abandoned.
    assert abandoned(replace(withdrawn, published=True), "v1", now) is None
    assert abandoned(state(state="unavailable", finalized=True), "v1", now) is None


def test_stale_settings_default_to_dry_run_and_never_shorten_the_abandoned_age() -> None:
    defaults = CleanupSettings.from_environment({})
    assert defaults.stale_enabled is False
    assert (defaults.abandoned_idle_hours, defaults.abandoned_grace_hours) == (13, 24)
    assert (defaults.orphan_days, defaults.stale_max_per_pass) == (2, 20)
    with pytest.raises(ValueError):
        CleanupSettings(abandoned_idle_hours=12)
    with pytest.raises(ValueError):
        CleanupSettings(orphan_days=0)
    with pytest.raises(ValueError):
        CleanupSettings.from_environment({"WEATHER_CLEANUP_STALE_MAX_PER_PASS": "0"})


def render_tree(root: Path, name: str, when: datetime, size: int = 10) -> Path:
    directory = root / name
    (directory / "blocks").mkdir(parents=True)
    (directory / "blocks" / "00000.mkv").write_bytes(b"m" * size)
    aged(directory, when)
    return directory


def test_abandoned_render_directories_go_only_after_idle_and_grace(tmp_path: Path) -> None:
    from weather.scheduler.cleanup import ABANDONED_BYTES, ABANDONED_DIRS

    now = at(60 * 24 * 10)
    root = tmp_path / "render" / CAMERA
    old = now - timedelta(hours=40)
    seg = uuid.uuid4()
    live = RenderState(seg, True, "unavailable", now - timedelta(days=5), False, False, True, "v1")
    dirs = {
        # Current and started: the pipeline keeps selecting it. Kept however idle.
        "live": render_tree(root, "2026-10-28_daytime_r1-v1", old),
        # The same segment's directory for a recipe its release point does not name.
        "recipe": render_tree(root, "2026-10-28_daytime_r1-v0", old),
        "superseded": render_tree(root, "2026-10-29_daytime_r1-v1", old),
        "no_row": render_tree(root, "2026-10-30_daytime_r1-v1", old),
        # Abandoned but idle only 20 h: in its grace period.
        "grace": render_tree(root, "2026-10-31_daytime_r1-v1", now - timedelta(hours=20)),
        # Abandoned by the catalog but written 2 h ago: not idle, so not abandoned.
        "busy": render_tree(root, "2026-11-01_daytime_r1-v1", now - timedelta(hours=2)),
    }
    catalog = FakeCatalog(now)
    # Each superseded segment's release point names v2, so these v1 trees are disposable.
    superseded = replace(live, segment_id=uuid.uuid4(), current=False, recipe="v2")
    catalog.render_states = {
        (date(2026, 10, 28), "daytime", 1): live,
        (date(2026, 10, 29), "daytime", 1): superseded,
        (date(2026, 10, 31), "daytime", 1): superseded,
        (date(2026, 11, 1), "daytime", 1): superseded,
    }
    # Dry run (stale sweeps off): reported and exported, nothing decided or removed.
    report = run(make(tmp_path, catalog).run())
    assert report["render_abandoned"] == 4 and report["render_abandoned_due"] == 3
    assert report["render_abandoned_bytes"] == 40 and "deleted_render" not in report
    assert all(path.exists() for path in dirs.values()) and not catalog.deletions
    assert ABANDONED_DIRS.labels(CAMERA)._value.get() == 4
    # Enabled: only the three past idle plus grace go, each with an audit row.
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["deleted_render"] == 2 and report["deleted_orphan"] == 1
    gone = {"recipe", "superseded", "no_row"}
    assert {k for k, path in dirs.items() if not path.exists()} == gone
    assert ABANDONED_DIRS.labels(CAMERA)._value.get() == 1
    assert ABANDONED_BYTES.labels(CAMERA)._value.get() == 10
    recipe = catalog.deletions[f"render/{CAMERA}/{dirs['recipe'].name}"]
    assert recipe.kind == "render" and recipe.reason == "abandoned_other_recipe"
    assert recipe.segment_id == seg
    orphan = catalog.deletions[f"render/{CAMERA}/{dirs['no_row'].name}"]
    assert orphan.kind == "orphan" and orphan.reason == "abandoned_no_segment"
    assert orphan.segment_id is None
    # A write under the grace directory restarts its idle age: 20 h later it is back in grace
    # (idle 20 h), as is the busy one (idle 22 h). Neither is due.
    (dirs["grace"] / "blocks" / "00060.mkv").write_bytes(b"n")
    aged(dirs["grace"], now)
    catalog.clock = now + timedelta(hours=20)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["render_abandoned"] == 2 and "render_abandoned_due" not in report
    assert dirs["grace"].exists() and dirs["busy"].exists()
    # Past idle plus grace: an explicit dry run, or a disabled cleanup, still deletes nothing.
    catalog.clock = now + timedelta(days=5)
    run(make(tmp_path, catalog, stale_enabled=True).run(dry_run=True))
    run(make(tmp_path, catalog, enabled=False, stale_enabled=True).run())
    assert dirs["grace"].exists() and dirs["busy"].exists()
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["deleted_render"] == 2 and dirs["live"].exists()
    assert {p.name for p in root.iterdir()} == {dirs["live"].name}


def orphan_fixture(staging: Path, now: datetime) -> dict[str, Path]:
    """An old sealed hour and the tmp directory with every kind of file the sweep must judge."""
    old = now - timedelta(days=3)
    hour = staging / "sealed" / CAMERA / "2026-10-23T15Z"
    hour.mkdir(parents=True)
    tmp = staging / "tmp" / CAMERA
    tmp.mkdir(parents=True)
    synthetic.write_chunks(
        staging / "other", "skycam_west", frames(T0, range(0, 60, 2)), geometry=(W, H),
        cadence_ms=2000,
    )
    [foreign] = (staging / "other").rglob("*.tar")
    files = {
        "junk": hour / "notes.txt",
        "garbage": hour / "garbage.tar",
        "foreign": hour / "foreign.tar",  # another camera's well-formed chunk: evidence
        "dot": hour / ".nfs0001",
        "stray": tmp / "core.1234",
        "young": tmp / "fresh.bin",
    }
    os.rename(foreign, files["foreign"])
    for key, path in files.items():
        if not path.exists():
            path.write_bytes(key.encode() * 10)
    (hour / "link.txt").symlink_to(files["junk"])
    for key, path in files.items():
        stamp = (now - timedelta(hours=1) if key == "young" else old).timestamp()
        os.utime(path, (stamp, stamp))
    return files


def test_orphan_files_go_after_the_orphan_age_and_chunks_never_do(tmp_path: Path) -> None:
    from weather.scheduler.cleanup import ORPHAN_FILES

    now = at(60 * 24 * 5)
    files = orphan_fixture(tmp_path, now)
    catalog = FakeCatalog(now)
    report = run(make(tmp_path, catalog).run())
    assert report["orphan"] == 3 and report["orphan_bytes"] == sum(
        files[k].stat().st_size for k in ("junk", "garbage", "stray")
    )
    assert ORPHAN_FILES.labels(CAMERA)._value.get() == 3 and not catalog.deletions
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["deleted_orphan"] == 3 and ORPHAN_FILES.labels(CAMERA)._value.get() == 0
    assert {k for k, path in files.items() if not path.exists()} == {"junk", "garbage", "stray"}
    assert (tmp_path / "sealed" / CAMERA / "2026-10-23T15Z" / "link.txt").is_symlink()
    for key in ("junk", "garbage", "stray"):
        decision = catalog.deletions[str(files[key].relative_to(tmp_path))]
        assert decision.kind == "orphan" and decision.reason == "orphan"
        assert decision.chunk_id is None and decision.segment_id is None
    # The foreign chunk stays unindexed evidence, as before.
    assert report["unindexed"] >= 2
    # A catalogued chunk is never an orphan, however old its hour.
    corpus(tmp_path)
    for path in (tmp_path / "sealed" / CAMERA).rglob("*.tar"):
        os.utime(path, ((now - timedelta(days=4)).timestamp(),) * 2)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert "orphan" not in report and len(sealed(tmp_path)) == 11


def test_stale_deletions_are_bounded_per_pass(tmp_path: Path) -> None:
    now = at(60 * 24 * 5)
    tmp = tmp_path / "tmp" / CAMERA
    tmp.mkdir(parents=True)
    for n in range(5):
        (tmp / f"stray-{n}").write_bytes(b"s")
        os.utime(tmp / f"stray-{n}", ((now - timedelta(days=3)).timestamp(),) * 2)
    catalog = FakeCatalog(now)
    report = run(make(tmp_path, catalog, stale_enabled=True, stale_max_per_pass=2).run())
    assert report["deleted_orphan"] == 2 and report["stale_deferred"] == 3
    assert len(list(tmp.iterdir())) == 3
    report = run(make(tmp_path, catalog, stale_enabled=True, stale_max_per_pass=2).run())
    assert report["deleted_orphan"] == 2 and len(list(tmp.iterdir())) == 1


def test_orphan_targets_are_revalidated_and_a_chunk_is_never_unlinked(tmp_path: Path) -> None:
    from weather.scheduler.cleanup import UnsafeTarget

    [chunk, *_] = corpus(tmp_path)
    name = str(chunk.relative_to(tmp_path))
    # A row naming a well-formed chunk as an orphan: kept (counted as an identity mismatch).
    assert not remove(tmp_path, Deletion(kind="orphan", camera=CAMERA, name=name, bytes=0,
                                         reason="orphan"))
    assert chunk.exists()
    bad = [
        f"sealed/{CAMERA}/{chunk.parent.name}",  # a directory under the sealed pattern
        f"sealed/{CAMERA}/{chunk.parent.name}/.nfs0001",
        f"sealed/skycam_west/{chunk.parent.name}/x.txt",  # another camera
        f"previews/{CAMERA}/x",
        f"tmp/{CAMERA}/../sealed",
    ]
    (tmp_path / "tmp" / CAMERA).mkdir(parents=True, exist_ok=True)
    os.symlink(tmp_path / "sealed" / CAMERA, tmp_path / "tmp" / CAMERA / "sealed")
    bad.append(f"tmp/{CAMERA}/sealed")  # a symlink to sealed input
    for target in bad:
        with pytest.raises(UnsafeTarget):
            remove(tmp_path, Deletion(kind="orphan", camera=CAMERA, name=target, bytes=0,
                                      reason="orphan"))
    assert chunk.exists() and (tmp_path / "sealed" / CAMERA).is_dir()


def interrupted_sweep(
    staging: Path, monkeypatch: pytest.MonkeyPatch, *, render: bool = False, claimed: bool = False
) -> tuple[FakeCatalog, Path, Deletion]:
    now = at(60 * 24 * 5)
    old = now - timedelta(days=3)
    catalog = FakeCatalog(now)
    if render:
        path = render_tree(staging / "render" / CAMERA, "2026-10-23_daytime_r1-v1", old)
    else:
        path = staging / "tmp" / CAMERA / "stray"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"junk")
        os.utime(path, (old.timestamp(),) * 2)

    def crash(*_: object) -> None:
        raise OSError(errno.EIO, "interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(cleanup_module, "_finish_claim" if claimed else "_claim", crash)
        with pytest.raises(OSError, match="interrupted"):
            run(make(staging, catalog, stale_enabled=True).run())
    [decision] = catalog.deletions.values()
    assert decision.stale_sha256 and decision.sha256 is None and not catalog.unlinked_names
    return catalog, path, decision


@pytest.mark.parametrize("render", [True, False])
def test_stale_replay_must_requalify_and_the_switch_controls_pending_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, render: bool
) -> None:
    catalog, target, row = interrupted_sweep(tmp_path, monkeypatch, render=render)
    run(make(tmp_path, catalog, stale_enabled=True).run(dry_run=True))
    run(make(tmp_path, catalog, enabled=False, stale_enabled=True).run())
    report = run(make(tmp_path, catalog).run())
    assert report["stale_refused"] == 1 and target.exists()
    report = run(make(tmp_path, catalog, stale_enabled=True, orphan_days=4,
                      abandoned_grace_hours=96).run())
    assert report["stale_refused"] == 1 and not catalog.unlinked_names
    assert not remove(tmp_path, row)  # no bypass through the ordinary remover
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["resumed"] == report["deleted_orphan"] == 1
    assert not target.exists() and catalog.unlinked_names == {row.name}
    assert catalog.deletions[row.name] == row


@pytest.mark.parametrize("case", ["legacy", "camera", "inode", "bytes", "link", "parent", "young"])
def test_interrupted_orphan_never_deletes_a_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    catalog, target, row = interrupted_sweep(tmp_path, monkeypatch)
    when = target.stat().st_mtime_ns
    if case == "legacy":
        catalog.deletions[row.name] = replace(row, stale_sha256=None, stale_parent_sha256=None)
    elif case == "camera":
        catalog.deletions[row.name] = replace(row, camera="skycam_west")
    elif case == "inode":
        target.rename(tmp_path / "old")
        target.write_bytes(b"junk")
        os.utime(target, ns=(when, when))
    elif case == "bytes":
        target.write_bytes(b"new!")
        os.utime(target, ns=(when, when))
    elif case == "link":
        target.rename(tmp_path / "other")
        target.symlink_to(tmp_path / "other")
    elif case == "parent":
        target.parent.rename(tmp_path / "elsewhere")
        target.parent.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    else:
        os.utime(target, (catalog.clock.timestamp(),) * 2)
    expected = target.read_bytes()
    before = dict(catalog.deletions)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_refused"] == 1 and target.read_bytes() == expected
    assert not catalog.unlinked_names and catalog.deletions == before


@pytest.mark.parametrize("case", ["active", "child", "symlink", "extra", "empty_dir"])
def test_interrupted_render_keeps_new_work_and_detects_nested_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    catalog, directory, row = interrupted_sweep(tmp_path, monkeypatch, render=True)
    block = directory / "blocks" / "00000.mkv"
    if case == "active":
        catalog.render_states[(date(2026, 10, 23), "daytime", 1)] = RenderState(
            uuid.uuid4(), True, "processing", catalog.clock, False, False, True, "v1"
        )
    elif case == "child":
        block.write_bytes(b"b" * block.stat().st_size)
    elif case == "symlink":
        block.rename(tmp_path / "other")
        block.symlink_to(tmp_path / "other")
    elif case == "extra":
        (directory / "blocks" / "new").touch()
    else:
        (directory / "empty").mkdir()
    aged(directory, catalog.clock - timedelta(days=3))
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_refused"] == 1 and block.exists()
    assert not catalog.unlinked_names and catalog.deletions[row.name] == row


def test_missing_original_is_settled_without_claiming_a_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, target, row = interrupted_sweep(tmp_path, monkeypatch)
    target.unlink()
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_absent"] == 1 and "deleted_orphan" not in report
    assert catalog.unlinked_names == {row.name} and catalog.deletions[row.name] == row
    target.write_bytes(b"new!")
    os.utime(target, (at(0).timestamp(),) * 2)
    run(make(tmp_path, catalog, stale_enabled=True).run())
    assert target.read_bytes() == b"new!"


@pytest.mark.parametrize("successor", [True, False])
def test_interrupted_claim_is_preserved_and_does_not_overwrite_a_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, successor: bool
) -> None:
    catalog, target, row = interrupted_sweep(tmp_path, monkeypatch, claimed=True)
    claimed = target.parent / cleanup_module._claim_name(row) / "item"
    assert claimed.read_bytes() == b"junk" and not target.exists()
    if successor:
        target.write_bytes(b"new!")
        os.utime(target, (at(0).timestamp(),) * 2)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_refused"] == 1 and not catalog.unlinked_names
    assert claimed.read_bytes() == b"junk"
    if successor:
        assert target.read_bytes() == b"new!"


def test_race_at_rename_never_deletes_substituted_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, target, row = interrupted_sweep(tmp_path, monkeypatch)
    rename = os.rename

    def replace_at_claim(src: str, dst: str, **kwargs: Any) -> None:
        rename(target, tmp_path / "old")
        target.write_bytes(b"new!")
        rename(src, dst, **kwargs)

    monkeypatch.setattr(os, "rename", replace_at_claim)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_refused"] == 1 and not catalog.unlinked_names
    assert (tmp_path / "old").read_bytes() == b"junk"
    assert (target.parent / cleanup_module._claim_name(row) / "item").read_bytes() == b"new!"


def test_render_becomes_active_after_decision_before_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = at(60 * 24 * 5)
    catalog = FakeCatalog(now)
    directory = render_tree(tmp_path / "render" / CAMERA, "2026-10-23_daytime_r1-v1", at(0))
    decide_row = catalog.decide

    async def activate(candidate: Deletion) -> Deletion | None:
        decision = await decide_row(candidate)
        catalog.render_states[(date(2026, 10, 23), "daytime", 1)] = RenderState(
            uuid.uuid4(), True, "scheduled", now, False, False
        )
        return decision

    monkeypatch.setattr(catalog, "decide", activate)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_refused"] == 1 and directory.exists() and not catalog.unlinked_names


def test_recheck_fails_closed_on_catalog_or_walk_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, target, _ = interrupted_sweep(tmp_path, monkeypatch, render=True)

    def failed_listing(*_: object) -> None:
        raise OSError(errno.EIO, "listing failed")

    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", failed_listing)
        with pytest.raises(OSError, match="listing failed"):
            run(make(tmp_path, catalog, stale_enabled=True).run())
    renders = catalog.renders
    calls = 0

    async def failed_query(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("catalog unavailable")
        return await renders(*args)

    monkeypatch.setattr(catalog, "renders", failed_query)
    with pytest.raises(RuntimeError, match="catalog unavailable"):
        run(make(tmp_path, catalog, stale_enabled=True).run())
    assert target.exists() and not catalog.unlinked_names


def test_known_chunk_or_failed_inventory_blocks_interrupted_sealed_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = FakeCatalog(at(60 * 24 * 5))
    path = tmp_path / "sealed" / CAMERA / "2026-10-23T15Z" / "invalid.tar"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"junk")
    os.utime(path, (at(0).timestamp(),) * 2)

    def fail(*_: object) -> None:
        raise OSError(errno.EIO, "read error")

    with monkeypatch.context() as patch:
        patch.setattr(cleanup_module, "_claim", fail)
        with pytest.raises(OSError, match="read error"):
            run(make(tmp_path, catalog, stale_enabled=True).run())
    with monkeypatch.context() as patch:
        patch.setattr(cleanup_module, "chunk_identity", fail)
        report = run(make(tmp_path, catalog, stale_enabled=True).run())
        assert report["identity_io_error"] == report["stale_refused"] == 1

    async def known(names: Sequence[str]) -> set[str]:
        return set(names)

    monkeypatch.setattr(catalog, "known", known)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_refused"] == 1 and path.exists() and not catalog.unlinked_names


def test_same_inode_write_at_rename_rechecks_file_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, target, row = interrupted_sweep(tmp_path, monkeypatch)
    when = target.stat().st_mtime_ns
    rename = os.rename

    def write_at_claim(src: str, dst: str, **kwargs: Any) -> None:
        target.write_bytes(b"new!")
        os.utime(target, ns=(when, when))
        rename(src, dst, **kwargs)

    monkeypatch.setattr(os, "rename", write_at_claim)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_refused"] == 1 and not catalog.unlinked_names
    assert (target.parent / cleanup_module._claim_name(row) / "item").read_bytes() == b"new!"


def test_new_work_inside_claim_is_preserved_after_final_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, directory, row = interrupted_sweep(tmp_path, monkeypatch, render=True)
    item = directory.parent / cleanup_module._claim_name(row) / "item"
    unlink = cleanup_module._unlink_verified

    def changed(*args: Any) -> None:
        (item / "new").write_bytes(b"active")
        unlink(*args)

    monkeypatch.setattr(cleanup_module, "_unlink_verified", changed)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert report["stale_refused"] == 1 and not catalog.unlinked_names
    assert (item / "new").read_bytes() == b"active"
    assert (item / "blocks" / "00000.mkv").exists()


def test_missing_sealed_leaf_in_a_replaced_hour_never_settles_an_interrupted_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = FakeCatalog(at(60 * 24 * 5))
    hour = tmp_path / "sealed" / CAMERA / "2026-10-23T15Z"
    hour.mkdir(parents=True)
    leaf = hour / "stray.txt"
    leaf.write_bytes(b"keep")
    os.utime(leaf, (at(0).timestamp(),) * 2)

    def crash(*_: object) -> None:
        raise OSError(errno.EIO, "interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(cleanup_module, "_finish_claim", crash)
        with pytest.raises(OSError, match="interrupted"):
            run(make(tmp_path, catalog, stale_enabled=True).run())
    [row] = catalog.deletions.values()
    moved = tmp_path / "moved"
    hour.rename(moved)
    hour.mkdir()
    os.utime(hour, (catalog.clock.timestamp(),) * 2)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert "stale_absent" not in report and report["stale_refused"] == 1
    assert not catalog.unlinked_names and catalog.deletions[row.name] == row
    assert (moved / cleanup_module._claim_name(row) / "item").read_bytes() == b"keep"


@pytest.mark.parametrize("absent", [True, False])
def test_restart_with_new_area_parent_requires_review_even_for_same_camera_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, absent: bool
) -> None:
    catalog, target, row = interrupted_sweep(tmp_path, monkeypatch)
    if absent:
        target.unlink()
    # Model a different container's empty area directory around the same camera subPath.
    area = target.parent.parent
    area.rename(tmp_path / "previous")
    area.mkdir()
    (tmp_path / "previous" / CAMERA).rename(target.parent)
    report = run(make(tmp_path, catalog, stale_enabled=True).run())
    assert "stale_absent" not in report and report["stale_refused"] == 1
    assert not catalog.unlinked_names and catalog.deletions[row.name] == row
    assert target.exists() != absent


@pytest.mark.parametrize("recipe", ["v1", None])
def test_superseded_release_point_protects_blocks_on_decision_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recipe: str | None
) -> None:
    now = at(60 * 24 * 5)
    catalog = FakeCatalog(now)
    directory = render_tree(tmp_path / "render" / CAMERA, "2026-10-23_daytime_r1-v1", at(0))
    key = (date(2026, 10, 23), "daytime", 1)
    started = RenderState(uuid.uuid4(), False, "processing", at(0), False, False, True, recipe)
    catalog.render_states[key] = started
    run(make(tmp_path, catalog, stale_enabled=True).run())
    assert directory.exists() and not catalog.deletions

    # Initially a known, different recipe. The same segment may need v1 by execution time.
    catalog.render_states[key] = replace(started, recipe="v2")
    decide_row = catalog.decide

    async def change_at_commit(candidate: Deletion) -> Deletion | None:
        decision = await decide_row(candidate)
        catalog.render_states[key] = started
        return decision

    monkeypatch.setattr(catalog, "decide", change_at_commit)
    for _ in range(2):
        report = run(make(tmp_path, catalog, stale_enabled=True).run())
        assert report["stale_refused"] == 1 and not catalog.unlinked_names
        assert (directory / "blocks" / "00000.mkv").read_bytes() == b"m" * 10
    [pending] = catalog.deletions.values()
    assert pending.reason == "abandoned_superseded" and pending.segment_id == started.segment_id


@pytest.mark.parametrize("outcome", ["identity", "unsafe", "success", "error"])
def test_staging_bytes_follow_unlink_outcome(tmp_path: Path, outcome: str) -> None:
    now = at(24 * 60)
    catalog = FakeCatalog(now)
    catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
    paths = corpus(tmp_path)
    start = int(T0.timestamp()) * NS
    stale = tmp_path / "tmp" / CAMERA / f"{start}_{start + 60 * NS}__deadpod-abc-3.tar"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")
    os.utime(stale, (T0.timestamp(), T0.timestamp()))
    render = render_tree(tmp_path / "render" / CAMERA, "2026-10-22_daytime_r1-v1", T0)
    catalog.render_states[date(2026, 10, 22), "daytime", 1] = RenderState(
        uuid.uuid4(), True, "published", now - timedelta(hours=3), True, True
    )

    def unlink(root: Path, decision: Deletion) -> bool:
        if outcome == "error":
            raise OSError("synthetic unlink failure")
        if outcome == "unsafe":
            raise cleanup_module.UnsafeTarget("synthetic refusal")
        return outcome == "success" and remove(root, decision)

    cleanup = make(tmp_path, catalog)
    cleanup.remover = unlink
    before = sum(p.stat().st_size for p in paths) + 5 + 10
    if outcome == "error":
        run(cleanup.run(dry_run=True))
        with pytest.raises(OSError, match="synthetic unlink failure"):
            run(cleanup.run())
        assert not cleanup.healthy and not catalog.unlinked_names
    else:
        report = run(cleanup.run())
        assert report.get("deleted_bytes", 0) == (before if outcome == "success" else 0)
    expected = {
        "sealed": sum(p.stat().st_size for p in paths if p.exists()),
        "tmp": 5 if stale.exists() else 0,
        "render": 10 if render.exists() else 0,
    }
    assert all((size == 0) == (outcome == "success") for size in expected.values())
    assert {k: cleanup_module.BYTES.labels(CAMERA, k)._value.get() for k in expected} == expected
    if outcome in {"identity", "unsafe"}:
        for dry_run in (True, False):
            run(cleanup.run(dry_run=dry_run))
            assert {
                k: cleanup_module.BYTES.labels(CAMERA, k)._value.get() for k in expected
            } == expected


# A decision that is visible but perhaps on no standby --------------------------------------


def uncertain(
    staging: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> tuple[FakeCatalog, Path, dict[str, Any], list[str]]:
    """One pass whose decision for `kind` timed out in COMMIT, and every later file action."""
    actions: list[str] = []
    for name in ("remove", "_claim", "_finish_claim"):
        real = getattr(cleanup_module, name)

        def act(*args: Any, real: Any = real, name: str = name) -> Any:
            actions.append(name)
            return real(*args)

        monkeypatch.setattr(cleanup_module, name, act)
    now = at(60 * 24 * 5)
    catalog = FakeCatalog(now)
    options: dict[str, Any] = {}
    if kind == "chunk":
        catalog.segments = [SegmentSpan(at(-60), at(600), None, True)]
        [target] = synthetic.write_chunks(
            staging, CAMERA, frames(T0, range(0, 60, 2)), geometry=(W, H), cadence_ms=2000
        )
    elif kind == "stale_render":
        options["stale_enabled"] = True
        target = render_tree(
            staging / "render" / CAMERA, "2026-10-23_daytime_r1-v1", now - timedelta(days=3)
        )
    else:
        options["stale_enabled"] = True
        target = staging / "tmp" / CAMERA / "stray"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"junk")
        aged(target, now - timedelta(days=3))
    catalog.standby = False
    with pytest.raises(TimeoutError):
        run(cleaner(staging, catalog, options).run())
    assert len(catalog.unreplicated) == len(catalog.deletions) == 1
    assert target.exists() and not actions and not catalog.barriers
    return catalog, target, options, actions


def cleaner(staging: Path, catalog: FakeCatalog, options: dict[str, Any]) -> Cleanup:
    cleanup = make(staging, catalog, **options)
    cleanup.remover = cleanup_module.remove  # the recorded one; the default was bound at import
    return cleanup


def failures(stage: str) -> float:
    return cleanup_module.FAILURES.labels(CAMERA, stage)._value.get()


KINDS = pytest.mark.parametrize("kind", ["chunk", "stale_file", "stale_render"])


@KINDS
def test_a_visible_decision_removes_nothing_until_a_standby_has_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    catalog, target, options, actions = uncertain(tmp_path, monkeypatch, kind)
    [decision] = catalog.deletions.values()
    success = cleanup_module.LAST_SUCCESS.labels(CAMERA)
    success.set(1)
    for attempt in (1, 2):
        before = failures("durability")
        cleanup = cleaner(tmp_path, catalog, options)
        with pytest.raises(TimeoutError):
            run(cleanup.run())
        assert failures("durability") == before + 1
        assert not cleanup.healthy and success._value.get() == 1
        assert target.exists() and not actions and not catalog.unlinked_names
        assert not list(target.parent.glob(".cleanup-*"))
        assert catalog.barriers == [{decision.id}] * attempt
    catalog.standby = True
    report = run(cleaner(tmp_path, catalog, options).run())
    assert report["resumed"] == 1 and "decision_absent" not in report
    assert actions == (["remove"] if kind == "chunk" else ["_claim", "_finish_claim"])
    assert not target.exists() and catalog.unlinked_names == {decision.name}
    assert catalog.deletions == {decision.name: decision}
    assert success._value.get() > 1
    # Finished once: later passes neither act nor write.
    assert "resumed" not in run(cleaner(tmp_path, catalog, options).run())
    assert len(actions) <= 2 and len(catalog.barriers) == 3


@KINDS
@pytest.mark.parametrize("when", ["before", "during"])
def test_a_decision_lost_in_a_failover_is_decided_afresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, when: str
) -> None:
    catalog, target, options, actions = uncertain(tmp_path, monkeypatch, kind)
    [lost] = catalog.deletions.values()
    if when == "before":
        catalog.fail_over()
    else:  # between the read of the pending rows and the barrier
        durable = catalog.durable

        async def fail_over_first(ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
            catalog.fail_over()
            return await durable(ids)

        monkeypatch.setattr(catalog, "durable", fail_over_first)
    report = run(cleaner(tmp_path, catalog, options).run())
    assert report.get("decision_absent", 0) == (when == "during") and "resumed" not in report
    [decision] = catalog.deletions.values()
    assert decision.id != lost.id and replace(decision, id=lost.id) == lost
    assert not target.exists() and catalog.unlinked_names == {lost.name}
    assert len(actions) == (1 if kind == "chunk" else 2)


@KINDS
def test_a_changed_or_missing_target_stays_guarded_after_the_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    catalog, target, options, _ = uncertain(tmp_path, monkeypatch, kind)
    catalog.standby = True
    file = target / "blocks" / "00000.mkv" if kind == "stale_render" else target
    assert file.is_file()
    file.write_bytes(b"successor")
    report = run(cleaner(tmp_path, catalog, options).run())
    assert report["identity_mismatch" if kind == "chunk" else "stale_refused"] == 1
    assert file.read_bytes() == b"successor" and not catalog.unlinked_names


def test_dry_runs_and_switched_off_sweeps_write_no_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for kind in ("chunk", "stale_file"):
        staging = tmp_path / kind
        with monkeypatch.context() as patch:
            catalog, target, options, actions = uncertain(staging, patch, kind)
            run(cleaner(staging, catalog, options).run(dry_run=True))
            run(cleaner(staging, catalog, options | {"enabled": False}).run())
            if kind == "stale_file":
                report = run(cleaner(staging, catalog, {}).run())
                assert report["stale_refused"] == 1
                # A decision without its proofs is refused in any case.
                [row] = catalog.deletions.values()
                catalog.deletions[row.name] = replace(
                    row, stale_sha256=None, stale_parent_sha256=None
                )
                report = run(cleaner(staging, catalog, options).run())
                assert report["stale_refused"] == 1
            assert target.exists() and not actions and not catalog.barriers


def test_one_barrier_covers_all_pending_decisions(tmp_path: Path) -> None:
    paths = corpus(tmp_path)
    catalog = FakeCatalog(at(24 * 60))
    catalog.segments = [SegmentSpan(at(-60), at(600), None, False)]
    run(make(tmp_path, catalog).run())
    for stored in list(catalog.rows.values()):
        run(catalog.decide(  # type: ignore[arg-type]
            Deletion(kind="chunk", camera=CAMERA, name=stored.row.name, bytes=stored.row.bytes,
                     reason="p3", chunk_id=stored.row.id, sha256=stored.row.manifest_sha256)
        ))
    paths[0].unlink()  # removed, but its `unlinked_at` was not recorded
    assert not catalog.barriers
    report = run(make(tmp_path, catalog).run())
    assert report["resumed"] == report["deleted_chunk"] == len(paths)
    assert catalog.barriers == [{d.id for d in catalog.deletions.values()}]
    assert not sealed(tmp_path)
