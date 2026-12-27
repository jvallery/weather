# SPDX-License-Identifier: MIT
"""Bounded API diagnostics preserve failure counts without disclosing driver details."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import asyncpg
import httpx2
import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_dbapi
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine
from weather.api import build_app
from weather.api.failures import READERS, REASONS, ReadFailures, failure_reason
from weather.api.keograms import DatabaseSource as KeogramSource
from weather.api.registry import PublicError
from weather.api.search import SearchReader
from weather.api.service import ApiMetrics
from weather.api.source import SourceUnavailable, WeatherReader
from weather.api.stills import CatalogUnavailable as StillsUnavailable
from weather.api.stills import DatabaseSource as StillSource
from weather.api.stills import StillQuery
from weather.api.timelapses import Catalog, CatalogQuery, CatalogUnavailable, TimelapseCursor
from weather.api.timelapses import DatabaseSource as TimelapseSource
from weather.logs import JsonFormatter

DAY = date(2026, 10, 1)
IDENTITY = UUID("00000000-0000-4000-8000-000000000001")
# Deliberately synthetic sensitive-looking values: none may appear in diagnostics.
DETAIL = "synthetic-driver-detail at postgresql://db.example.invalid/archive /private/example"
SQL = "SELECT synthetic_private_column FROM synthetic_private_table"


def wrapped(error: Exception, *, invalidated: bool = False) -> DBAPIError:
    return DBAPIError(
        SQL, {"synthetic_parameter": DETAIL}, error, connection_invalidated=invalidated
    )


def adapted(code: str) -> DBAPIError:
    error = AsyncAdapt_asyncpg_dbapi.Error(DETAIL)
    error.sqlstate = code
    return wrapped(error)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        pytest.param(TimeoutError(DETAIL), "timeout", id="deadline"),
        pytest.param(PoolTimeout(DETAIL), "pool", id="pool-checkout"),
        pytest.param(ConnectionResetError(DETAIL), "connection", id="socket"),
        pytest.param(wrapped(ConnectionResetError(DETAIL)), "connection", id="wrapped-socket"),
        pytest.param(wrapped(TimeoutError(DETAIL)), "timeout", id="wrapped-deadline"),
        pytest.param(asyncpg.QueryCanceledError(DETAIL), "timeout", id="statement-timeout"),
        pytest.param(asyncpg.LockNotAvailableError(DETAIL), "timeout", id="lock-timeout"),
        pytest.param(asyncpg.TooManyConnectionsError(DETAIL), "pool", id="server-pool"),
        pytest.param(
            asyncpg.ConnectionDoesNotExistError(DETAIL), "connection", id="driver-connection"
        ),
        pytest.param(
            wrapped(asyncpg.QueryCanceledError(DETAIL)), "timeout", id="sqlalchemy-timeout"
        ),
        pytest.param(adapted("57014"), "timeout", id="adapter-statement-timeout"),
        pytest.param(adapted("55P03"), "timeout", id="adapter-lock-timeout"),
        pytest.param(adapted("53300"), "pool", id="adapter-pool"),
        pytest.param(adapted("08006"), "connection", id="adapter-connection"),
        pytest.param(adapted("57P01"), "connection", id="admin-shutdown"),
        pytest.param(adapted("57P02"), "connection", id="crash-shutdown"),
        pytest.param(adapted("57P03"), "connection", id="cannot-connect-now"),
        pytest.param(
            wrapped(RuntimeError(DETAIL), invalidated=True), "connection", id="invalidated"
        ),
        pytest.param(adapted("23505"), "other", id="other-sqlstate"),
        pytest.param(RuntimeError(DETAIL), "other", id="other-exception"),
        pytest.param(
            RuntimeError("timeout connection pool " + DETAIL), "other", id="no-text-guess"
        ),
    ],
)
def test_reason_and_json_log_never_disclose_driver_details(
    error: Exception, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    failures = ReadFailures(CollectorRegistry())
    assert failure_reason(error) == reason
    with caplog.at_level(logging.WARNING, logger="weather.api.reads"):
        failures.record("weather", error)
    records = [record for record in caplog.records if record.name == "weather.api.reads"]
    assert len(records) == 1
    encoded = JsonFormatter("api").format(records[0])
    document = json.loads(encoded)
    assert set(document) == {
        "ts", "level", "component", "logger", "msg", "event", "reader", "reason"
    }
    assert document | {"ts": None} == {
        "ts": None,
        "level": "warning",
        "component": "api",
        "logger": "weather.api.reads",
        "msg": "api_read_failed",
        "event": "api_read_failed",
        "reader": "weather",
        "reason": reason,
    }
    assert records[0].exc_info is None and records[0].stack_info is None
    for private in (DETAIL, SQL, "synthetic_parameter", "example.invalid", "/private/example"):
        assert private not in encoded
    assert nonzero_counts(failures) == {("weather", reason): 1}


def counts(failures: ReadFailures) -> dict[tuple[str, str], float]:
    samples = [sample for metric in failures.total.collect() for sample in metric.samples]
    assert all(set(sample.labels) == {"reader", "reason"} for sample in samples)
    values = {
        (sample.labels["reader"], sample.labels["reason"]): sample.value
        for sample in samples
        if sample.name == "weather_api_read_failures_total"
    }
    assert set(values) == {(reader, reason) for reader in READERS for reason in REASONS}
    return values


def nonzero_counts(failures: ReadFailures) -> dict[tuple[str, str], float]:
    return {labels: value for labels, value in counts(failures).items() if value}


def test_log_rate_limit_is_shared_per_reason_but_counts_every_reader_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = [0.0]
    failures = ReadFailures(CollectorRegistry(), clock=lambda: now[0])
    assert nonzero_counts(failures) == {}
    errors = {
        "timeout": TimeoutError(DETAIL),
        "pool": PoolTimeout(DETAIL),
        "connection": ConnectionResetError(DETAIL),
        "other": RuntimeError(DETAIL),
    }
    with caplog.at_level(logging.WARNING, logger="weather.api.reads"):
        for instant in (0.0, 59.999, 60.0):
            now[0] = instant
            for reader in READERS:
                for error in errors.values():
                    failures.record(reader, error)
            records = [r for r in caplog.records if r.name == "weather.api.reads"]
            assert len(records) == (8 if instant == 60 else 4)
    assert counts(failures) == {(reader, reason): 3 for reader in READERS for reason in REASONS}
    documents = [json.loads(JsonFormatter("api").format(record)) for record in records]
    assert [document["reason"] for document in documents] == list(errors) * 2


class FailingEngine:
    """Fail either checkout or execution, including cancellation, without a real database."""

    def __init__(self, error: BaseException, stage: str) -> None:
        self.error, self.stage = error, stage
        self.invalidate = AsyncMock()

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[Any]:
        if self.stage == "connect":
            raise self.error
        yield self

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        yield

    async def execute(self, *args: Any, **kwargs: Any) -> None:
        if self.stage == "execute":
            raise self.error


READ_CALLS = [
    ("timelapses", "videos", (CatalogQuery(), None, None)),
    ("timelapses", "assets", ([IDENTITY],)),
    ("timelapses", "analyses", ([IDENTITY],)),
    ("timelapses", "editorials", ([IDENTITY],)),
    ("stills", "stills", (StillQuery(DAY, DAY),)),
    ("stills", "assets", ([IDENTITY],)),
    ("keograms", "keograms", (DAY, None, None)),
    ("keograms", "assets", ([IDENTITY],)),
    ("weather", "_run", ()),
    ("search", "session", ()),
]


async def read_once(
    reader: str, method: str, args: tuple[Any, ...], engine: FailingEngine, failures: ReadFailures
) -> None:
    database = cast(AsyncEngine, engine)
    if reader == "weather":
        await WeatherReader(database, failures=failures)._run([(SQL, {})], 100)
    elif reader == "search":
        async with SearchReader(database, failures=failures).session(1):
            pass
    else:
        sources = {
            "timelapses": TimelapseSource, "stills": StillSource, "keograms": KeogramSource
        }
        source: Any = sources[reader](database, failures=failures)
        await getattr(source, method)(*args)


@pytest.mark.parametrize(("reader", "method", "args"), READ_CALLS)
@pytest.mark.parametrize("stage", ["connect", "execute"])
def test_each_read_boundary_counts_a_wrapped_failure_exactly_once(
    reader: str, method: str, args: tuple[Any, ...], stage: str
) -> None:
    failures = ReadFailures(CollectorRegistry())
    engine = FailingEngine(adapted("57014"), stage)
    expected = {
        "weather": SourceUnavailable,
        "search": SourceUnavailable,
        "stills": StillsUnavailable,
    }.get(reader, CatalogUnavailable)
    with pytest.raises(expected) as caught:
        asyncio.run(read_once(reader, method, args, engine, failures))
    assert caught.value.__suppress_context__
    assert DETAIL not in str(caught.value) and SQL not in str(caught.value)
    assert nonzero_counts(failures) == {(reader, "timeout"): 1}
    if reader == "search" and stage == "execute":
        engine.invalidate.assert_awaited_once()


@pytest.mark.parametrize(("reader", "method", "args"), READ_CALLS)
@pytest.mark.parametrize("stage", ["connect", "execute"])
def test_cancellation_propagates_without_read_failures(
    reader: str, method: str, args: tuple[Any, ...], stage: str, caplog: pytest.LogCaptureFixture
) -> None:
    failures = ReadFailures(CollectorRegistry())
    error = asyncio.CancelledError()
    engine = FailingEngine(error, stage)
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(read_once(reader, method, args, engine, failures))
    assert caught.value is error
    assert nonzero_counts(failures) == {}
    assert not [record for record in caplog.records if record.name == "weather.api.reads"]
    if reader == "search" and stage == "execute":
        engine.invalidate.assert_awaited_once()


def test_search_session_counts_failure_from_its_yielded_body_once() -> None:
    failures = ReadFailures(CollectorRegistry())
    engine = FailingEngine(RuntimeError(), "body")

    async def run() -> None:
        async with SearchReader(cast(AsyncEngine, engine), failures=failures).session(1):
            raise wrapped(asyncpg.ConnectionDoesNotExistError(DETAIL))

    with pytest.raises(SourceUnavailable):
        asyncio.run(run())
    assert nonzero_counts(failures) == {("search", "connection"): 1}
    engine.invalidate.assert_awaited_once()


def test_search_exhausted_statement_budget_is_classified_and_sanitized() -> None:
    failures = ReadFailures(CollectorRegistry())
    engine = FailingEngine(RuntimeError(), "body")

    async def run() -> None:
        async with SearchReader(cast(AsyncEngine, engine), failures=failures).session(0) as session:
            await session.terms("synthetic query")

    with pytest.raises(SourceUnavailable):
        asyncio.run(run())
    assert nonzero_counts(failures) == {("search", "timeout"): 1}
    engine.invalidate.assert_awaited_once()


@pytest.mark.parametrize(
    "error", [PublicError("invalid_request", "Invalid query"), SourceUnavailable()]
)
def test_search_does_not_recount_public_or_already_translated_failures(error: Exception) -> None:
    failures = ReadFailures(CollectorRegistry())
    engine = FailingEngine(RuntimeError(), "body")

    async def run() -> None:
        async with SearchReader(cast(AsyncEngine, engine), failures=failures).session(1):
            raise error

    with pytest.raises(type(error)) as caught:
        asyncio.run(run())
    assert caught.value is error
    assert nonzero_counts(failures) == {}


def latency_counts(metrics: ApiMetrics) -> dict[tuple[str, str], float]:
    return {
        (sample.labels["route"], sample.labels["status"]): sample.value
        for metric in metrics.latency.collect()
        for sample in metric.samples
        if sample.name == "weather_api_request_duration_seconds_count"
    }


def get(app: Any, path: str, params: dict[str, str] | None = None) -> httpx2.Response:
    async def run() -> httpx2.Response:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://weather.example.invalid",
        ) as client:
            return await client.get(path, params=params)

    return asyncio.run(run())


@pytest.mark.parametrize("error_type", [RuntimeError, CatalogUnavailable])
@pytest.mark.parametrize(
    ("path", "route"),
    [("/api/v1/timelapses", "timelapses"), (f"/api/v1/timelapses/{IDENTITY}", "timelapse")],
)
def test_raised_catalog_handler_records_one_response_under_the_route_template(
    error_type: type[Exception], path: str, route: str
) -> None:
    app = build_app()
    source = SimpleNamespace(videos=AsyncMock(side_effect=error_type(DETAIL)))
    app.state.timelapses = Catalog(source, TimelapseCursor(b"k" * 64))
    response = get(app, path)
    status = 500 if error_type is RuntimeError else 503
    assert response.status_code == status
    if status == 503:
        assert response.json()["code"] == "unavailable"
    assert DETAIL not in response.text
    source.videos.assert_awaited_once()
    assert latency_counts(app.state.api_metrics) == {(route, str(status)): 1}


def test_missing_service_and_unknown_paths_have_bounded_metrics() -> None:
    app = build_app()
    requests = [
        ("/api/v1/weather/current", 503),
        ("/api/v1/timelapses", 503),
        (f"/api/v1/timelapses/{IDENTITY}", 503),
        (f"/api/v1/events/{IDENTITY}", 503),
        ("/synthetic-unmatched-path", 404),
        (f"/synthetic-unmatched-path/{IDENTITY}", 404),
    ]
    for path, status in requests:
        assert get(app, path).status_code == status
    assert latency_counts(app.state.api_metrics) == {
        ("current", "503"): 1,
        ("timelapses", "503"): 1,
        ("timelapse", "503"): 1,
        ("event", "503"): 1,
        ("unmatched", "404"): 2,
    }
    for metric in app.state.api_metrics.latency.collect():
        for sample in metric.samples:
            assert set(sample.labels) <= {"route", "status", "le"}
            assert all(
                "/" not in value and str(IDENTITY) not in value
                for value in sample.labels.values()
            )


@pytest.mark.parametrize(
    ("path", "params", "route"),
    [
        ("/api/v1/timelapses", {"month": "0000-01"}, "timelapses"),
        ("/api/v1/timelapses", {"cycle_date": "0000-01-01"}, "timelapses"),
        ("/api/v1/timelapses", {"from": "0000-01-01", "to": "2026-10-01"}, "timelapses"),
        ("/api/v1/timelapses", {"from": "2026-10-01", "to": "0000-01-01"}, "timelapses"),
        ("/api/v1/keograms", {"cycle_date": "0000-01-01"}, "keograms"),
        ("/api/v1/stills", {"date": "0000-01-01"}, "stills"),
        ("/api/v1/events", {"day": "0000-01-01"}, "events"),
        *[
            (
                "/api/v1/stills",
                {"from": "2026-10-01", "to": "2026-10-02", "camera": "skycam_east", "hour": "1"}
                | {bound: "0000-01-01"},
                "stills",
            )
            for bound in ("from", "to")
        ],
        *[
            (
                f"/api/v1/weather/{route}",
                {"start": "2026-10-01T00:00:00Z", "end": "2026-10-02T00:00:00Z"}
                | extra
                | {bound: "0000-01-01T00:00:00Z"},
                route,
            )
            for route, extra in (
                ("observations", {"metrics": "temperature"}),
                (
                    "aggregates",
                    {"metrics": "temperature", "statistics": "mean", "resolution": "day"},
                ),
                ("almanac", {"product": "astronomy"}),
            )
            for bound in ("start", "end")
        ],
    ],
)
def test_year_zero_is_invalid_before_any_source_is_needed(
    path: str, params: dict[str, str], route: str
) -> None:
    app = build_app()
    response = get(app, path, params)
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_request"
    assert response.headers["content-type"] == "application/problem+json"
    assert latency_counts(app.state.api_metrics) == {(route, "400"): 1}
