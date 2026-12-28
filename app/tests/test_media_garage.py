# SPDX-License-Identifier: MIT
"""The media reader retries only safe pre-header failures within one open budget."""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import Mock

import httpx2
import pytest
from prometheus_client import CollectorRegistry
from test_media_origin import ASSET, DATA, MEDIA, Resolver, call, sample
from weather.media import garage
from weather.media.catalog import media_routes
from weather.media.garage import GarageBody
from weather.media.origin import MediaMetrics, MediaOrigin, Unavailable
from weather.publish.objects import ObjectStore, StoreError


class Stream(httpx2.AsyncByteStream):
    def __init__(
        self,
        data: bytes = DATA,
        *,
        error: Exception | None = None,
        blocked: asyncio.Event | None = None,
    ) -> None:
        self.data, self.error, self.blocked = data, error, blocked
        self.closed = False
        self.cancelled = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.data
        if self.blocked is not None:
            self.blocked.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled = True
        if self.error is not None:
            raise self.error

    async def aclose(self) -> None:
        self.closed = True


Handler = Callable[[httpx2.Request], Awaitable[httpx2.Response]]


@asynccontextmanager
async def store_for(handler: Handler) -> AsyncIterator[ObjectStore]:
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        yield ObjectStore(
            endpoint="https://objects.example.test",
            bucket="media-fixture",
            access_key="example-access",
            secret_key="example-secret",
            client=client,
        )


async def read_body(body: GarageBody, first: int = 0, last: int = 99) -> bytes:
    async with body.open(MEDIA, first, last) as chunks:
        return b"".join([chunk async for chunk in chunks])


@pytest.fixture
def jitter(monkeypatch: pytest.MonkeyPatch) -> Mock:
    uniform = Mock(return_value=0)
    monkeypatch.setattr(garage.random, "uniform", uniform)
    return uniform


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_transient_status_retries_identical_span_after_closing_response(
    partial: bool, status: int, jitter: Mock
) -> None:
    async def scenario() -> None:
        first, last = (12, 34) if partial else (0, 99)
        failed, good = Stream(b"unavailable"), Stream(DATA[first : last + 1])
        requests: list[httpx2.Request] = []

        async def handle(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            if len(requests) == 1:
                return httpx2.Response(status, stream=failed)
            assert failed.closed
            headers = {"content-length": str(last - first + 1)}
            if partial:
                headers["content-range"] = f"bytes {first}-{last}/100"
            return httpx2.Response(206 if partial else 200, headers=headers, stream=good)

        async with store_for(handle) as store:
            assert await read_body(GarageBody(store), first, last) == DATA[first : last + 1]
        assert len(requests) == 2 and good.closed
        assert requests[0].url == requests[1].url
        assert requests[0].url.path == f"/media-fixture/{MEDIA.locator}"
        for request in requests:
            assert request.method == "GET"
            assert request.headers.get("range") == (f"bytes={first}-{last}" if partial else None)
            assert request.headers["accept-encoding"] == "identity"
        jitter.assert_called_once_with(0.05, 0.15)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("error_type", "reason"),
    [
        (httpx2.ConnectError, "connect"),
        (httpx2.ConnectTimeout, "timeout"),
        (httpx2.ReadTimeout, "timeout"),
        (httpx2.PoolTimeout, "timeout"),
        (httpx2.RemoteProtocolError, "open"),
        (httpx2.ReadError, "open"),
    ],
)
def test_transport_open_classification_and_retry(
    error_type: type[httpx2.HTTPError], reason: str, jitter: Mock
) -> None:
    async def scenario() -> None:
        calls = 0
        good = Stream()

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise error_type("synthetic transport failure")
            return httpx2.Response(200, headers={"content-length": "100"}, stream=good)

        async with store_for(handle) as store:
            with pytest.raises(StoreError) as caught:
                await store.open_span(MEDIA.locator, 0, 99, 100)
            assert caught.value.reason == reason
            assert await read_body(GarageBody(store)) == DATA
        assert calls == 3 and good.closed
        jitter.assert_called_once_with(0.05, 0.15)

    asyncio.run(scenario())


