# SPDX-License-Identifier: MIT
"""Bounded history reads: lanes, the per-visitor limit, the short queue and one deadline."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry
from weather.api import build_app
from weather.api.admission import Admission, Busy
from weather.api.cursors import CursorCodec
from weather.api.models import AggregateQuery
from weather.api.registry import PublicError
from weather.api.service import WeatherService
from weather.api.source import SourceUnavailable, WeatherReader

END = datetime(2026, 7, 1, 6, tzinfo=UTC)


class SlowReader:
    """Long windows hang until released; short ones answer at once."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.deadlines: list[float] = []

    async def aggregates(
        self, source: Any, bins: Any, *, deadline: float, **_: Any
    ) -> tuple[list[Any], list[Any]]:
        self.deadlines.append(deadline)
        if bins.end - bins.start > timedelta(days=62):
            await self.release.wait()
        return [], []

    async def imported(self) -> None:
        return None


def service(reader: Any, **limits: Any) -> tuple[WeatherService, CollectorRegistry]:
    registry = CollectorRegistry()
    weather = WeatherService(
        reader, CursorCodec(b"k" * 64), registry=registry, admission=Admission(**limits)
    )
    return weather, registry


def query(days: int, metrics: tuple[str, ...] = ("temperature",)) -> AggregateQuery:
    return AggregateQuery(
        start=END - timedelta(days=days),
        end=END,
        metrics=list(metrics),
        statistics=["mean"],
        resolution="day",
    )


def refused(registry: CollectorRegistry, reason: str) -> float | None:
    return registry.get_sample_value("weather_api_history_refusals_total", {"reason": reason})


@pytest.mark.parametrize("one_address", [True, False])
def test_ten_slow_callers_do_not_block_an_eleventh_cheap_one(one_address: bool) -> None:
    async def scenario() -> None:
        reader = SlowReader()
        weather, registry = service(reader, wait_seconds=0.2)
        slow = [
            asyncio.create_task(
                weather.aggregates(query(365), "192.0.2.1" if one_address else f"192.0.2.{n}")
            )
            for n in range(1, 11)
        ]
        await asyncio.sleep(0)
        started = time.monotonic()
        result = await weather.aggregates(query(1), "198.51.100.7")
        assert result.items and time.monotonic() - started < 0.1
        await asyncio.sleep(0.3)  # the queue empties by refusal, never by waiting on
        reader.release.set()
        done = await asyncio.gather(*slow, return_exceptions=True)
        busy = [e for e in done if isinstance(e, PublicError) and e.code == "busy"]
        running = 1 if one_address else 2
        assert len(busy) == 10 - running and len(reader.deadlines) == running + 1
        assert refused(registry, "client_limit") == (1 if one_address else 0)
        assert refused(registry, "wait") == 8

    asyncio.run(scenario())


def test_the_queue_is_bounded_and_a_freed_slot_goes_to_the_first_that_fits() -> None:
    async def scenario() -> None:
        admission = Admission(slots=2, heavy=1, queue=2)
        order: list[str] = []

        async def read(name: str, heavy: bool, hold: asyncio.Event) -> None:
            async with admission.enter(None, heavy=heavy):
                order.append(name)
                await hold.wait()

        first, rest = asyncio.Event(), asyncio.Event()
        tasks = [asyncio.create_task(read("heavy 1", True, rest))]
        tasks.append(asyncio.create_task(read("cheap 1", False, first)))
        tasks.append(asyncio.create_task(read("heavy 2", True, rest)))
        tasks.append(asyncio.create_task(read("cheap 2", False, rest)))
        await asyncio.sleep(0)
        with pytest.raises(Busy, match="queue_full"):
            async with admission.enter(None, heavy=False):
                pass
        first.set()
        await asyncio.sleep(0.01)
        assert order == ["heavy 1", "cheap 1", "cheap 2"]
        rest.set()
        await asyncio.gather(*tasks)
        assert order[-1] == "heavy 2"

    asyncio.run(scenario())


