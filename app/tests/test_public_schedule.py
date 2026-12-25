# SPDX-License-Identifier: MIT
"""Everything published about sun times and segments is calculated for the public point.

The history below is what a synthetic station would have stored: cycles planned for its own
position, one cycle that joins the two schedules, then cycles on the public schedule.
"""

import asyncio
import base64
import json
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
import weather.api as api_module
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry
from test_media_origin import FakeBody, call
from weather.ai.analyze import coverage_record
from weather.ai.windows import hour_windows
from weather.api import build_app, read_site
from weather.api.cursors import CursorCodec
from weather.api.events import published_segments, video_links
from weather.api.keograms import DatabaseSource as KeogramSource
from weather.api.search import Filters, SearchSession, _hit
from weather.api.service import WeatherService
from weather.api.source import WeatherReader
from weather.api.timelapses import Catalog, DatabaseSource, TimelapseCursor
from weather.config import Settings
from weather.media.catalog import media_routes
from weather.media.origin import MediaMetrics, MediaOrigin, Representation
from weather.media.sidecar import SidecarResolver, public_document
from weather.pipeline import schedule as pipeline_schedule
from weather.timemodel import (
    PublicSchedule,
    ScheduleError,
    Segment,
    SiteConfig,
    SolarCycle,
    public_site,
    solar_cycle,
)
from weather.timemodel.public import PUBLIC_LATITUDE, PUBLIC_LONGITUDE

KEY = b"k" * 32
FIRST = date(2026, 1, 1)
PLANNED, DAYS = 70, 100
# Synthetic stations on either side of the public point.
NORTH = SiteConfig(latitude=PUBLIC_LATITUDE + 0.21, longitude=PUBLIC_LONGITUDE - 0.17)
SOUTH = SiteConfig(latitude=PUBLIC_LATITUDE - 0.18, longitude=PUBLIC_LONGITUDE + 0.2)
CAMERA = "skycam_east"
PUBLIC = PublicSchedule()


def identity(*parts: object) -> UUID:
    return uuid5(NAMESPACE_URL, "/".join(map(str, parts)))


@cache
def stored_cycles(site: SiteConfig) -> tuple[SolarCycle, ...]:
    cycles: list[SolarCycle] = []
    for n in range(DAYS):
        day = FIRST + timedelta(days=n)
        cycle = solar_cycle(day, site if n < PLANNED else public_site(site))
        if n == PLANNED:
            cycle = pipeline_schedule.anchored(cycle, cycles[-1].next_dawn)
        cycles.append(cycle)
    return tuple(cycles)


def stored_segments(site: SiteConfig) -> Iterator[Segment]:
    for cycle in stored_cycles(site):
        yield from cycle.segments


