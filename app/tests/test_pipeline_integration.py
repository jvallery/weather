# SPDX-License-Identifier: MIT
"""Renderer against real PostgreSQL and Garage: frozen schedule, boundary jobs, a stopped
camera, exactly-once publication through #18 under kills, and keograms (#37).

Run only through scripts/ci_integration.sh in the CI validation image.
"""

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Iterator
from dataclasses import astuple, replace
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from weather.db import jobs
from weather.db.models import metadata
from weather.pipeline import metrics, schedule, synthetic
from weather.pipeline.intake import Candidate, Expected
from weather.pipeline.keogram import Region, Sample, assemble, column
from weather.pipeline.keogram_publish import Due, Keograms, due, load_bins, write_bins
from weather.pipeline.recipe import Recipe
from weather.pipeline.summary import AggregateWeather
from weather.pipeline.worker import PipelineConfig, Worker
from weather.publish.model import MEDIA_BUCKET, ORIGINALS_BUCKET
from weather.publish.objects import ObjectStore, StoreError
from weather.publish.publisher import Publisher
from weather.scheduler.registry import JobContext
from weather.timemodel import (
    ScheduleError,
    SiteConfig,
    SolarCycle,
    allocate_frames,
    day_for,
    public_site,
    solar_cycle,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("decode_once")]

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "docs/contracts/time-model-vectors.json").read_text())
ANCHOR = VECTORS["solar_anchors"][0]
SITE = SiteConfig(latitude=ANCHOR["latitude"], longitude=ANCHOR["longitude"])
W, H = 32, 16


def engine(role: str = "postgres") -> AsyncEngine:
    if os.environ.get("WEATHER_CI_IN_CLUSTER") != "1":
        pytest.fail("Integration requires in-cluster CI")
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"]).set(username=role)
    socket = Path(str(url.query.get("host", "")))
    if url.database != "weather_ci" or not socket.parent.name.startswith("weather-schema-ci."):
        pytest.fail("Integration requires its disposable socket-only database")
    return create_async_engine(url, echo=False, pool_size=5, max_overflow=0)


def stores() -> dict[str, ObjectStore]:
    endpoint = os.environ["WEATHER_CI_S3_ENDPOINT"]
    if not endpoint.startswith("http://127.0.0.1:"):
        pytest.fail("Integration requires its disposable loopback Garage")
    return {
        bucket: ObjectStore(
            endpoint=endpoint,
            bucket=bucket,
            access_key=os.environ["WEATHER_CI_S3_ACCESS_KEY"],
            secret_key=os.environ["WEATHER_CI_S3_SECRET_KEY"],
        )
        for bucket in (MEDIA_BUCKET, ORIGINALS_BUCKET)
    }


@pytest.fixture(autouse=True)
def clean_test_database() -> Iterator[None]:
    async def clean() -> None:
        db = engine()
        try:
            async with db.begin() as connection:
                tables = ",".join("weather." + t.name for t in metadata.sorted_tables)
                await connection.execute(text("TRUNCATE TABLE " + tables + " CASCADE"))
        finally:
            await db.dispose()

    asyncio.run(clean())
    yield