def test_a_cancelled_or_failed_read_gives_its_place_back() -> None:
    async def scenario() -> None:
        admission = Admission(slots=1, heavy=1)

        async def read() -> None:
            async with admission.enter("192.0.2.1", heavy=False):
                await asyncio.sleep(60)

        running, waiting = asyncio.create_task(read()), asyncio.create_task(read())
        await asyncio.sleep(0)
        waiting.cancel()
        running.cancel()
        await asyncio.gather(running, waiting, return_exceptions=True)
        with pytest.raises(RuntimeError):
            async with admission.enter("192.0.2.1", heavy=False):
                raise RuntimeError
        async with asyncio.timeout(1), admission.enter("192.0.2.1", heavy=False):
            pass

    asyncio.run(scenario())


def test_a_third_year_view_waits_for_its_turn() -> None:
    """At a tenth of the real times: a year read takes about 4 s."""

    async def scenario() -> None:
        admission = Admission()
        scale = 0.1
        admission._wait_seconds *= scale

        async def year() -> None:
            async with admission.enter(None, heavy=True):
                await asyncio.sleep(4.5 * scale)

        await asyncio.gather(year(), year(), year())

    asyncio.run(scenario())


def test_the_deadline_ends_a_request_wherever_it_hangs() -> None:
    class Hangs(SlowReader):
        async def observations(self, *_: Any, **__: Any) -> Any:
            await asyncio.sleep(60)

        async def imported(self) -> None:
            await asyncio.sleep(60)

        async def history_start(self, _now: datetime) -> None:
            await asyncio.sleep(60)

    weather, registry = service(Hangs(), total_seconds=0.05)
    client = TestClient(build_app(weather))
    for operation, path in (
        ("aggregates", "aggregates?resolution=3600&metrics=temperature&statistics=mean"),
        ("observations", "observations?metrics=temperature"),
        ("almanac", "almanac?product=rain_day"),
    ):
        window = "&start=2026-06-30T06:00:00Z&end=2026-07-01T06:00:00Z"
        assert client.get(f"/api/v1/weather/{path}{window}").status_code == 503
        name, labels = "weather_api_db_errors_total", {"operation": operation}
        assert registry.get_sample_value(name, labels) == 1


def test_every_statement_of_a_request_shares_one_deadline() -> None:
    async def scenario() -> None:
        reader = SlowReader()
        weather, _ = service(reader)
        await weather.aggregates(query(1, ("temperature", "humidity", "station_pressure")))
        assert len(reader.deadlines) == 3 and len(set(reader.deadlines)) == 1
        assert reader.deadlines[0] - time.monotonic() <= 11

        class Spent(WeatherReader):
            async def _run(self, *_: Any, **__: Any) -> Any:
                raise AssertionError("no statement starts after the deadline")

        weather.reader = Spent(None)  # type: ignore[arg-type]
        with pytest.raises(SourceUnavailable):
            await weather.reader.aggregates(
                None,  # type: ignore[arg-type]
                None,  # type: ignore[arg-type]
                cap=timedelta(0),
                wind=False,
                rose=False,
                deadline=time.monotonic() - 1,
            )

    asyncio.run(scenario())


def test_a_refusal_is_a_429_problem_and_too_much_history_a_400() -> None:
    weather, _ = service(SlowReader(), slots=0, queue=0)
    client = TestClient(build_app(weather))
    window = "start=2026-06-30T06:00:00Z&end=2026-07-01T06:00:00Z&resolution=3600"
    for path in (
        f"aggregates?{window}&metrics=temperature&statistics=mean",
        "observations?start=2026-07-01T00:00:00Z&end=2026-07-01T06:00:00Z&metrics=temperature",
        "almanac?product=rain_day&start=2026-06-30T06:00:00Z&end=2026-07-01T06:00:00Z",
    ):
        response = client.get(f"/api/v1/weather/{path}")
        assert response.status_code == 429 and response.json()["code"] == "busy"
        assert response.headers["retry-after"] == "1"
    metrics = "&".join(f"metrics={name}" for name in ("temperature", "humidity", "wind_gust"))
    response = client.get(
        "/api/v1/weather/aggregates?start=2025-07-01T06:00:00Z&end=2026-07-01T06:00:00Z"
        f"&resolution=day&statistics=max&{metrics}"
    )
    assert response.status_code == 400 and response.json()["code"] == "range_too_large"