@pytest.mark.parametrize("error_type", [StoreError, httpx2.HTTPError])
def test_unclassified_error_defaults_to_other_and_is_not_retried(
    error_type: type[Exception], jitter: Mock
) -> None:
    async def scenario() -> None:
        calls = 0

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            raise error_type("synthetic operation")

        error = StoreError("synthetic operation")
        assert error.reason == "other" and error.status is None and not error.settled
        async with store_for(handle) as store:
            with pytest.raises(Unavailable) as caught:
                await read_body(GarageBody(store))
        assert caught.value.source == "store" and caught.value.reason == "other"
        assert calls == 1
        jitter.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["status", "connect", "timeout", "open"])
def test_persistent_transient_failure_stops_after_two_attempts(
    failure: str, jitter: Mock
) -> None:
    async def scenario() -> None:
        calls = 0
        streams: list[Stream] = []

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if failure == "status":
                stream = Stream(b"unavailable")
                streams.append(stream)
                return httpx2.Response(503, stream=stream)
            error = {
                "connect": httpx2.ConnectError,
                "timeout": httpx2.ReadTimeout,
                "open": httpx2.RemoteProtocolError,
            }[failure]
            raise error("synthetic failure")

        async with store_for(handle) as store:
            with pytest.raises(Unavailable) as caught:
                await read_body(GarageBody(store))
        assert caught.value.source == "store" and caught.value.reason == failure
        assert calls == 2 and all(stream.closed for stream in streams)
        jitter.assert_called_once_with(0.05, 0.15)

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [301, 400, 401, 403, 404, 409, 416, 501, 505])
def test_permanent_status_is_not_retried(status: int, jitter: Mock) -> None:
    async def scenario() -> None:
        calls = 0
        stream = Stream()

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(status, stream=stream)

        async with store_for(handle) as store:
            with pytest.raises(Unavailable) as caught:
                await read_body(GarageBody(store))
        assert caught.value.source == "store" and caught.value.reason == "status"
        assert calls == 1 and stream.closed
        jitter.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"content-length": "99"},
        {"content-length": "not-a-number"},
        {"content-length": "100", "content-range": "bytes 0-99/100"},
        {"content-length": "100", "content-encoding": "gzip"},
    ],
)
def test_invalid_headers_close_response_without_retry(
    headers: dict[str, str], jitter: Mock
) -> None:
    async def scenario() -> None:
        calls = 0
        streams: list[Stream] = []

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            stream = Stream()
            streams.append(stream)
            return httpx2.Response(200, headers=headers, stream=stream)

        async with store_for(handle) as store:
            with pytest.raises(StoreError) as direct:
                await store.open_span(MEDIA.locator, 0, 99, 100)
            assert direct.value.reason == "headers"
            with pytest.raises(Unavailable) as caught:
                await read_body(GarageBody(store))
        assert caught.value.reason == "headers" and caught.value.source == "store"
        assert calls == 2 and all(stream.closed for stream in streams)
        jitter.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("first_delay", [0, 0.08])
def test_one_deadline_bounds_first_open_and_combined_attempts(
    first_delay: float, monkeypatch: pytest.MonkeyPatch, jitter: Mock
) -> None:
    monkeypatch.setattr(garage, "OPEN_TIMEOUT", 0.12)
    jitter.return_value = 0.01

    async def scenario() -> None:
        calls = 0
        cancelled = asyncio.Event()
        failed = Stream()

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if first_delay and calls == 1:
                await asyncio.sleep(first_delay)
                return httpx2.Response(503, stream=failed)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            raise AssertionError("unreachable")

        async with store_for(handle) as store:
            started = time.monotonic()
            with pytest.raises(Unavailable) as caught:
                await read_body(GarageBody(store))
            elapsed = time.monotonic() - started
        assert caught.value.source == "store" and caught.value.reason == "timeout"
        assert 0.10 <= elapsed < 0.19
        assert calls == (2 if first_delay else 1) and cancelled.is_set()
        if first_delay:
            assert failed.closed

    asyncio.run(scenario())