@pytest.fixture(autouse=True)
def render_whole_segments_per_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests count Worker.step calls: each step must render its segments to the end.

    On a contended CI runner the 30 s per-segment render budget can stop a segment early
    (catching up) and leave its video and keogram for a later loop the test never runs, so a
    keogram stays 'pending' or a step misses an expected attempt (weather#223).
    """
    from weather.pipeline import worker as worker_module

    monkeypatch.setattr(worker_module, "RENDER_BUDGET_SECONDS", 3600)


async def rows(db: AsyncEngine, sql: str, **params: Any) -> list[Any]:
    async with db.connect() as connection:
        return list(await connection.execute(text(sql), params))


def test_planned_cycles_join_the_public_schedule_without_a_gap() -> None:
    async def check() -> None:
        worker = engine("weather_worker")
        start = date(2026, 12, 20)
        other = replace(SITE, latitude=SITE.latitude + 0.2, longitude=SITE.longitude - 0.15)
        planned = [solar_cycle(start + timedelta(days=n), other) for n in range(4)]
        # The next day's job: three planned days again, and one new one.
        public = [solar_cycle(start + timedelta(days=n), public_site(other)) for n in range(1, 6)]
        try:
            async with worker.begin() as connection:
                assert await schedule.freeze(connection, other, planned) == 4
            async with worker.begin() as connection:
                assert await schedule.freeze(connection, public_site(other), public[:4]) == 1
                assert await schedule.freeze(connection, public_site(other), public[4:]) == 1
            segments = await rows(
                worker, "SELECT * FROM weather.segment ORDER BY camera_id,starts_at"
            )
            assert len(segments) == 6 * 6 and all(s.current for s in segments)
            for camera in ("skycam_east", "skycam_west", "frontyard_1"):
                mine = [s for s in segments if s.camera_id == camera]
                assert len({(s.cycle_date, s.kind) for s in mine}) == len(mine) == 12
                assert all(a.ends_at == b.starts_at for a, b in zip(mine, mine[1:], strict=False))
                assert mine[7].ends_at == planned[-1].next_dawn
                assert mine[8].ends_at == public[3].dusk
                assert (mine[-1].starts_at, mine[-1].frames) == (
                    public[4].dusk,
                    public[4].allocation.night_frames,
                )
        finally:
            await worker.dispose()

    asyncio.run(check())


def test_schedule_freezes_days_ahead_matches_time_model_and_is_idempotent() -> None:
    async def check() -> None:
        worker = engine("weather_worker")
        start = date(2026, 12, 20)
        cycles = [solar_cycle(start + timedelta(days=n), SITE) for n in range(4)]
        try:
            async with worker.begin() as connection:
                assert await schedule.freeze(connection, SITE, cycles) == 4
            frozen = await rows(worker, "SELECT * FROM weather.solar_cycle ORDER BY cycle_date")
            segments = await rows(
                worker, "SELECT * FROM weather.segment ORDER BY cycle_date,camera_id,kind"
            )
            assert len(frozen) == 4 and len(segments) == 24
            for row, cycle in zip(frozen, cycles, strict=True):
                assert (row.dawn, row.dusk, row.next_dawn) == (
                    cycle.dawn,
                    cycle.dusk,
                    cycle.next_dawn,
                )
                assert (row.day_frames, row.night_frames) == (
                    cycle.allocation.day_frames,
                    cycle.allocation.night_frames,
                )
                assert row.day_frames + row.night_frames == 7200
                day = [s for s in segments if s.cycle_date == cycle.cycle_date]
                assert len(day) == 6 and {s.camera_id for s in day} == {
                    "skycam_east",
                    "skycam_west",
                    "frontyard_1",
                }
                for item in day:
                    expected = cycle.daytime if item.kind == "daytime" else cycle.overnight
                    assert (item.starts_at, item.ends_at, item.frames, item.state) == (
                        expected.start,
                        expected.end,
                        expected.frame_count,
                        "scheduled",
                    )
            assert all(a.next_dawn == b.dawn for a, b in zip(frozen, frozen[1:], strict=False))
            anchor = next(c for c in ANCHOR["cycles"] if c["local_date"] == "2026-12-21")
            row = next(r for r in frozen if r.cycle_date == date(2026, 12, 21))
            tolerance = timedelta(seconds=ANCHOR["tolerance_seconds"])
            assert abs(row.dawn - datetime.fromisoformat(anchor["dawn"])) <= tolerance
            assert abs(row.dusk - datetime.fromisoformat(anchor["dusk"])) <= tolerance
            # Rerun: nothing changes. A different computation never rewrites a frozen cycle.
            shifted = replace(SITE, dawn_offset_seconds=600)
            moved = [solar_cycle(start + timedelta(days=n), shifted) for n in range(4)]
            async with worker.begin() as connection:
                assert await schedule.freeze(connection, SITE, cycles) == 0
                assert await schedule.freeze(connection, shifted, moved) == 0
            assert (
                await rows(worker, "SELECT * FROM weather.solar_cycle ORDER BY cycle_date")
                == frozen
            )
            assert len(await rows(worker, "SELECT id FROM weather.segment")) == 24
            # A new day whose recomputed dawn moved (a rotated offset) starts at the frozen
            # next dawn instead of stalling; its allocation follows its real lengths.
            moved_day = solar_cycle(date(2026, 12, 24), shifted)
            assert moved_day.dawn != frozen[-1].next_dawn
            async with worker.begin() as connection:
                assert await schedule.freeze(connection, shifted, [moved_day]) == 1
            anchored = (
                await rows(
                    worker,
                    "SELECT * FROM weather.solar_cycle WHERE cycle_date=:d",
                    d=date(2026, 12, 24),
                )
            )[0]
            assert anchored.dawn == frozen[-1].next_dawn
            assert (anchored.dusk, anchored.next_dawn) == (moved_day.dusk, moved_day.next_dawn)
            assert (anchored.day_frames, anchored.night_frames) == astuple(
                allocate_frames(
                    Fraction((anchored.dusk - anchored.dawn) // timedelta(microseconds=1), 10**6),
                    Fraction(
                        (anchored.next_dawn - anchored.dusk) // timedelta(microseconds=1), 10**6
                    ),
                )
            )
            # A cycle that cannot start there (dusk before the frozen dawn) fails visibly.
            with pytest.raises(ScheduleError, match="frozen previous"):
                schedule.anchored(moved_day, moved_day.dusk + timedelta(seconds=1))
            # Overlapping current segments of one camera are refused by the database.
            with pytest.raises(Exception, match="ex_segment_current_overlap"):
                async with worker.begin() as connection:
                    await connection.execute(
                        text("""
                        INSERT INTO weather.segment(site,cycle_date,camera_id,kind,revision,
                          starts_at,ends_at,frames)
                        SELECT site,cycle_date,camera_id,kind,2,starts_at,ends_at,frames
                        FROM weather.segment WHERE camera_id='skycam_east' LIMIT 1
                    """)
                    )
        finally:
            await worker.dispose()

    asyncio.run(check())


def test_schedule_across_the_fall_dst_change_is_contiguous() -> None:
    async def check() -> None:
        worker = engine("weather_worker")
        cycles = [solar_cycle(date(2026, 10, 31) + timedelta(days=n), SITE) for n in range(3)]
        try:
            async with worker.begin() as connection:
                assert await schedule.freeze(connection, SITE, cycles) == 3
            frozen = await rows(worker, "SELECT * FROM weather.solar_cycle ORDER BY cycle_date")
            segments = await rows(
                worker,
                "SELECT * FROM weather.segment WHERE camera_id='skycam_east' ORDER BY starts_at",
            )
            assert [r.cycle_date for r in frozen] == [c.cycle_date for c in cycles]
            assert all(a.next_dawn == b.dawn for a, b in zip(frozen, frozen[1:], strict=False))
            assert all(r.day_frames + r.night_frames == 7200 for r in frozen)
            # The 25-hour local day changes nothing in UTC: segments tile time exactly.
            assert all(
                a.ends_at == b.starts_at for a, b in zip(segments, segments[1:], strict=False)
            )
            keys = {schedule.hour_key(s.ends_at) for s in segments}
            assert len(keys) == len(segments)
        finally:
            await worker.dispose()

    asyncio.run(check())


def test_tick_keys_are_deterministic_and_idempotent() -> None:
    async def check() -> None:
        worker = engine("weather_worker")
        # Always exercise a boundary; a wall-clock tick can land between dawn and dusk
        # and make every assertion about finalize/deadline jobs vacuous.
        cycle = solar_cycle(date(2026, 12, 21), SITE)
        now = cycle.dusk + timedelta(minutes=5)
        today = day_for(now).local_date
        try:
            async with worker.begin() as connection:
                await schedule.freeze(
                    connection,
                    SITE,
                    [solar_cycle(today + timedelta(days=n), SITE) for n in (-1, 0, 1)],
                )
            snapshots = []
            for _ in range(2):
                async with worker.begin() as connection:
                    await schedule.periodic(connection, now)
                snapshots.append(await rows(worker, "SELECT * FROM weather.job ORDER BY id"))
            assert snapshots[0] == snapshots[1]
            keys = [r.idempotency_key for r in snapshots[1]]
            assert sorted(keys) == sorted(
                [
                    "schedule:2026-12-21",
                    f"finalize:{schedule.hour_key(cycle.dusk)}",
                    f"deadline:{schedule.hour_key(cycle.dusk)}",
                ]
            )
            by_key = {r.idempotency_key: r for r in snapshots[1]}
            assert by_key[f"finalize:{schedule.hour_key(cycle.dusk)}"].not_before == (
                cycle.dusk + timedelta(seconds=30)
            )
            assert by_key[f"deadline:{schedule.hour_key(cycle.dusk)}"].not_before == (
                cycle.dusk + timedelta(hours=2)
            )
        finally:
            await worker.dispose()

    asyncio.run(check())


async def run_jobs(db: AsyncEngine, kind: str, handler: Any) -> int:
    """Claim and run every due job of one kind, as the scheduler loop would."""
    count = 0
    while True:
        async with db.begin() as connection:
            job = await jobs.claim(connection, kinds={kind})
        if job is None:
            return count
        await handler(JobContext(db, job))
        count += 1


class KillOnce:
    """Dies on the first call, like a process killed at that point."""

    def __init__(self, armed: bool = True) -> None:
        self.armed = armed

    def check(self) -> None:
        if self.armed:
            self.armed = False
            raise RuntimeError("killed")


class HookedPublisher(Publisher):
    """#18's publisher with a kill between staging and commit, and a hook before publish."""

    def __init__(self, *args: Any, kill_commit: KillOnce, before: Any = None, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.kill_commit, self.before = kill_commit, before

    async def publish(self, *args: Any, **kwargs: Any) -> Any:
        if self.before is not None:
            hook, self.before = self.before, None
            await hook()
        return await super().publish(*args, **kwargs)

    async def commit(self, staged: Any, then: Any = None, **kwargs: Any) -> Any:
        self.kill_commit.check()  # objects uploaded and read back, intent registered
        return await super().commit(staged, then, **kwargs)


def test_stopped_camera_is_unavailable_and_others_publish_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    # A short synthetic cycle that straddles a UTC hour: [h:59, h+1:01) and [h+1:01, h+1:03).
    # Boundaries 4-5 h ago: inside the tick's 6 h lookback and past the 2 h deadline.
    dawn = (now - timedelta(hours=4)).replace(minute=59, second=0)
    if dawn > now - timedelta(hours=4):
        dawn -= timedelta(hours=1)
    cycle = SolarCycle(
        cycle_date=day_for(dawn).local_date,
        dawn=dawn,
        dusk=dawn + timedelta(seconds=120),
        next_dawn=dawn + timedelta(seconds=240),
        sunrise=dawn,
        sunset=dawn + timedelta(seconds=120),
        allocation=allocate_frames(120, 120),
        config_hash="0" * 64,
    )
    # East captures at 1 Hz, frontyard at the commissioned 0.5 Hz (#4).
    cadence = {"skycam_east": 1000, "frontyard_1": 2000}
    observed: dict[str, list[float]] = {}
    for camera in ("frontyard_1", "skycam_east", "skycam_west"):
        observed[camera] = []
        monkeypatch.setattr(metrics.LATENCY.labels(camera), "observe", observed[camera].append)
    for camera, cadence_ms in cadence.items():
        synthetic.write_chunks(
            tmp_path,
            camera,
            [
                synthetic.Frame(
                    int(dawn.timestamp() + s) * synthetic.NS,
                    synthetic.jpeg(synthetic.sky(W, H, s)),
                )
                for s in range(0, 240, cadence_ms // 1000)
            ],
            geometry=(W, H),
            cadence_ms=cadence_ms,
            pod=camera.replace("_", "-"),
        )
    assert len(list((tmp_path / "sealed/skycam_east").iterdir())) == 2  # two hour directories

    async def check() -> None:
        admin, worker_db, api = engine(), engine("weather_worker"), engine("weather_api")
        buckets = stores()

        def worker(camera: str, publisher: Publisher, *, background: bool = False) -> Worker:
            # A fresh Worker each time: nothing in memory survives a restart.
            config = PipelineConfig(
                camera=camera,
                staging=tmp_path,
                expected=Expected(camera, cadence[camera], 0, W, H),
                recipe=Recipe(),
            )
            return Worker(
                config,
                worker_db,
                publisher,
                AggregateWeather(worker_db),
                background_finalize=background,
            )

        try:
            async with worker_db.begin() as connection:
                await schedule.freeze(connection, SITE, [cycle])
                await schedule.periodic(connection, now)
            keys = [r.idempotency_key for r in await rows(worker_db, "SELECT * FROM weather.job")]
            assert any(k.startswith("finalize:") for k in keys)
            await run_jobs(worker_db, schedule.FINALIZE_KIND, schedule.finalize_job)
            states = await rows(worker_db, "SELECT camera_id,state FROM weather.segment")
            assert len(states) == 6 and {s.state for s in states} == {"processing"}

            # East: killed after staging (objects uploaded, intent registered) before commit,
            # then restarted from durable state.
            kill_commit = KillOnce()
            await worker(
                "skycam_east", HookedPublisher(worker_db, buckets, kill_commit=kill_commit)
            ).step(now)
            assert not kill_commit.armed
            for _ in range(2):
                fresh = worker(
                    "skycam_east", HookedPublisher(worker_db, buckets, kill_commit=KillOnce(False))
                )
                await fresh.step(now)
            # #146: the first loop after each restart is split by phase, so a slow restart says
            # where its index_ready seconds went.
            for phase in ("schedule", "renderer", "refresh"):
                assert (
                    REGISTRY.get_sample_value(
                        "weather_pipeline_first_loop_phase_seconds",
                        {"camera": "skycam_east", "phase": phase},
                    )
                    is not None
                ), phase
            # The finalize phase is reported apart from index_ready (#146).
            first_loop = REGISTRY.get_sample_value(
                "weather_pipeline_first_loop_seconds", {"camera": "skycam_east"}
            )
            ready = REGISTRY.get_sample_value(
                "weather_pipeline_index_ready_seconds", {"camera": "skycam_east"}
            )
            assert first_loop is not None and ready is not None and ready <= first_loop
            for part in ("listing", "headers"):
                assert (
                    REGISTRY.get_sample_value(
                        "weather_pipeline_first_refresh_seconds",
                        {"camera": "skycam_east", "part": part},
                    )
                    is not None
                ), part

            pending = await rows(
                admin,
                "SELECT count(*) AS n FROM weather.upload_intent "
                "WHERE camera_id='skycam_east' AND state='pending'",
            )
            assert pending[0].n == 1  # the killed attempt's intent, for the reconciler

            # Frontyard: the deadline commits its placeholders while the pipeline is about to
            # publish (a race), and the segment update after the real publish is killed.
            async def deadline() -> None:
                await run_jobs(worker_db, schedule.DEADLINE_KIND, schedule.deadline_job)

            kill_finish = KillOnce()
            original_finish = schedule.finish

            async def killed_finish(*args: Any, **kwargs: Any) -> datetime | None:
                kill_finish.check()
                return await original_finish(*args, **kwargs)

            monkeypatch.setattr(schedule, "finish", killed_finish)
            await worker(
                "frontyard_1",
                HookedPublisher(worker_db, buckets, kill_commit=KillOnce(False), before=deadline),
            ).step(now)
            monkeypatch.setattr(schedule, "finish", original_finish)
            assert not kill_finish.armed
            # #146: the restart after the kill mid-finalize runs the production path, the
            # finalize off the loop: each pending segment gets exactly one finalize task, and
            # loops while it runs never start a second writer on that segment.
            resumed = worker(
                "frontyard_1",
                HookedPublisher(worker_db, buckets, kill_commit=KillOnce(False)),
                background=True,
            )
            finalized: list[Any] = []
            original = resumed._finalize

            async def counted(row: Any, *args: Any) -> None:
                finalized.append(row.id)
                await original(row, *args)

            monkeypatch.setattr(resumed, "_finalize", counted)
            await resumed.step(now)
            assert resumed.finalizing  # the loop returned with the finalize in flight
            await resumed.step(now)
            while resumed.finalizing:
                await asyncio.gather(*resumed.finalizing.values())
                await resumed.step(now)
            assert finalized and len(finalized) == len(set(finalized))

            final = {
                (r.camera_id, r.kind): r
                for r in await rows(
                    worker_db,
                    "SELECT camera_id,kind,state,reason,render_result,mezzanine_durable_at,"
                    "mezzanine_through,ends_at FROM weather.segment",
                )
            }
            assert len(final) == 6
            for kind in ("daytime", "overnight"):
                west = final[("skycam_west", kind)]
                assert (west.state, west.reason) == ("unavailable", "deadline_missed")
                for camera in ("skycam_east", "frontyard_1"):
                    row = final[(camera, kind)]
                    assert row.state == "published", (camera, kind, row.state, row.reason)
                    assert row.mezzanine_durable_at is not None
                    assert row.mezzanine_through == row.ends_at
                    assert row.render_result["frames"] == 3600
                    assert row.render_result["slots"]["expected"] == 120_000 // cadence[camera]
                    assert row.render_result["slots"]["fraction"] == 1.0
            published = {
                (p.camera_id, p.product_key): (p.n, p.r, p.states)
                for p in await rows(
                    admin,
                    "SELECT camera_id,product_key,count(*) AS n,max(revision) AS r,"
                    "string_agg(state,',' ORDER BY revision) AS states "
                    "FROM weather.publication WHERE product='video' GROUP BY 1,2",
                )
            }
            assert len(published) == 6
            for (camera, _), (n, revision, history) in published.items():
                expected = {
                    "skycam_east": (1, 1, "published"),
                    "frontyard_1": (2, 2, "unavailable,published"),  # placeholder superseded
                    "skycam_west": (1, 1, "unavailable"),
                }[camera]
                assert (n, revision, history) == expected, camera
            for camera, samples in observed.items():
                first_commits = await rows(
                    worker_db,
                    "SELECT min(committed_at) - source_end AS latency FROM weather.publication "
                    "WHERE product='video' AND camera_id=:camera "
                    "AND state IN ('published','partial') "
                    "GROUP BY source_end",
                    camera=camera,
                )
                expected_samples = [row.latency.total_seconds() for row in first_commits]
                assert sorted(samples) == sorted(expected_samples)
            # The public catalog shows the stopped camera honestly.
            async with api.connect() as connection:
                public = list(
                    await connection.execute(
                        text("SELECT camera_id,segment,state,reason FROM public_api.videos")
                    )
                )
            assert len(public) == 6
            for row in public:
                if row.camera_id == "skycam_west":
                    assert (row.state, row.reason) == ("unavailable", "deadline_missed")
                else:
                    assert row.state == "published"
            videos = await rows(admin, "SELECT public_not_before,ends_at FROM weather.video")
            assert all(v.public_not_before >= v.ends_at + timedelta(seconds=630) for v in videos)
            summary = await AggregateWeather(worker_db).summary(dawn, dawn + timedelta(seconds=120))
            assert summary is not None and summary["items"]
        finally:
            for store in buckets.values():
                await store.aclose()
            await admin.dispose()
            await worker_db.dispose()
            await api.dispose()

    asyncio.run(check())


# Keograms (#37) --------------------------------------------------------------------------------

REGION = Region(version="test-1", x=(12, 20), y=(0, H), orientation="vertical")
CHANGED = Region(version="test-2", x=(0, 8), y=(2, 10), orientation="vertical")


def past_cycle(now: datetime) -> SolarCycle:
    dawn = (now - timedelta(hours=4)).replace(minute=10, second=0)
    return SolarCycle(
        cycle_date=day_for(dawn).local_date,
        dawn=dawn,
        dusk=dawn + timedelta(seconds=120),
        next_dawn=dawn + timedelta(seconds=240),
        sunrise=dawn,
        sunset=dawn + timedelta(seconds=120),
        allocation=allocate_frames(120, 120),
        config_hash="0" * 64,
    )


def east_worker(staging: Path, db: AsyncEngine, publisher: Publisher) -> Worker:
    config = PipelineConfig(
        camera="skycam_east",
        staging=staging,
        expected=Expected("skycam_east", 1000, 0, W, H),
        recipe=Recipe(),
        region=REGION,
    )
    return Worker(config, db, publisher, AggregateWeather(db))


def east_frames(staging: Path, dawn: datetime) -> None:
    synthetic.write_chunks(
        staging,
        "skycam_east",
        [
            synthetic.Frame(
                int(dawn.timestamp() + s) * synthetic.NS, synthetic.jpeg(synthetic.sky(W, H, s))
            )
            for s in range(240)
        ],
        geometry=(W, H),
    )


async def start_segments(db: AsyncEngine, cycle: SolarCycle, now: datetime) -> None:
    async with db.begin() as connection:
        await schedule.freeze(connection, SITE, [cycle])
        await schedule.periodic(connection, now)
    await run_jobs(db, schedule.FINALIZE_KIND, schedule.finalize_job)


async def video_sidecar_keogram(admin: AsyncEngine, kind: str) -> Any:
    found = await rows(
        admin,
        """SELECT m.sidecar FROM weather.video v
           JOIN weather.publication_asset pa ON pa.publication_id=v.publication_id
             AND pa.role='sidecar'
           JOIN weather.media_asset m ON m.id=pa.asset_id
           WHERE v.camera_id='skycam_east' AND v.segment=:kind""",
        kind=kind,
    )
    return json.loads(bytes(found[0].sidecar))["keogram"]


@pytest.mark.parametrize(
    ("pinned", "configured", "revive"),
    [
        (REGION, CHANGED, False),
        (REGION, REGION.model_copy(update={"version": "renamed"}), True),
        (CHANGED, REGION, True),  # configuration rollback with the compatible reader
    ],
)
def test_zero_bin_pin_survives_restart(
    pinned: Region, configured: Region, revive: bool, tmp_path: Path
) -> None:
    async def check() -> None:
        admin, db = engine(), engine("weather_worker")
        try:
            now = datetime.now(UTC).replace(microsecond=0)
            await start_segments(db, past_cycle(now), now)
            day, night = await schedule.active(db, "skycam_east", now)
            async with db.begin() as connection:
                await write_bins(connection, day.job, pinned, [], None)
            if revive:
                async with admin.begin() as connection:
                    await connection.execute(
                        text("UPDATE weather.keogram SET state='unavailable',"
                             "reason='deadline_missed' WHERE segment_id=:id"),
                        {"id": day.id},
                    )
            restarted = Keograms(db, Publisher(db, {}), configured, asyncio.get_running_loop())
            stage = restarted.stage
            assert stage is not None
            rgb = synthetic.sky(W, H, 42)
            for row in (day, night):
                await restarted.prepare(row)
            for row, expected in ((day, pinned), (night, configured)):
                t = Fraction(row.job.starts_at.timestamp()) + 1
                frame = Candidate(t, t, t, "verified", 0, "a", tmp_path, "x", "0" * 64, 1)
                stage.frame(row.job, frame, rgb)
                await asyncio.to_thread(stage.commit, row.job, 0, 60)
                stored, = await load_bins(db, row.id)
                assert stored.strip == column(rgb, expected)
                status, = await rows(
                    admin, "SELECT state,region FROM weather.keogram WHERE segment_id=:id",
                    id=row.id,
                )
                assert (status.state, status.region) == ("pending", expected.record())
            # Even reusing the version cannot slip a different crop past the write guard.
            other = pinned.model_copy(update={"x": (1, 4)})
            async with db.begin() as connection:
                await write_bins(connection, day.job, other, [], None)
            failed, = await rows(
                admin, "SELECT state,reason FROM weather.keogram WHERE segment_id=:id", id=day.id
            )
            assert (failed.state, failed.reason) == ("failed", "region_changed")
            assert len(await load_bins(db, day.id)) == 1
            # Lost metadata must never cause surviving strips to be relabeled.
            async with admin.begin() as connection:
                await connection.execute(
                    text("UPDATE weather.keogram SET region=NULL,region_version=NULL "
                         "WHERE segment_id=:id"), {"id": night.id},
                )
            async with db.begin() as connection:
                await write_bins(connection, night.job, pinned, [], None)
            invalid, = await rows(
                admin, "SELECT reason,region FROM weather.keogram WHERE segment_id=:id",
                id=night.id,
            )
            assert (invalid.reason, invalid.region) == ("region_changed", None)
        finally:
            await admin.dispose()
            await db.dispose()

    asyncio.run(check())


def test_keograms_publish_after_their_videos_and_drop_their_bins(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    cycle = past_cycle(now)
    east_frames(tmp_path, cycle.dawn)

    async def check() -> None:
        admin, worker_db, api = engine(), engine("weather_worker"), engine("weather_api")
        buckets = stores()
        try:
            await start_segments(worker_db, cycle, now)
            # Stop after one durable daytime block. Reopen with different coordinates.
            first = east_worker(tmp_path, worker_db, Publisher(worker_db, buckets))
            first.keograms = Keograms(
                worker_db, first.publisher, REGION, asyncio.get_running_loop()
            )
            day, night = await schedule.active(worker_db, "skycam_east", now)
            renderer = first.renderer(day)
            assert await asyncio.to_thread(renderer.advance, Fraction(now.timestamp()), limit=1)
            assert not renderer.complete
            before = await rows(admin, "SELECT bin,strip FROM weather.keogram_bin")
            assert before and all(len(b.strip) == 3 * H for b in before)
            seen: list[int] = []
            original = write_bins

            async def counting(*args: Any, **kwargs: Any) -> None:
                await original(*args, **kwargs)
                job, region, samples = args[1:4]
                expected = REGION if job.kind == "daytime" else CHANGED
                assert region == expected
                assert all(len(sample.strip) == 3 * expected.height for sample in samples)
                found = await rows(admin, "SELECT count(*) AS n FROM weather.keogram_bin")
                seen.append(found[0].n)

            import weather.pipeline.keogram_publish as module

            module.write_bins = counting  # type: ignore[assignment]
            try:
                restarted = east_worker(tmp_path, worker_db, Publisher(worker_db, buckets))
                restarted.config = replace(restarted.config, region=CHANGED)
                await restarted.step(now)
            finally:
                module.write_bins = original
            # Bins streamed in before each block was durable (two segments, 60-frame blocks).
            assert seen and max(seen) > 0
            keograms = {
                r.kind: r
                for r in await rows(
                    admin,
                    "SELECT s.kind,k.* FROM weather.keogram k JOIN weather.segment s "
                    "ON s.id=k.segment_id WHERE s.camera_id='skycam_east'",
                )
            }
            assert set(keograms) == {"daytime", "overnight"}
            for row, expected in ((day, REGION), (night, CHANGED)):
                stored = keograms[row.job.kind]
                assert stored.segment_id == row.id and stored.region == expected.record()
            for kind, row in keograms.items():
                # 120 one-second captures across 1,440 bins: observed bins, explicit gaps.
                assert (row.state, row.reason, row.observed) == ("partial", "gaps", 120), kind
                assert row.video_synced
                ends = cycle.dusk if kind == "daytime" else cycle.next_dawn
                assert row.public_not_before == max(ends, row.capture_upper_bound) + timedelta(
                    seconds=630
                )
            # The segment's bins are gone once the PNG and thumbnail committed and read back.
            assert (await rows(admin, "SELECT count(*) AS n FROM weather.keogram_bin"))[0].n == 0
            assets = await rows(
                admin,
                "SELECT p.product_key,pa.role,m.class,m.width,m.height,m.public_not_before "
                "FROM weather.publication p JOIN weather.publication_asset pa "
                "ON pa.publication_id=p.id JOIN weather.media_asset m ON m.id=pa.asset_id "
                "WHERE p.product='keogram' ORDER BY 1,2",
            )
            roles = {(a.product_key.split("/")[1], a.role): a for a in assets}
            assert set(roles) == {
                (kind, role)
                for kind in ("daytime", "overnight")
                for role in ("keogram", "keogram_thumb", "sidecar")
            }
            assert (roles[("daytime", "keogram")].width, roles[("daytime", "keogram")].height) == (
                1440,
                H,
            )
            assert roles[("daytime", "keogram_thumb")].width == 360
            assert roles[("overnight", "keogram")].height == CHANGED.height
            # The video published first with its keogram pending; a sidecar revision follows.
            history = await rows(
                admin,
                "SELECT product_key,string_agg(state,',' ORDER BY revision) AS states "
                "FROM weather.publication WHERE product='video' GROUP BY 1",
            )
            assert {h.states for h in history} == {"published,published"}
            for kind in ("daytime", "overnight"):
                assert await video_sidecar_keogram(admin, kind) == {
                    "state": "partial",
                    "reason": "gaps",
                }
            async with api.connect() as connection:
                public = list(
                    await connection.execute(
                        text(
                            "SELECT segment,state,image_asset_id,thumbnail_asset_id,"
                            "sidecar_asset_id,observed,gaps,video_id FROM public_api.keograms "
                            "WHERE camera_id='skycam_east'"
                        )
                    )
                )
                videos = list(
                    await connection.execute(
                        text(
                            "SELECT segment,keogram_state,keogram_asset_id,"
                            "keogram_thumb_asset_id,poster_small_asset_id FROM public_api.videos"
                        )
                    )
                )
            assert {(p.segment, p.state, p.observed) for p in public} == {
                ("daytime", "partial", 120),
                ("overnight", "partial", 120),
            }
            assert all(p.image_asset_id and p.thumbnail_asset_id and p.video_id for p in public)
            assert {(v.keogram_state, v.keogram_asset_id is not None) for v in videos} == {
                ("partial", True)
            }
            # The catalog's thumbnails: the keogram's 360 px thumbnail and the 480 px poster.
            thumbs = {p.segment: p.thumbnail_asset_id for p in public}
            assert all(v.keogram_thumb_asset_id == thumbs[v.segment] for v in videos)
            assert all(v.poster_small_asset_id is not None for v in videos)
            # A second pass has nothing left to do.
            await east_worker(tmp_path, worker_db, Publisher(worker_db, buckets)).step(now)
            assert (
                await rows(admin, "SELECT count(*) AS n FROM weather.publication")
            )[0].n == len(history) * 2 + 2
        finally:
            for store in buckets.values():
                await store.aclose()
            await admin.dispose()
            await worker_db.dispose()
            await api.dispose()

    asyncio.run(check())


class KeogramFails(Publisher):
    async def publish(self, product: Any, **kwargs: Any) -> Any:
        if product.kind == "keogram":
            raise RuntimeError("injected keogram failure")
        return await super().publish(product, **kwargs)


def test_a_failed_keogram_leaves_its_video_published(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    cycle = past_cycle(now)
    east_frames(tmp_path, cycle.dawn)

    async def check() -> None:
        admin, worker_db, api = engine(), engine("weather_worker"), engine("weather_api")
        buckets = stores()
        try:
            await start_segments(worker_db, cycle, now)
            worker = east_worker(tmp_path, worker_db, KeogramFails(worker_db, buckets))
            for attempt in range(3):  # every attempt fails; the third is final
                await worker.step(now + timedelta(minutes=2 * attempt))
            states = await rows(
                admin,
                "SELECT k.state,k.reason,k.attempts FROM weather.keogram k JOIN weather.segment s "
                "ON s.id=k.segment_id WHERE s.camera_id='skycam_east'",
            )
            assert {(s.state, s.reason, s.attempts) for s in states} == {
                ("failed", "publish_failed", 3)
            }
            assert (await rows(admin, "SELECT count(*) AS n FROM weather.keogram_bin"))[0].n == 240
            await worker.step(now + timedelta(minutes=10))
            assert await due(worker_db, "skycam_east") == []
            async with api.connect() as connection:
                videos = list(
                    await connection.execute(
                        text("SELECT state,keogram_state,native_asset_id FROM public_api.videos")
                    )
                )
                keograms = list(
                    await connection.execute(
                        text(
                            "SELECT state,reason,image_asset_id FROM public_api.keograms "
                            "WHERE camera_id='skycam_east'"
                        )
                    )
                )
            assert {(v.state, v.keogram_state, v.native_asset_id is not None) for v in videos} == {
                ("published", "failed", True)
            }
            assert {tuple(k) for k in keograms} == {("failed", "publish_failed", None)}
            for kind in ("daytime", "overnight"):
                assert await video_sidecar_keogram(admin, kind) == {
                    "state": "failed",
                    "reason": "publish_failed",
                }
            segments = await rows(
                admin, "SELECT state FROM weather.segment WHERE camera_id='skycam_east'"
            )
            assert {s.state for s in segments} == {"published"}
        finally:
            for store in buckets.values():
                await store.aclose()
            await admin.dispose()
            await worker_db.dispose()
            await api.dispose()

    asyncio.run(check())


async def assert_keogram_metadata_embargo(
    db: AsyncEngine,
    segment_id: UUID,
    segment_end: datetime,
    embargo: datetime,
    assets: dict[str, UUID],
) -> None:
    """Exercise the installed metadata view's own guards with an injected query clock."""
    async with db.connect() as connection:
        await connection.execute(text("SET LOCAL search_path = pg_catalog"))
        # This fixture has no videos, so the view's LEFT JOIN public_api.videos is
        # deterministically empty, independent of that view's own clock predicates.
        videos = await connection.execute(text("SELECT count(*) FROM weather.video"))
        assert videos.scalar_one() == 0
        definition = (
            await connection.execute(text("SELECT pg_get_viewdef('public_api.keograms'::regclass)"))
        ).scalar_one()
        fixed, replacements = re.subn(
            r"(?:pg_catalog\.)?(?:clock_timestamp|now)\(\)",
            "CAST(:as_of AS timestamptz)",
            # Deparsed SQL may contain literal colons as well as PostgreSQL casts.
            # Escape them for text() before inserting our own bind parameters.
            str(definition).rstrip("; \n").replace(":", r"\:"),
        )
        assert replacements > 0
        # Deliberately make these three synthetic assets eligible in this read-only
        # query. Otherwise the nested asset guard could hide a missing metadata guard.
        # The installed asset predicate has its own fixed-clock boundary test in
        # test_media_integration.assert_embargo_boundary. No view or row is changed.
        assert "weather.visible_asset" in fixed
        fixed = fixed.replace("weather.visible_asset", "weather.media_asset")
        query = text(
            "SELECT state,image_asset_id,thumbnail_asset_id,sidecar_asset_id,observed,gaps "
            f"FROM ({fixed}) AS metadata WHERE id=:id"
        )
        assert set(query.compile().params) == {"id", "as_of"}
        segment_guard = segment_end + timedelta(seconds=630)
        assert segment_guard < embargo
        pending = [("pending", None, None, None, None, None)]
        published = [
            (
                "published",
                assets["keogram"],
                assets["keogram_thumb"],
                assets["sidecar"],
                1440,
                [],
            )
        ]
        for instant, expected in (
            (segment_guard - timedelta(microseconds=1), []),
            (segment_guard, pending),
            (embargo - timedelta(microseconds=1), pending),
            (embargo, published),
        ):
            result = await connection.execute(query, {"id": segment_id, "as_of": instant})
            assert [tuple(row) for row in result] == expected, instant


def test_keogram_publication_uses_its_newest_bin_embargo() -> None:
    # Fixed source times: publication must preserve this guard regardless of when
    # the test runs. The installed metadata view is checked with a bound clock below.
    dawn = datetime(2026, 10, 23, 15, tzinfo=UTC)
    newest_upper = dawn + timedelta(seconds=144 + 120)
    cycle = SolarCycle(
        cycle_date=day_for(dawn).local_date,
        dawn=dawn,
        dusk=dawn + timedelta(seconds=144),
        next_dawn=dawn + timedelta(seconds=400),
        sunrise=dawn,
        sunset=dawn + timedelta(seconds=144),
        allocation=allocate_frames(144, 256),
        config_hash="0" * 64,
    )

    async def check() -> None:
        admin, worker_db = engine(), engine("weather_worker")
        buckets = stores()
        try:
            async with worker_db.begin() as connection:
                await schedule.freeze(connection, SITE, [cycle])
            segment = (
                await rows(
                    admin,
                    "SELECT * FROM weather.segment WHERE camera_id='skycam_east' "
                    "AND kind='daytime'",
                )
            )[0]
            job = schedule.SegmentJob(
                "skycam_east",
                segment.cycle_date,
                "daytime",
                segment.revision,
                segment.starts_at,
                segment.ends_at,
                segment.frames,
            )
            start = int(segment.starts_at.timestamp()) * 1_000_000
            # Every 0.1 s bin observed; the newest capture's upper bound is after the end.
            upper_last = int(newest_upper.timestamp()) * 1_000_000
            samples = [
                Sample(
                    b,
                    0,
                    start + b * 100_000 + 50_000,
                    f"c{b}",
                    upper_last if b == 1439 else start + b * 100_000 + 60_000,
                    None,
                    bytes([b % 256] * (H * 3)),
                )
                for b in range(1440)
            ]
            async with worker_db.begin() as connection:
                await write_bins(connection, job, REGION, samples, None)
                await connection.execute(
                    text("UPDATE weather.segment SET finalized_at=clock_timestamp() WHERE id=:id"),
                    {"id": segment.id},
                )
            keograms = Keograms(
                worker_db, Publisher(worker_db, buckets), REGION, asyncio.get_running_loop()
            )
            # Exercise publication itself. The scheduler and public views have
            # separate clock contracts; neither decides these stored timestamps.
            pending = await due(worker_db, "skycam_east")
            assert len(pending) == 1 and pending[0].segment_id == segment.id
            expected = datetime(2026, 10, 23, 15, 14, 54, tzinfo=UTC)
            assert await keograms.finish(pending[0]) == ("published", None, expected)
            published = await rows(
                admin,
                "SELECT m.id,m.class AS asset_class,m.public_not_before,m.bytes,m.sha256,"
                "m.object_key,m.sidecar,pa.role,p.public_not_before AS publication_embargo "
                "FROM weather.publication p "
                "JOIN weather.publication_asset pa ON pa.publication_id=p.id "
                "JOIN weather.media_asset m ON m.id=pa.asset_id WHERE p.product='keogram'",
            )
            assert len(published) == 3
            assert len({item.id for item in published}) == 3
            assert {(item.role, item.asset_class) for item in published} == {
                ("keogram", "keogram"),
                ("keogram_thumb", "keogram"),
                ("sidecar", "sidecar"),
            }
            assembled = assemble(samples, H)
            expected_images = {"keogram": assembled.png, "keogram_thumb": assembled.thumbnail}
            for item in published:
                assert item.public_not_before == item.publication_embargo == expected
                size, digest, data = await buckets[MEDIA_BUCKET].read(item.object_key, keep=True)
                assert data is not None
                assert size == item.bytes == len(data)
                assert digest == item.sha256 == hashlib.sha256(data).hexdigest()
                if item.role == "sidecar":
                    assert data == bytes(item.sidecar)
                    document = json.loads(data)
                    assert document["public_not_before"] == expected.isoformat()
                    assert document["coverage"] == {
                        "observed": 1440,
                        "missing": 0,
                        "fraction": 1.0,
                        "gaps": [],
                    }
                else:
                    assert data == expected_images[item.role]
            state = (
                await rows(
                    admin,
                    "SELECT state,observed,capture_upper_bound,public_not_before "
                    "FROM weather.keogram WHERE segment_id=:id",
                    id=segment.id,
                )
            )[0]
            assert tuple(state) == ("published", 1440, newest_upper, expected)
            await assert_keogram_metadata_embargo(
                admin,
                segment.id,
                segment.ends_at,
                expected,
                {item.role: item.id for item in published},
            )
        finally:
            for store in buckets.values():
                await store.aclose()
            await admin.dispose()
            await worker_db.dispose()

    asyncio.run(check())


def test_bin_merge_keeps_the_best_capture_and_superseded_segments_fail(tmp_path: Path) -> None:
    """`write_bins` merges by (distance, capture time, capture ID): a worse sample never replaces
    a better one, whichever block (or re-render) delivers it. A superseded segment's keogram
    fails but retains its bins for recovery."""
    now = datetime.now(UTC).replace(microsecond=0)
    cycle = past_cycle(now)

    async def check() -> None:
        admin, worker_db = engine(), engine("weather_worker")
        try:
            async with worker_db.begin() as connection:
                await schedule.freeze(connection, SITE, [cycle])
            segment = (
                await rows(
                    admin,
                    "SELECT * FROM weather.segment WHERE camera_id='skycam_east' "
                    "AND kind='daytime'",
                )
            )[0]
            job = schedule.SegmentJob(
                "skycam_east",
                segment.cycle_date,
                "daytime",
                segment.revision,
                segment.starts_at,
                segment.ends_at,
                segment.frames,
            )
            start = int(segment.starts_at.timestamp()) * 1_000_000

            def sample(distance: int, offset_us: int, capture_id: str, value: int) -> Sample:
                captured = start + offset_us
                return Sample(5, distance, captured, capture_id, captured + 1, None,
                              bytes([value]) * (H * 3))

            async def write(*samples: Sample) -> Any:
                # Each call is one block's commit; bin 5 spans all of them.
                for item in samples:
                    async with worker_db.begin() as connection:
                        await write_bins(connection, job, REGION, [item], None)
                return (
                    await rows(
                        admin,
                        "SELECT distance,capture_id,strip FROM weather.keogram_bin "
                        "WHERE segment_id=:id AND bin=5",
                        id=segment.id,
                    )
                )[0]

            kept = await write(sample(10, 300, "w1", 1), sample(2, 400, "b", 2),
                               sample(5, 500, "w2", 3))
            assert (kept.distance, kept.capture_id, bytes(kept.strip)[:1]) == (2, "b", b"\x02")
            # Equal distance: the earlier capture; equal time too: the lower ID (C collation).
            kept = await write(sample(2, 350, "z", 4), sample(2, 350, "a10", 5),
                               sample(2, 350, "a9", 6))
            assert (kept.capture_id, bytes(kept.strip)[:1]) == ("a10", b"\x05")
            # A clock correction supersedes the segment: stop retrying but retain its bins.
            async with admin.begin() as connection:
                await connection.execute(
                    text("UPDATE weather.segment SET current=false WHERE id=:id"),
                    {"id": segment.id},
                )
            keograms = Keograms(
                worker_db, Publisher(worker_db, {}), REGION, asyncio.get_running_loop()
            )
            await keograms.sweep("skycam_east", now)
            state = (
                await rows(
                    admin, "SELECT state,reason FROM weather.keogram WHERE segment_id=:id",
                    id=segment.id,
                )
            )[0]
            assert (state.state, state.reason) == ("failed", "superseded")
            assert (
                await rows(
                    admin, "SELECT count(*) AS n FROM weather.keogram_bin WHERE segment_id=:id",
                    id=segment.id,
                )
            )[0].n == 1
        finally:
            await admin.dispose()
            await worker_db.dispose()

    asyncio.run(check())


def test_late_finalization_and_five_store_failures_retain_then_publish_bins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    cycle = past_cycle(now - timedelta(hours=13))

    async def check() -> None:
        admin, worker_db = engine(), engine("weather_worker")
        buckets = stores()
        try:
            async with worker_db.begin() as connection:
                await schedule.freeze(connection, SITE, [cycle])
            segment = (await rows(
                admin, "SELECT * FROM weather.segment WHERE camera_id='skycam_east' "
                "AND kind='daytime'",
            ))[0]
            job = schedule.SegmentJob(
                "skycam_east", segment.cycle_date, "daytime", segment.revision,
                segment.starts_at, segment.ends_at, segment.frames,
            )
            captured = int(segment.starts_at.timestamp()) * 1_000_000
            sample = Sample(0, 0, captured, "late-capture", captured, None, bytes(H * 3))
            async with worker_db.begin() as connection:
                await write_bins(connection, job, REGION, [sample], None)
            class LostAcknowledgement(Publisher):
                lost = False

                async def publish(self, product: Any, **kwargs: Any) -> Any:
                    committed = await super().publish(product, **kwargs)
                    if product.kind == "keogram" and not self.lost:
                        self.lost = True
                        raise TimeoutError("commit acknowledgement lost")
                    return committed

            publisher = LostAcknowledgement(worker_db, buckets)

            def keograms() -> Keograms:
                return Keograms(worker_db, publisher, REGION, asyncio.get_running_loop())

            assert now - segment.ends_at > timedelta(hours=13)
            await keograms().sweep("skycam_east", now)
            assert await due(worker_db, "skycam_east") == []
            assert (await rows(admin, "SELECT count(*) AS n FROM weather.keogram_bin"))[0].n == 1
            async with worker_db.begin() as connection:
                await connection.execute(
                    text("UPDATE weather.segment SET finalized_at=clock_timestamp() WHERE id=:id"),
                    {"id": segment.id},
                )

            original = ObjectStore.head
            failures = 0

            async def flaky_head(store: ObjectStore, key: str) -> Any:
                nonlocal failures
                if failures < 5:
                    failures += 1
                    raise StoreError("head", 503)
                return await original(store, key)

            monkeypatch.setattr(ObjectStore, "head", flaky_head)
            for attempt in range(5):
                # A restart loses the in-memory backoff, not the pending data or revision.
                await keograms().sweep("skycam_east", now + timedelta(minutes=attempt))
                row = (await rows(
                    admin, "SELECT state,attempts,expected_revision FROM weather.keogram "
                    "WHERE segment_id=:id", id=segment.id,
                ))[0]
                assert (row.state, row.attempts, row.expected_revision) == ("pending", 0, 0)
                assert (await rows(
                    admin, "SELECT count(*) AS n FROM weather.keogram_bin",
                ))[0].n == 1
            await keograms().sweep("skycam_east", now + timedelta(minutes=5))
            assert failures == 5
            # The commit succeeded, but its acknowledgement was lost. Retain the bins
            # until a restarted publisher reads back the same revision successfully.
            assert publisher.lost
            assert (await rows(admin, "SELECT count(*) AS n FROM weather.keogram_bin"))[0].n == 1
            await keograms().sweep("skycam_east", now + timedelta(minutes=6))
            row = (await rows(
                admin, "SELECT state,observed,attempts FROM weather.keogram WHERE segment_id=:id",
                id=segment.id,
            ))[0]
            assert (row.state, row.observed, row.attempts) == ("partial", 1, 0)
            assert (await rows(admin, "SELECT count(*) AS n FROM weather.keogram_bin"))[0].n == 0
            published = await rows(
                admin, "SELECT p.revision,pa.role FROM weather.publication p "
                "JOIN weather.publication_asset pa ON pa.publication_id=p.id "
                "JOIN public_api.assets a ON a.id=pa.asset_id WHERE p.product='keogram'",
            )
            assert {(r.revision, r.role) for r in published} == {
                (1, role) for role in ("keogram", "keogram_thumb", "sidecar")
            }
        finally:
            for store in buckets.values():
                await store.aclose()
            await admin.dispose()
            await worker_db.dispose()

    asyncio.run(check())


@pytest.mark.parametrize("terminal", [False, True])
def test_keogram_retry_batches_do_not_starve_newer_work(terminal: bool) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    start = now.date() - timedelta(days=17)

    async def check() -> None:
        admin, worker_db = engine(), engine("weather_worker")
        attempted: set[Any] = set()

        class Failing(Keograms):
            async def process(self, item: Due) -> None:
                attempted.add(item.segment_id)
                raise StoreError("head", 503)

        try:
            async with worker_db.begin() as connection:
                await schedule.freeze(connection, SITE, [
                    solar_cycle(start + timedelta(days=n), SITE) for n in range(16)
                ])
                # The sixteen oldest unfinished rows must not enter the limited batch.
                await connection.execute(text(
                    "UPDATE weather.segment SET finalized_at=clock_timestamp() "
                    "WHERE camera_id='skycam_east' AND cycle_date >= :cutoff"
                ), {"cutoff": start + timedelta(days=8)})
                if terminal:
                    # The same fairness is needed when only the video sidecar is failing.
                    await connection.execute(text(
                        "UPDATE weather.keogram SET state='failed',reason='publish_failed'"
                    ))
            keograms = Failing(
                worker_db, Publisher(worker_db, {}), REGION, asyncio.get_running_loop(),
            )
            await keograms.sweep("skycam_east", now)
            assert len(attempted) == 12
            # Even during the old batch's backoff, all four newer rows are reached.
            await keograms.sweep("skycam_east", now + timedelta(seconds=10))
            assert len(attempted) == 16
            assert {
                r.attempts for r in await rows(admin, "SELECT attempts FROM weather.keogram")
            } == {0}
        finally:
            await admin.dispose()
            await worker_db.dispose()

    asyncio.run(check())


@pytest.mark.parametrize("reason", ["region_config", "withdrawn", "rollback_retained"])
def test_terminal_keograms_keep_bins_and_leave_the_retry_queue(reason: str) -> None:
    from weather.publish import catalog

    now = datetime.now(UTC).replace(microsecond=0)

    class WithdrawnPublisher(Publisher):
        async def publish(self, product: Any, **kwargs: Any) -> Any:
            raise catalog.Withdrawn()

    async def check() -> None:
        admin, worker_db = engine(), engine("weather_worker")
        try:
            async with worker_db.begin() as connection:
                await schedule.freeze(connection, SITE, [past_cycle(now)])
            segment = (await rows(
                admin, "SELECT * FROM weather.segment WHERE camera_id='skycam_east' "
                "AND kind='daytime'",
            ))[0]
            job = schedule.SegmentJob(
                "skycam_east", segment.cycle_date, "daytime", segment.revision,
                segment.starts_at, segment.ends_at, segment.frames,
            )
            captured = int(segment.starts_at.timestamp()) * 1_000_000
            samples = [Sample(0, 0, captured, "retained", captured, None, bytes(H * 3))]
            async with worker_db.begin() as connection:
                await write_bins(connection, job, REGION, samples, None)
                await connection.execute(
                    text("UPDATE weather.segment SET finalized_at=clock_timestamp() WHERE id=:id"),
                    {"id": segment.id},
                )
                if reason == "rollback_retained":
                    # Existing schema/terminal state: legacy workers only sync the sidecar.
                    await connection.execute(text(
                        "UPDATE weather.keogram SET state='failed',reason='rollback_retained',"
                        "video_synced=false WHERE segment_id=:id"
                    ), {"id": segment.id})
                    # A block retried by an older writer must not reopen a protected row.
                    await write_bins(connection, job, REGION, samples, None)
            keograms = Keograms(
                worker_db, WithdrawnPublisher(worker_db, {}),
                None if reason == "region_config" else REGION, asyncio.get_running_loop(),
            )
            await keograms.sweep("skycam_east", now)
            row = (await rows(
                admin, "SELECT state,reason,attempts,video_synced FROM weather.keogram "
                "WHERE segment_id=:id", id=segment.id,
            ))[0]
            assert row.state == ("unavailable" if reason == "withdrawn" else "failed")
            assert (row.reason, row.attempts, row.video_synced) == (reason, 0, True)
            assert await due(worker_db, "skycam_east") == []
            assert (await rows(admin, "SELECT count(*) AS n FROM weather.keogram_bin"))[0].n == 1
            assert await rows(admin, "SELECT id FROM weather.publication") == []
        finally:
            await admin.dispose()
            await worker_db.dispose()

    asyncio.run(check())