def video_sidecar(segment: Segment) -> dict[str, Any]:
    frames, step = segment.frame_count, segment.frame_map.source_step
    seconds = int((segment.end - segment.start).total_seconds())
    return {
        "schema_version": 1,
        "camera": CAMERA,
        "cycle_date": segment.cycle_date.isoformat(),
        "segment": segment.kind,
        "label": segment.label,
        "source_interval": {"start": segment.start.isoformat(), "end": segment.end.isoformat()},
        "public_not_before": (segment.end + timedelta(seconds=631)).isoformat(),
        "time_map": {
            "frames": frames, "fps": 60, "timescale": 60000, "sample_ticks": 1000,
            "terminal_ticks": frames * 1000,
            "source_step_seconds": {"numerator": step.numerator, "denominator": step.denominator},
        },
        "coverage": {
            "slots": {"expected": seconds // 2, "accepted": seconds // 2, "fraction": 1.0},
            "exposure": {
                "threshold": "0.9", "rendered": frames - 40, "fill": "fill/v1",
                "gaps": [[100, 120], [frames - 20, frames]],
                "filled": [{"first": 100, "last": 120, "mode": "held"}],
                "frames": [1.0] * frames,
            },
        },
        "renditions": [{"role": "native", "width": 64, "height": 32, "frames": frames}],
        "provenance": {
            "inputs": seconds // 2,
            "mezzanine_builds": [{"encoder": "x", "image": "y", "first": 0, "last": frames}],
        },
        "weather": {
            "interval": {"start": segment.start.isoformat(), "end": segment.end.isoformat()},
            "items": [{"metric": "temperature", "value": 1.5, "evidence_count": seconds // 60}],
        },
        "keogram": {"state": "published", "reason": None},
    }


def keogram_sidecar(segment: Segment) -> dict[str, Any]:
    step = segment.frame_map.source_step * segment.frame_count / 1440
    length = segment.end - segment.start
    return {
        "schema_version": 1,
        "product": "keogram",
        "camera": CAMERA,
        "cycle_date": segment.cycle_date.isoformat(),
        "segment": segment.kind,
        "source_interval": {"start": segment.start.isoformat(), "end": segment.end.isoformat()},
        "public_not_before": (segment.end + timedelta(seconds=631)).isoformat(),
        "bins": {
            "count": 1440,
            "step_seconds": {"numerator": step.numerator, "denominator": step.denominator},
        },
        "coverage": {"observed": 1440, "missing": 0, "fraction": 1.0, "gaps": []},
        "captures": [
            (segment.start + length * (2 * i + 1) / 2880).isoformat() for i in range(1440)
        ],
        "lineage_sha256": "a" * 64,
    }


class Rows:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def __iter__(self) -> Iterator[Any]:
        for row in self.rows:
            yield type("Record", (), {**row, "_mapping": row})()

    def mappings(self) -> Rows:
        return self

    def all(self) -> list[dict[str, Any]]:
        return self.rows


class Stored:
    """The public views over the stored history, answering the readers' own statements."""

    def __init__(self, site: SiteConfig) -> None:
        self.videos, self.keograms, self.documents = [], [], []
        self.analyses: dict[UUID, dict[str, Any]] = {}
        self.sidecars: dict[UUID, bytes] = {}
        for segment in stored_segments(site):
            name = (segment.cycle_date, segment.kind)
            video, keogram = identity("video", *name), identity("keogram", *name)
            own = {
                "camera_id": CAMERA, "cycle_date": segment.cycle_date, "segment": segment.kind,
                "starts_at": segment.start, "ends_at": segment.end, "state": "published",
                "reason": None, "revision": 1,
                "committed_at": segment.end + timedelta(minutes=40),
            }
            assets = {
                f"{role}_asset_id": identity(role, *name)
                for role in (
                    "native", "web", "mobile", "poster", "sidecar", "keogram", "poster_small",
                    "keogram_thumb",
                )
            }
            self.videos.append({
                **own, **assets, "id": video, "frames": segment.frame_count,
                "withdrawn": False, "keogram_state": "published",
            })
            self.keograms.append({
                **own, "id": keogram, "image_asset_id": identity("keogram", *name),
                "thumbnail_asset_id": identity("keogram_thumb", *name),
                "sidecar_asset_id": identity("ksidecar", *name), "observed": 1440, "gaps": [],
                "lineage_sha256": "a" * 64, "region_version": "r1", "video_id": video,
                "video_state": "published", "video_starts_at": segment.start,
                "video_ends_at": segment.end, "video_frames": segment.frame_count,
            })
            for role, document in (
                ("sidecar", video_sidecar(segment)), ("ksidecar", keogram_sidecar(segment)),
            ):
                self.sidecars[identity(role, *name)] = json.dumps(document).encode()
            windows = hour_windows(segment.start, segment.end, segment.frame_count)
            # The cut-short first and last hours and one in the middle are gaps.
            reviewed = {w.index for w in windows[1:-1] if w.start.hour != 20}
            self.analyses[video] = {
                "video_id": video, "state": "complete", "reason": None, "stale": False,
                "revision": 1, "revision_state": "complete", "refresh": "full",
                "model_route": "route", "model": "llm.model", "prompt_sha256": "a" * 64,
                "schema_sha256": "b" * 64, "summary": "Clear.", "claims": [], "limitations": [],
                "evidence_count": 6000 + len(windows),
                "inputs": {"frames": 8 * len(reviewed) + 3, "keogram": True},
                "coverage": coverage_record(
                    {"starts_at": segment.start, "ends_at": segment.end}, windows, reviewed
                ),
                "generated_at": datetime(2026, 6, 1, tzinfo=UTC),
            }
            base = {
                "video_id": video, "camera_id": CAMERA, "segment": segment.kind,
                "video_start": segment.start, "video_end": segment.end, "media_revision": 1,
                "analysis_mode": "visual", "poster_asset_id": None,
                "text": "Observed conditions: Clear.",
            }
            self.documents.append({
                **base, "id": identity("document", *name), "kind": "video",
                "source_start": segment.start, "source_end": segment.end,
                "media_start_seconds": 0.0,
            })
            hour = 20 if segment.kind == "daytime" else 5
            middle = next(w for w in windows if w.start.hour == hour)
            for position, window in (("first", windows[0]), ("middle", middle),
                                     ("last", windows[-1])):
                self.documents.append({
                    **base, "id": identity("window", position, *name), "kind": "window",
                    "source_start": window.start, "source_end": window.end,
                    "media_start_seconds": float(window.pts[0]),
                })

    # The parts of an async engine and connection that the readers use.
    @asynccontextmanager
    async def connect(self) -> Any:
        yield self

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self

    async def execute(self, statement: Any, params: Any = None) -> Rows:
        sql, params = str(statement), params or {}
        if params.keys() == {"now"}:
            return Rows([{"first": datetime(2026, 1, 1, tzinfo=UTC)}])
        if "public_api.assets" in sql:
            return Rows([
                {
                    "id": item, "class": "sidecar" if item in self.sidecars else "video",
                    "content_type": "x/y", "bytes": len(self.sidecars.get(item, b"12345")),
                    "width": None, "height": None,
                }
                for item in params["ids"]
            ])
        if "public_api.video_analyses" in sql:
            return Rows([self.analyses[item] for item in params["ids"]])
        if "public_api.video_editorial" in sql or sql.startswith("SET"):
            return Rows([])
        if "public_api.keograms" in sql:
            return Rows([r for r in self.keograms if r["cycle_date"] == params["cycle_date"]])
        if "public_api.search_documents" in sql:
            found = [r for r in self.documents if r["kind"] == "video"]
            if "ids" in params:
                found = [r for r in self.documents if r["id"] in params["ids"]]
            else:
                found = [
                    r for r in found
                    if r["source_end"] > params["start"] and r["source_start"] < params["end"]
                ]
            return Rows(found)
        assert "public_api.videos" in sql
        found = sorted(
            self.videos, key=lambda r: (r["cycle_date"], r["segment"], r["id"]), reverse=True
        )
        if "after_id" in params:
            after = (params["after_date"], params["after_segment"], params["after_id"])
            found = [r for r in found if (r["cycle_date"], r["segment"], r["id"]) < after]
        if "end" in params:
            found = [
                r for r in found
                if r["starts_at"] < params["end"] and r["ends_at"] > params["start"]
            ]
        return Rows(found[: params.get("limit", len(found))])


def site_file(site: SiteConfig, directory: Path) -> Path:
    path = directory / "site.json"
    path.write_text(json.dumps({"latitude": site.latitude, "longitude": site.longitude}))
    return path


@cache
def _published(site: SiteConfig, directory: Path) -> dict[str, Any]:
    """Every public answer over the whole history, as a client reads it."""
    observer = read_site(site_file(site, directory))
    schedule = PublicSchedule(observer)
    stored = cast(Any, Stored(site))
    service = WeatherService(
        WeatherReader(stored, schedule=schedule), CursorCodec(KEY), site=observer
    )

    async def resolve(item: UUID) -> Representation | None:
        data = stored.sidecars.get(item)
        return data and Representation(
            locator=f"sidecar/{item}.json", length=len(data), sha256="0" * 64,
            content_type="application/json",
        )

    class Store:
        @asynccontextmanager
        async def open(self, found: Representation, first: int, last: int) -> Any:
            body = FakeBody(stored.sidecars[UUID(found.locator[8:-5])], chunk=65536)
            async with body.open(found, first, last) as chunks:
                yield chunks

    store = Store()
    origin = MediaOrigin(
        media_routes(SidecarResolver(resolve, store, schedule), resolve),
        store, MediaMetrics(CollectorRegistry()),
    )
    app = build_app(service, None, origin)
    app.state.timelapses = Catalog(DatabaseSource(stored, schedule), TimelapseCursor(KEY))
    app.state.keograms = KeogramSource(stored, schedule)
    client = TestClient(app)

    def get(path: str, **params: Any) -> Any:
        response = client.get(path, params=params)
        assert response.status_code == 200, (path, response.text)
        return response.json()

    result: dict[str, Any] = {"videos": [], "cursors": [], "keograms": [], "sidecars": []}
    page = get("/api/v1/timelapses")
    while True:
        result["videos"] += page["items"]
        if page["next_cursor"] is None:
            break
        payload = page["next_cursor"].split(".")[0]
        result["cursors"].append(
            json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        )
        page = get("/api/v1/timelapses", cursor=page["next_cursor"])
    for n in range(DAYS):
        items = get("/api/v1/keograms", cycle_date=str(FIRST + timedelta(days=n)))["items"]
        result["keograms"] += items
        result["sidecars"] += [get(item["sidecar"]["url"]) for item in items]
    result["sidecars"] += [get(item["sidecar"]["url"]) for item in result["videos"]]
    result["astronomy"] = get(
        "/api/v1/weather/almanac", product="astronomy",
        start="2026-01-01T07:00:00Z", end="2026-03-01T07:00:00Z",
    )["items"]

    async def read() -> None:
        session = SearchSession(stored, time.monotonic() + 3600, schedule)
        hits = await session.hydrate([row["id"] for row in stored.documents])
        result["hits"] = [
            _hit(1, row, ()).model_dump(mode="json")
            for row in sorted(hits, key=lambda r: str(r["id"]))
        ]
        reader, links = service.reader, []
        for segment in stored_segments(site):
            # An event across the middle of every segment and one across every boundary.
            middle = datetime.combine(segment.cycle_date, datetime.min.time(), UTC)
            middle += timedelta(hours=19 if segment.kind == "daytime" else 30)
            edge = PUBLIC.segment(segment.cycle_date, segment.kind).end
            for start, end in (
                (middle, middle + timedelta(hours=1)),
                (edge - timedelta(hours=1), edge + timedelta(hours=1)),
                (edge - timedelta(minutes=2), edge),
            ):
                found = published_segments(cast(Any, await reader.segments(start, end)))
                links += [
                    link.model_dump(mode="json")
                    for link in video_links(start, end, cast(Any, CAMERA), found)
                ]
        result["links"] = links

    asyncio.run(read())
    return result


@pytest.fixture(scope="module")
def directory(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("sites")


def test_public_answers_are_the_same_for_both_stations(directory: Path) -> None:
    north, south = _published(NORTH, directory), _published(SOUTH, directory)
    assert len(north["videos"]) == len(north["keograms"]) == 2 * DAYS
    for name, items in north.items():
        if name in {"videos", "keograms"}:
            for a, b in zip(items, south[name], strict=True):
                # A commit time is kept to the hour while the segment is an older one.
                late = datetime.fromisoformat(a["updated_at"]) - datetime.fromisoformat(
                    b["updated_at"]
                )
                assert late in (timedelta(hours=-1), timedelta(0), timedelta(hours=1))
                assert {**a, "updated_at": None} == {**b, "updated_at": None}
        else:
            assert items == south[name], name


def test_sun_times_are_those_of_the_public_point(directory: Path) -> None:
    shown = _published(NORTH, directory)
    for item in [*shown["videos"], *shown["keograms"], *shown["sidecars"]]:
        segment = PUBLIC.segment(date.fromisoformat(item["cycle_date"]), item["segment"])
        interval = item["source_interval"]
        assert datetime.fromisoformat(interval["start"]) == segment.start
        assert datetime.fromisoformat(interval["end"]) == segment.end
    assert len(shown["astronomy"]) == 59
    for item in shown["astronomy"]:
        cycle = solar_cycle(date.fromisoformat(item["local_date"]), public_site(None))
        for name, key in (
            ("dawn", "civil_dawn"), ("sunrise", "sunrise"), ("sunset", "sunset"),
            ("dusk", "civil_dusk"),
        ):
            assert datetime.fromisoformat(item[key]) == getattr(cycle, name)


def test_older_films_keep_consistent_public_fields(directory: Path) -> None:
    shown = _published(NORTH, directory)
    by_url = {f"/media/{identity('sidecar', *k)}": k for k in (
        (s.cycle_date, s.kind) for s in stored_segments(NORTH))}
    films = {(i["cycle_date"], i["segment"]): i for i in shown["videos"]}
    for document in shown["sidecars"][2 * DAYS :]:
        film = films[document["cycle_date"], document["segment"]]
        assert film["sidecar"]["url"] in by_url
        frames, step = document["time_map"]["frames"], document["time_map"]["source_step_seconds"]
        start, end = (datetime.fromisoformat(document["source_interval"][k])
                      for k in ("start", "end"))
        micros = (end - start) // timedelta(microseconds=1)
        assert frames == film["allocated_frames"] == len(document["coverage"]["exposure"]["frames"])
        assert step["numerator"] * 10**6 * frames == micros * step["denominator"]
        assert document["coverage"]["exposure"]["gaps"] == [[100, 120], [frames - 20, frames]] or (
            document["coverage"]["exposure"]["gaps"][-1][1] == frames
        )
        assert datetime.fromisoformat(document["public_not_before"]) >= end + timedelta(seconds=630)
        coverage = film["analysis"]["coverage"]
        assert coverage["expected_seconds"] == (end - start).total_seconds()
        assert 0 < coverage["windows_reviewed"] < coverage["windows_total"] <= 25
        assert 0 < coverage["reviewed_seconds"] < coverage["expected_seconds"]
    assert all(set(cursor) == {"f", "d", "s", "i"} for cursor in shown["cursors"])
    assert shown["cursors"]


def test_a_sidecar_on_the_public_schedule_is_served_byte_for_byte() -> None:
    segment = PUBLIC.segment(date(2026, 3, 20), "overnight")
    for document in (video_sidecar(segment), keogram_sidecar(segment)):
        assert public_document(document, PUBLIC) is document
    # Same bounds, but frames allocated in a cycle that began on the older schedule.
    joined = video_sidecar(replace(segment, frame_count=segment.frame_count - 3))
    assert public_document(joined, PUBLIC)["time_map"]["frames"] == segment.frame_count


def test_a_first_sidecar_without_filled_ranges_is_served() -> None:
    document = video_sidecar(next(iter(stored_segments(NORTH))))
    for name in ("fill", "filled"):
        del document["coverage"]["exposure"][name]
    public = public_document(document, PUBLIC)
    assert public["source_interval"] != document["source_interval"]
    assert "filled" not in public["coverage"]["exposure"]


def test_sidecar_responses_have_ranges_and_fail_closed() -> None:
    item = identity("one")
    old = next(iter(stored_segments(NORTH)))

    def origin(data: bytes, body: bool = True) -> MediaOrigin:
        async def resolve(_: UUID) -> Representation:
            return Representation(
                locator="sidecar/x.json", length=len(data), sha256="0" * 64,
                content_type="application/json",
            )

        store = FakeBody(data, chunk=65536) if body else None
        return MediaOrigin(
            media_routes(SidecarResolver(resolve, store, PUBLIC), resolve),
            store, MediaMetrics(CollectorRegistry()),
        )

    stored = json.dumps(video_sidecar(old)).encode()
    whole = asyncio.run(call(origin(stored), f"/media/{item}"))
    assert whole.status == 200 and whole.header("content-length") == str(len(whole.body))
    assert whole.header("etag") != '"' + "0" * 64 + '"'
    assert old.start.isoformat().encode() not in whole.body
    part = asyncio.run(
        call(origin(stored), f"/media/{item}", headers=[("range", "bytes=5-20")])
    )
    assert (part.status, part.body) == (206, whole.body[5:21])
    head = asyncio.run(call(origin(stored), f"/media/{item}", method="HEAD"))
    assert head.header("content-length") == str(len(whole.body)) and head.body == b""
    for broken in (b"not json", b"[]", b"{}", b'{"cycle_date":"2026-01-01","segment":"noon"}'):
        assert asyncio.run(call(origin(broken), f"/media/{item}")).status == 404
    assert asyncio.run(call(origin(stored, body=False), f"/media/{item}")).status == 503


def test_search_bounds_select_by_public_boundaries() -> None:
    stored = cast(Any, Stored(NORTH))
    session = SearchSession(stored, time.monotonic() + 3600, PUBLIC)
    segments = {
        identity("video", d, k): PUBLIC.segment(d, k)
        for d, k in ((s.cycle_date, s.kind) for s in stored_segments(NORTH))
    }

    async def check() -> None:
        for day in (3, PLANNED - 1, PLANNED, PLANNED + 5):
            for segment in stored_cycles(NORTH)[day].segments:
                public = PUBLIC.segment(segment.cycle_date, segment.kind)
                for edge in {segment.start, public.start}:
                    for seconds in (-90, -1, 0, 1, 90):
                        at = edge + timedelta(seconds=seconds)
                        for start, end in (
                            (at, at + timedelta(days=1)), (at - timedelta(days=1), at),
                            (at, at + timedelta(seconds=5)),
                        ):
                            rows = await session.videos(Filters(start, end), 1000)
                            assert {row["video_id"] for row in rows} == {
                                video for video, s in segments.items()
                                if s.end > start and s.start < end
                            }

    asyncio.run(check())


def test_the_app_and_the_scheduler_use_the_public_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private = replace(NORTH, dawn_offset_seconds=60, dusk_offset_seconds=-30)
    public = public_site(private)
    assert public_site(public) == public and public.config_hash != private.config_hash
    assert (public.dawn_offset_seconds, public.dusk_offset_seconds) == (60, -30)
    with pytest.raises(ScheduleError):
        PUBLIC.segment(FIRST, "noon")

    path = site_file(NORTH, tmp_path)
    assert read_site(path) == public_site(None)
    monkeypatch.setattr("weather.db.connection.create_database_engine", lambda **_: object())
    monkeypatch.setattr(api_module, "read_cursor_key", lambda: KEY)
    monkeypatch.setattr(api_module, "media_store", lambda: None)
    settings = Settings(public_origin=cast(Any, "https://weather.example"))
    app = api_module.create_app(settings, CollectorRegistry())
    for reader in (
        app.state.timelapses.source, app.state.keograms, app.state.weather.reader,
        app.state.search.reader,
    ):
        assert isinstance(reader._schedule, PublicSchedule)
    assert isinstance(
        next(r for r in app.state.media.routes if r.label == "media").resolve, SidecarResolver
    )

    planned: list[Any] = []

    async def freeze(_: Any, site: SiteConfig, cycles: Any) -> int:
        planned.append((site, cycles))
        return 0

    class Context:
        job = type("Job", (), {"payload": {"start": "2026-03-01"}})

        async def commit(self, write: Any) -> None:
            await write(None)

    monkeypatch.setenv("WEATHER_SITE_FILE", str(path))
    monkeypatch.setattr(pipeline_schedule, "freeze", freeze)
    asyncio.run(pipeline_schedule.schedule_job(cast(Any, Context())))
    [(site, cycles)] = planned
    assert site == public_site(None)
    assert cycles[0] == solar_cycle(date(2026, 3, 1), public_site(None))