def test_deadline_includes_backoff(monkeypatch: pytest.MonkeyPatch, jitter: Mock) -> None:
    monkeypatch.setattr(garage, "OPEN_TIMEOUT", 0.03)
    jitter.return_value = 1

    async def scenario() -> None:
        calls = 0
        failed = Stream()

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(503, stream=failed)

        async with store_for(handle) as store:
            with pytest.raises(Unavailable) as caught:
                await asyncio.wait_for(read_body(GarageBody(store)), 0.5)
        assert caught.value.reason == "timeout" and caught.value.source == "store"
        assert calls == 1 and failed.closed

    asyncio.run(scenario())


def test_open_deadline_does_not_limit_an_established_stream(
    monkeypatch: pytest.MonkeyPatch, jitter: Mock
) -> None:
    assert garage.OPEN_TIMEOUT == 5
    monkeypatch.setattr(garage, "OPEN_TIMEOUT", 0.01)

    async def scenario() -> None:
        stream = Stream()

        async def handle(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(200, headers={"content-length": "100"}, stream=stream)

        async with store_for(handle) as store:
            async with GarageBody(store).open(MEDIA, 0, 99) as chunks:
                await asyncio.sleep(0.03)
                assert b"".join([chunk async for chunk in chunks]) == DATA
        assert stream.closed
        jitter.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["open", "backoff", "stream"])
def test_cancellation_propagates_and_cleans_up(phase: str, jitter: Mock) -> None:
    async def scenario() -> None:
        entered, cancelled = asyncio.Event(), asyncio.Event()
        calls = 0
        stream = Stream(DATA[:10], blocked=entered if phase == "stream" else None)

        def backoff(low: float, high: float) -> float:
            assert stream.closed
            entered.set()
            return 60

        jitter.side_effect = backoff

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if phase == "open":
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return httpx2.Response(
                503 if phase == "backoff" else 200,
                headers={"content-length": "100"},
                stream=stream,
            )

        async with store_for(handle) as store:
            task = asyncio.create_task(read_body(GarageBody(store, chunk=10)))
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert calls == 1
        if phase == "open":
            assert cancelled.is_set()
        else:
            assert stream.closed
        if phase == "stream":
            assert stream.cancelled

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["open", "backoff"])
def test_asgi_disconnect_during_open_or_backoff_sends_no_headers(
    phase: str, jitter: Mock
) -> None:
    async def scenario() -> None:
        entered, cancelled = asyncio.Event(), asyncio.Event()
        calls = 0
        failed = Stream(b"unavailable")
        messages: list[dict[str, Any]] = []

        def backoff(low: float, high: float) -> float:
            assert failed.closed
            entered.set()
            return 60

        jitter.side_effect = backoff

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if phase == "open":
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return httpx2.Response(503, stream=failed)

        async def receive() -> dict[str, Any]:
            await entered.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)

        async with store_for(handle) as store:
            resolver, registry = Resolver(), CollectorRegistry()
            origin = MediaOrigin(
                media_routes(resolver.asset, resolver.download),
                GarageBody(store),
                MediaMetrics(registry),
            )
            path = f"/media/{ASSET}"
            scope = {
                "type": "http", "method": "GET", "path": path,
                "raw_path": path.encode(), "query_string": b"",
                "headers": [(b"cf-connecting-ip", b"192.0.2.1")],
            }
            await asyncio.wait_for(origin(scope, receive, send), 0.5)
        assert calls == 1 and messages == []
        assert cancelled.is_set() if phase == "open" else failed.closed
        assert sample(registry, "weather_media_cancels_total", reason="disconnect") == 1
        assert sample(registry, "weather_media_streams") == 0
        assert sample(registry, "weather_media_upstream_errors_total") == 0
        assert sample(registry, "weather_media_requests_total", status="499") == 1
        assert origin._active == 0 and not origin._clients
        if phase == "open":
            jitter.assert_not_called()
        else:
            jitter.assert_called_once_with(0.05, 0.15)

    asyncio.run(scenario())


@pytest.mark.parametrize("status", [200, 404])
def test_cancellation_during_suspended_close_preserves_cleanup(status: int, jitter: Mock) -> None:
    async def scenario() -> None:
        closing, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = 0

        class SuspendedClose(Stream):
            async def aclose(self) -> None:
                closing.set()
                await release.wait()
                self.closed = True
                closed.set()

        stream = SuspendedClose()

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(status, headers={"content-length": "100"}, stream=stream)

        async def open_and_leave(store: ObjectStore) -> None:
            async with GarageBody(store).open(MEDIA, 0, 99):
                pass

        async with store_for(handle) as store:
            task = asyncio.create_task(open_and_leave(store))
            try:
                await asyncio.wait_for(closing.wait(), 1)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 0.5)
                assert not stream.closed
            finally:
                release.set()
                await asyncio.wait_for(closed.wait(), 1)
        assert stream.closed and calls == 1
        jitter.assert_not_called()

    asyncio.run(scenario())


