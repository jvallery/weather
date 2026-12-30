# SPDX-License-Identifier: MIT
"""A database that vanishes without closing its connections, against real PostgreSQL.

A relay in front of the disposable server stops passing bytes on the connections it already has
and leaves their sockets open, as a lost node does. New connections still work, as they do
once another instance has taken over.
"""

import asyncio
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine
from weather import api
from weather.ai import runner as intel_module
from weather.api.source import SourceUnavailable, WeatherReader
from weather.db.connection import create_database_engine
from weather.editorial.api import EditorialService, Unavailable
from weather.pipeline import schedule
from weather.pipeline import worker as worker_module
from weather.pipeline.intake import Expected
from weather.pipeline.recipe import Recipe
from weather.pipeline.summary import AggregateWeather
from weather.pipeline.worker import PipelineConfig, Worker
from weather.publish.publisher import Publisher
from weather.scheduler import runner as scheduler_module
from weather.scheduler.registry import Registry

pytestmark = pytest.mark.integration
ANSWER_SECONDS = 1.0
# One answer (1 s), one bounded close (2 s) and a wide margin for a contended runner.
RECOVERY_SECONDS = 20.0


class Relay:
    def __init__(self, socket: str) -> None:
        self.socket = socket
        self.flowing: list[asyncio.Event] = []
        self.accepted = 0

    def silence(self) -> None:
        """Stop answering on every connection made so far, without closing any."""
        for flowing in self.flowing:
            flowing.clear()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.accepted += 1
        flowing = asyncio.Event()
        flowing.set()
        self.flowing.append(flowing)
        up_reader, up_writer = await asyncio.open_unix_connection(self.socket)

        async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            with suppress(OSError):
                while data := await source.read(65536):
                    if flowing.is_set():  # otherwise swallowed: acknowledged, never answered
                        target.write(data)
                        await target.drain()

        try:
            async with asyncio.TaskGroup() as group:
                up = group.create_task(copy(reader, up_writer))
                down = group.create_task(copy(up_reader, writer))
                await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
                up.cancel()
                down.cancel()
        finally:
            up_writer.close()
            writer.close()


@asynccontextmanager
async def relayed(
    monkeypatch: pytest.MonkeyPatch,
    *,
    answer: float | None = ANSWER_SECONDS,
    pool_size: int = 5,
    make: Callable[[], AsyncEngine] | None = None,
) -> AsyncIterator[tuple[AsyncEngine, Relay]]:
    if os.environ.get("WEATHER_CI_IN_CLUSTER") != "1":
        pytest.fail("Integration requires in-cluster CI")
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"])
    directory = Path(str(url.query.get("host", "")))
    if url.database != "weather_ci" or not directory.parent.name.startswith("weather-schema-ci."):
        pytest.fail("Integration requires its disposable socket-only database")
    relay = Relay(str(directory / ".s.PGSQL.5432"))
    server = await asyncio.start_server(relay.serve, "127.0.0.1")
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv(
        "WEATHER_CI_DATABASE_URL",
        f"postgresql+asyncpg://weather_worker@127.0.0.1:{port}/{url.database}",
    )
    engine = (
        make()
        if make is not None
        else create_database_engine(pool_size=pool_size, command_timeout=answer)
    )
    try:
        yield engine, relay
    finally:
        with suppress(TimeoutError):
            async with asyncio.timeout(10):
                await engine.dispose()
        server.close()


async def one(engine: AsyncEngine) -> int:
    async with engine.connect() as connection:
        return int((await connection.execute(text("SELECT 1"))).scalar_one())


async def fill(engine: AsyncEngine, size: int) -> None:
    connections = [await engine.connect() for _ in range(size)]
    for connection in connections:
        await connection.execute(text("SELECT 1"))
        await connection.close()


