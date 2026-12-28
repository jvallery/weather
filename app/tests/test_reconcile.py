# SPDX-License-Identifier: MIT
"""Maintenance counts describe acknowledged results, including partial store outages."""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from weather.publish import catalog, metrics
from weather.publish.objects import ObjectStore, StoreError
from weather.publish.reconcile import reconcile


class Database:
    @asynccontextmanager
    async def connect(self) -> AsyncIterator[Database]:
        yield self

    begin = connect


def empty_catalog(monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(catalog, "pending_intents", AsyncMock(return_value=[]))
    monkeypatch.setattr(catalog, "current_sidecars", AsyncMock(return_value=[]))
    monkeypatch.setattr(catalog, "oldest_pending_seconds", AsyncMock(return_value=0))
    return Database()


@pytest.mark.parametrize("failure", [503, "timeout"])
def test_abort_failures_continue_and_retry_without_counting_success(
    monkeypatch: pytest.MonkeyPatch, failure: int | str,
) -> None:
    db = empty_catalog(monkeypatch)
    pending = {"failed", "independent", "absent", "young"}
    calls: list[str] = []
    broken = True
    old = (datetime.now(UTC) - timedelta(hours=7)).isoformat()
    young = datetime.now(UTC).isoformat()

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            body = "<R>" + "".join(
                f"<Upload><Key>video/{key}.mp4</Key><UploadId>{key}</UploadId>"
                f"<Initiated>{young if key == 'young' else old}</Initiated></Upload>"
                for key in sorted(pending)
            ) + "</R>"
            return httpx2.Response(200, content=body.encode())
        assert request.method == "DELETE" and "uploadId" in request.url.params
        upload = request.url.params["uploadId"]
        calls.append(upload)
        if broken and upload == "failed":
            if failure == "timeout":
                raise httpx2.ReadTimeout("timeout", request=request)
            return httpx2.Response(failure)
        pending.discard(upload)
        return httpx2.Response(404 if upload == "absent" else 204)

    async def check() -> None:
        nonlocal broken
        store = ObjectStore(
            endpoint="https://store.invalid", bucket="weather-media",
            access_key="test", secret_key="test",
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
        )
        success = metrics.RECONCILED.labels("multipart_aborted")._value.get()
        errors = metrics.RECONCILE_ERRORS.labels("multipart_abort")._value.get()
        try:
            first = await reconcile(db, {store.bucket: store})  # type: ignore[arg-type]
            assert first["multipart_aborted"] == 2 and first["errors"] == 1
            assert metrics.RECONCILED.labels("multipart_aborted")._value.get() == success + 2
            assert metrics.RECONCILE_ERRORS.labels("multipart_abort")._value.get() == errors + 1
            assert calls == ["absent", "failed", "independent"]
            assert pending == {"failed", "young"}
            broken = False
            second = await reconcile(db, {store.bucket: store})  # type: ignore[arg-type]
            assert second["multipart_aborted"] == 1 and second["errors"] == 0
            assert calls == ["absent", "failed", "independent", "failed"]
            assert pending == {"young"}
            assert metrics.RECONCILED.labels("multipart_aborted")._value.get() == success + 3
        finally:
            await store.aclose()

    asyncio.run(check())


@pytest.mark.parametrize("sidecar_failure", ["hash", "store"])
def test_isolated_reconcile_errors_are_measured_and_other_buckets_continue(
    monkeypatch: pytest.MonkeyPatch, sidecar_failure: str,
) -> None:
    db = empty_catalog(monkeypatch)
    staged = SimpleNamespace(product=SimpleNamespace(kind="video"))
    monkeypatch.setattr(catalog, "pending_intents", AsyncMock(return_value=[staged]))
    monkeypatch.setattr(catalog, "gate", AsyncMock(side_effect=StoreError("read")))
    sha = "a" * 64 if sidecar_failure == "hash" else hashlib.sha256(b"{}").hexdigest()
    sidecar = SimpleNamespace(id=1, sha256=sha, bytes=2, sidecar=b"{}")
    monkeypatch.setattr(catalog, "current_sidecars", AsyncMock(side_effect=[[sidecar], []]))
    media = SimpleNamespace(
        list_multipart=AsyncMock(side_effect=StoreError("multipart list")),
        head=AsyncMock(side_effect=StoreError("head")),
    )
    other = SimpleNamespace(list_multipart=AsyncMock(return_value=[]))
    before = {s: metrics.RECONCILE_ERRORS.labels(s)._value.get()
              for s in ("intent", "sidecar", "multipart_list")}

    result = asyncio.run(reconcile(
        db, {"weather-media": media, "weather-originals": other},  # type: ignore[arg-type]
    ))
    assert result == {
        "committed": 0, "orphaned": 0, "sidecars_restored": 0, "multipart_aborted": 0, "errors": 3,
    }
    other.list_multipart.assert_awaited_once()
    for stage, value in before.items():
        assert metrics.RECONCILE_ERRORS.labels(stage)._value.get() == value + 1


def test_reconcile_cancellation_is_not_a_success(monkeypatch: pytest.MonkeyPatch) -> None:
    db = empty_catalog(monkeypatch)
    store: Any = SimpleNamespace(list_multipart=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(reconcile(db, {"weather-media": store}))  # type: ignore[arg-type]


def test_intent_only_pass_never_scans_or_mutates_bucket_maintenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = empty_catalog(monkeypatch)
    sidecars = AsyncMock(side_effect=AssertionError("sidecar scan must be separate"))
    monkeypatch.setattr(catalog, "current_sidecars", sidecars)
    store: Any = SimpleNamespace(
        list_multipart=AsyncMock(side_effect=AssertionError("no bucket scan")),
    )
    result = asyncio.run(reconcile(
        db, {"weather-media": store}, intents_only=True,  # type: ignore[arg-type]
    ))
    assert all(value == 0 for value in result.values())
    sidecars.assert_not_awaited()
    store.list_multipart.assert_not_awaited()


@pytest.mark.parametrize("eligibility", [True, False, catalog.DeleteBlocked("fenced")])
def test_sidecar_repair_rechecks_after_head_inside_transaction(
    monkeypatch: pytest.MonkeyPatch, eligibility: bool | Exception,
) -> None:
    db = empty_catalog(monkeypatch)
    data = b"{}"
    sha = hashlib.sha256(data).hexdigest()
    row = SimpleNamespace(id=1, sha256=sha, bytes=len(data), sidecar=data)
    monkeypatch.setattr(catalog, "current_sidecars", AsyncMock(side_effect=[[row], []]))
    events: list[str] = []

    @asynccontextmanager
    async def transaction() -> AsyncIterator[Database]:
        events.append("begin")
        try:
            yield db
        except BaseException:
            events.append("rollback")
            raise
        events.append("commit")

    monkeypatch.setattr(db, "begin", transaction)

    async def head(key: str) -> None:
        events.append("head")

    async def start(*args: Any) -> int:
        events.append("reserve")
        return 1

    async def finish(connection: Any, attempt: int, outcome: str) -> None:
        events.append(outcome)

    async def eligible(*args: Any) -> bool:
        events.append("recheck")
        if isinstance(eligibility, Exception):
            raise eligibility
        return eligibility

    async def put(*args: Any, fence: Any, **kwargs: Any) -> None:
        async with fence():
            events.append("put")

    async def verify(*args: Any, **kwargs: Any) -> None:
        events.append("verify")

    monkeypatch.setattr(catalog, "start_put", start)
    monkeypatch.setattr(catalog, "finish_put", finish)
    monkeypatch.setattr(catalog, "lock_sidecar_repair", eligible)
    monkeypatch.setattr("weather.publish.reconcile.verify", verify)
    store: Any = SimpleNamespace(
        head=head, put=put, list_multipart=AsyncMock(return_value=[]),
    )
    result = asyncio.run(reconcile(db, {"weather-media": store}))  # type: ignore[arg-type]
    restored = eligibility is True
    assert result["sidecars_restored"] == int(restored)
    assert result["errors"] == 0
    # The recheck and the durable attempt commit together, before any request; an ineligible
    # asset leaves neither an attempt nor a request.
    assert events == ["head", "begin", "reserve", "recheck", *(
        ["commit", "put", "begin", "acknowledged", "commit", "verify"]
        if restored else ["rollback"]
    )]