def test_failed_close_does_not_mask_permanent_open_failure(jitter: Mock) -> None:
    async def scenario() -> None:
        calls = 0

        class FailedClose(Stream):
            async def aclose(self) -> None:
                self.closed = True
                raise RuntimeError("synthetic close failure")

        stream = FailedClose()

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(404, stream=stream)

        async with store_for(handle) as store:
            with pytest.raises(Unavailable) as caught:
                await read_body(GarageBody(store))
        assert caught.value.source == "store" and caught.value.reason == "status"
        assert stream.closed and calls == 1
        jitter.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["short", "long", "transport"])
def test_body_integrity_and_transport_failures_never_restart(failure: str, jitter: Mock) -> None:
    async def scenario() -> None:
        calls = 0
        stream = Stream(
            DATA + b"extra" if failure == "long" else DATA[:20],
            error=httpx2.ReadError("synthetic read failure") if failure == "transport" else None,
        )

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(200, headers={"content-length": "100"}, stream=stream)

        async with store_for(handle) as store:
            with pytest.raises(Unavailable) as caught:
                await read_body(GarageBody(store, chunk=10))
        assert caught.value.source == "store"
        assert caught.value.reason == ("stream" if failure == "transport" else "integrity")
        assert calls == 1 and stream.closed
        jitter.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("partial", [False, True])
def test_persistent_open_failure_sends_only_503_without_media_headers(
    partial: bool, jitter: Mock
) -> None:
    async def scenario() -> None:
        streams: list[Stream] = []

        async def handle(request: httpx2.Request) -> httpx2.Response:
            stream = Stream(b"unavailable")
            streams.append(stream)
            return httpx2.Response(503, stream=stream)

        async with store_for(handle) as store:
            resolver, registry = Resolver(), CollectorRegistry()
            origin = MediaOrigin(
                media_routes(resolver.asset, resolver.download),
                GarageBody(store),
                MediaMetrics(registry),
            )
            headers = [("range", "bytes=12-34")] if partial else []
            result = await call(origin, f"/media/{ASSET}", headers=headers)
        assert result.status == 503
        assert result.complete and result.body == b""
        assert result.header("retry-after") == "5"
        assert result.header("content-length") == "0"
        for header in ("etag", "content-range", "content-type", "accept-ranges"):
            assert result.header(header) is None
        assert len(streams) == 2 and all(stream.closed for stream in streams)
        assert sample(registry, "weather_media_upstream_errors_total", phase="open") == 1
        assert sample(registry, "weather_media_upstream_errors_total", phase="stream") == 0
        jitter.assert_called_once_with(0.05, 0.15)

    asyncio.run(scenario())


def test_head_skips_store_and_postheader_failure_aborts_without_retry(jitter: Mock) -> None:
    async def scenario() -> None:
        calls = 0
        stream = Stream(DATA[:20], error=httpx2.ReadError("synthetic read failure"))

        async def handle(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(200, headers={"content-length": "100"}, stream=stream)

        async with store_for(handle) as store:
            resolver, registry = Resolver(), CollectorRegistry()
            origin = MediaOrigin(
                media_routes(resolver.asset, resolver.download),
                GarageBody(store, chunk=10),
                MediaMetrics(registry),
            )
            head = await call(origin, f"/media/{ASSET}", "HEAD")
            assert head.status == 200 and head.complete and head.body == b""
            assert head.header("content-length") == "100" and calls == 0
            result = await call(origin, f"/media/{ASSET}")
        assert result.status == 200 and result.body == DATA[:20] and not result.complete
        assert result.header("content-length") == "100"
        assert calls == 1 and stream.closed
        assert sample(registry, "weather_media_upstream_errors_total", phase="stream") == 1
        jitter.assert_not_called()

    asyncio.run(scenario())