def test_silent_pooled_connections_are_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        async with relayed(monkeypatch) as (engine, relay):
            await fill(engine, 5)
            assert relay.accepted == 5
            relay.silence()
            started = time.monotonic()
            # More callers than connections: the last ones also wait for the pool.
            async with asyncio.timeout(RECOVERY_SECONDS):
                assert await asyncio.gather(*(one(engine) for _ in range(8))) == [1] * 8
            assert time.monotonic() - started >= ANSWER_SECONDS  # they really were silent
            started = time.monotonic()
            await asyncio.gather(*(one(engine) for _ in range(5)))
            assert time.monotonic() - started < ANSWER_SECONDS

    asyncio.run(scenario())


def test_one_silent_answer_replaces_the_whole_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        answer = 6 * ANSWER_SECONDS
        async with relayed(monkeypatch, answer=answer) as (engine, relay):
            await fill(engine, 5)
            relay.silence()
            started = time.monotonic()
            for _ in range(6):
                assert await one(engine) == 1
            # One wait for an answer, then up to 2 s to close each of the five. Without the
            # pool-wide reset every idle connection would cost a wait of its own (30 s).
            assert time.monotonic() - started < 4.5 * answer

    asyncio.run(scenario())


def test_silence_in_a_statement_also_replaces_the_idle_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        answer = 6 * ANSWER_SECONDS
        async with relayed(monkeypatch, answer=answer) as (engine, relay):
            await fill(engine, 5)
            with pytest.raises(TimeoutError):
                async with engine.connect() as connection:
                    await connection.execute(text("SELECT 1"))
                    relay.silence()
                    await connection.execute(text("SELECT 2"))
            started = time.monotonic()
            # Closed (up to 2 s) and opened again, without a second wait for an answer.
            assert await asyncio.gather(*(one(engine) for _ in range(5))) == [1] * 5
            assert time.monotonic() - started < answer

    asyncio.run(scenario())


def test_silence_inside_a_transaction_ends_and_frees_the_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with relayed(monkeypatch, pool_size=1) as (engine, relay):

            async def interrupted() -> None:
                async with engine.begin() as connection:
                    await connection.execute(text("SELECT 1"))
                    relay.silence()
                    await connection.execute(text("SELECT 2"))

            async with asyncio.timeout(RECOVERY_SECONDS):
                failed = asyncio.create_task(interrupted())
                await asyncio.sleep(0.2)
                waiting = asyncio.create_task(one(engine))
                with pytest.raises(TimeoutError):
                    await failed
                assert await waiting == 1

    asyncio.run(scenario())


def test_a_lost_commit_answer_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        async with relayed(monkeypatch) as (engine, relay):
            async with asyncio.timeout(RECOVERY_SECONDS):
                with pytest.raises(TimeoutError):
                    async with engine.begin() as connection:
                        await connection.execute(text("SELECT 1"))
                        relay.silence()
                assert await one(engine) == 1

    asyncio.run(scenario())


def test_without_an_answer_limit_the_same_silence_never_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control: this is the fault the limit exists for."""

    async def scenario() -> None:
        async with relayed(monkeypatch, answer=None) as (engine, relay):
            await fill(engine, 1)
            relay.silence()
            waiting = asyncio.create_task(one(engine))
            done, _ = await asyncio.wait({waiting}, timeout=4 * ANSWER_SECONDS)
            assert not done
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)

    asyncio.run(scenario())


def test_long_work_between_statements_is_not_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        async with relayed(monkeypatch) as (engine, relay):
            async with engine.begin() as connection:
                before = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                await asyncio.sleep(2.5 * ANSWER_SECONDS)  # an encode or a slow share
                after = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            assert before == after
            assert relay.accepted == 1

    asyncio.run(scenario())


def test_the_pipeline_loop_goes_on_after_silence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker_module, "LOOP_SECONDS", 0.05)

    async def scenario() -> None:
        async with relayed(monkeypatch) as (engine, relay):
            passes = 0
            progressed = asyncio.Event()
            active = schedule.active

            async def counted(*arguments: Any) -> Any:
                nonlocal passes
                rows = await active(*arguments)
                passes += 1
                progressed.set()
                return rows

            monkeypatch.setattr(schedule, "active", counted)
            config = PipelineConfig(
                "skycam_west", tmp_path, Expected("skycam_west", 2000, 0, 32, 16), Recipe()
            )
            publisher = Publisher(engine, {})
            worker = Worker(config, engine, publisher, AggregateWeather(engine))
            worker.publisher = None  # type: ignore[assignment]  # no poster pass: no store here
            stop = asyncio.Event()
            async with asyncio.TaskGroup() as group:
                group.create_task(worker.run(stop))
                async with asyncio.timeout(RECOVERY_SECONDS):
                    await progressed.wait()
                    relay.silence()
                    for _ in range(3):
                        progressed.clear()
                        await progressed.wait()
                stop.set()
            assert passes >= 4

    asyncio.run(scenario())


def test_the_public_api_engine_reads_again_after_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "DATABASE_ANSWER_SECONDS", ANSWER_SECONDS)

    async def scenario() -> None:
        async with relayed(monkeypatch, make=api.public_engine) as (engine, relay):
            # The reader's own deadline is longer, so the engine's limit has to end the wait.
            reader = WeatherReader(engine, statement_ms=60_000)
            await fill(engine, 5)
            async with engine.begin() as connection:
                relay.silence()
                async with asyncio.timeout(RECOVERY_SECONDS):
                    with pytest.raises(TimeoutError):
                        await connection.execute(text("SELECT 1"))
            async with asyncio.timeout(RECOVERY_SECONDS):
                assert await asyncio.gather(*(reader.ping() for _ in range(5))) == [True] * 5
                with suppress(SourceUnavailable):
                    await reader.history_start(datetime.now(UTC))
                assert await one(engine) == 1

    asyncio.run(scenario())


def test_the_editor_engine_reads_again_after_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "DATABASE_ANSWER_SECONDS", ANSWER_SECONDS)

    async def scenario() -> None:
        async with relayed(monkeypatch, make=api.editor_engine) as (engine, relay):
            service = EditorialService(engine, cursor_key=b"k" * 64, profile_id="none")

            async def silenced(connection: Any) -> None:
                relay.silence()
                await connection.execute(text("SELECT 1"))

            await fill(engine, 2)
            async with asyncio.timeout(RECOVERY_SECONDS):
                with pytest.raises(Unavailable):
                    await service._run(silenced)
                assert await service.allowed("nobody", "none") is False

    asyncio.run(scenario())


@pytest.mark.parametrize("role", ["scheduler", "intel"])
def test_the_job_loops_claim_again_after_silence(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    module: Any = scheduler_module if role == "scheduler" else intel_module
    monkeypatch.setattr(module, "DATABASE_ANSWER_SECONDS", ANSWER_SECONDS)
    make = (
        scheduler_module.scheduler_engine if role == "scheduler" else intel_module.intel_engine
    )

    async def upkeep(*_: Any, **__: Any) -> None:
        """Only the claim touches the database here."""

    async def scenario() -> None:
        async with relayed(monkeypatch, make=make) as (engine, relay):
            claims = 0
            claimed = asyncio.Event()
            claim_job = scheduler_module.claim_job

            async def counted(*arguments: Any, **options: Any) -> Any:
                nonlocal claims
                job = await claim_job(*arguments, **options)
                claims += 1
                claimed.set()
                return job

            monkeypatch.setattr(module, "claim_job", counted)
            monkeypatch.setattr(module, "tick", upkeep)
            stop = asyncio.Event()
            if role == "scheduler":
                monkeypatch.setattr(module, "dispatch", upkeep)
                loop = scheduler_module.serve(engine, Registry(), stop)
            else:
                analyzer: Any = SimpleNamespace(profile_id="none", check_evidence=upkeep)
                loop = intel_module.serve(engine, Registry(), analyzer, stop)
            async with asyncio.TaskGroup() as group:
                group.create_task(loop)
                async with asyncio.timeout(RECOVERY_SECONDS):
                    await claimed.wait()
                    relay.silence()
                    for _ in range(2):
                        claimed.clear()
                        await claimed.wait()
                stop.set()
            assert claims >= 3

    asyncio.run(scenario())
