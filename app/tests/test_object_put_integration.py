# SPDX-License-Identifier: MIT
"""A PUT the store finishes after its client is gone never undoes a deletion.

Real PostgreSQL and Garage. Each test also runs with its protection removed ("broken-..."),
and that run must fail: a single PUT then recreates the deleted object, which reproduces the
race. A multipart completion does not on Garage v2.3.0, whose DELETE also drops the unfinished
upload; there the broken run must show that deletion ignored the unanswered request.
"""

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from test_publish_integration import (
    DEADLINE,
    clean_test_database,  # noqa: F401 -- shared autouse fixture
    engine,
    media,
    store,
    stores,
    video,
)
from weather.publish import catalog
from weather.publish.model import MEDIA_BUCKET
from weather.publish.objects import ObjectStore, StoreError
from weather.publish.publisher import Publisher
from weather.publish.reconcile import reconcile
from weather.scheduler.lifecycle import (
    PUT_UNRESOLVED,
    LifecycleSettings,
    PurgeRefused,
    expire,
    gc,
    purge,
)

pytestmark = pytest.mark.integration
ENABLED = LifecycleSettings(
    retention_enabled=True, gc_enabled=True, pitr_window_days=30, b2_version_retention_days=40
)


class LateServer(httpx2.AsyncBaseTransport):
    """Accepts one creating request, loses its client, and finishes it when told to.

    An abort of that upload is lost with the client, so a multipart completion can finish too.
    """

    def __init__(self, loss: str) -> None:
        self.loss = loss
        self.real = httpx2.AsyncHTTPTransport()
        self.held: httpx2.Request | None = None

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.held is None and request.headers.get("if-none-match") == "*":
            # A new request: the client's body stream does not outlive the client.
            self.held = httpx2.Request(
                request.method, request.url, headers=request.headers,
                content=await request.aread(),
            )
            if self.loss == "cancelled":
                raise asyncio.CancelledError
            raise httpx2.ReadTimeout("client gave up", request=request)
        if request.method == "DELETE" and "uploadId" in request.url.params:
            raise httpx2.ReadTimeout("client gave up", request=request)
        return await self.real.handle_async_request(request)

    async def finish(self) -> None:
        assert self.held is not None
        response = await self.real.handle_async_request(self.held)
        await response.aread()

    async def aclose(self) -> None:
        await self.real.aclose()


async def rows(db: AsyncEngine, sql: str, **params: Any) -> list[Any]:
    async with db.connect() as connection:
        return list(await connection.execute(text(sql), params))


async def admin(sql: str, **params: Any) -> None:
    db = engine()
    try:
        async with db.begin() as connection:
            await connection.execute(text(sql), params)
    finally:
        await db.dispose()


def forget_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mutation: the attempt is written but never holds anything back."""
    real = catalog.start_put

    async def start(connection: Any, bucket: str, key: str) -> UUID:
        attempt = await real(connection, bucket, key)
        await catalog.finish_put(connection, attempt, "acknowledged")
        return attempt

    monkeypatch.setattr(catalog, "start_put", start)


def broken_must_fail(
    mutate: bool, check: Callable[[], Awaitable[None]],
    message: str = "late PUT recreated a deleted object",
) -> None:
    async def run() -> None:
        await check()

    if mutate:
        with pytest.raises(AssertionError, match=message):
            asyncio.run(run())
    else:
        asyncio.run(run())


async def late_put_after(
    key: str, late: LateServer, garage: ObjectStore, deletion: Callable[[], Awaitable[None]],
) -> None:
    """Propose the deletion first, then let the server finish the PUT."""
    await deletion()
    deleted = bool(await rows_of_delete(key))
    await late.finish()
    present = await garage.head(key) is not None
    assert not (deleted and present), "late PUT recreated a deleted object"
    assert not deleted, "deletion ignored an unanswered PUT"
    assert present


async def rows_of_delete(key: str) -> list[Any]:
    db = engine()
    try:
        return await rows(db, "SELECT id FROM weather.object_delete WHERE object_key=:k", k=key)
    finally:
        await db.dispose()


async def settle(db: AsyncEngine, key: str) -> None:
    """The runbook's reviewed settlement, with the worker's own grants."""
    async with db.begin() as connection:
        done = await connection.execute(text(
            "UPDATE weather.object_put SET completed_at=clock_timestamp(),outcome='reviewed' "
            "WHERE object_key=:key AND completed_at IS NULL"
        ), {"key": key})
        assert done.rowcount == 1


@pytest.mark.parametrize("loss", ["timeout", "cancelled"])
@pytest.mark.parametrize("deletion", ["gc", "purge"])
@pytest.mark.parametrize("mutate", [False, True], ids=["guarded", "broken-attempt"])
def test_late_sidecar_repair_never_follows_a_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss: str, deletion: str, mutate: bool,
) -> None:
    async def check() -> None:
        db, buckets = engine("weather_worker"), stores()
        garage = buckets[MEDIA_BUCKET]
        late = LateServer(loss)
        client = store(MEDIA_BUCKET, httpx2.AsyncClient(transport=late))
        try:
            published = await Publisher(db, buckets).publish(
                # Garage is not emptied between tests: these bytes must be this test's own.
                video(media(tmp_path), day=date(2020, 1, 1), sidecar={"t": secrets.token_hex(8)}),
                expected_revision=0, deadline=DEADLINE,
            )
            sidecar = published.assets["sidecar"]
            # Acknowledged uploads leave a settled history and block nothing.
            settled = await rows(db, "SELECT object_key,outcome FROM weather.object_put")
            assert len(settled) == 5 and {r.outcome for r in settled} == {"acknowledged"}
            [asset] = await rows(
                db, "SELECT object_key FROM weather.media_asset WHERE id=:id", id=sidecar
            )
            key = str(asset.object_key)
            await garage.delete(key)
            if mutate:
                forget_attempts(monkeypatch)
            if loss == "cancelled":
                with pytest.raises(asyncio.CancelledError):
                    await reconcile(db, {MEDIA_BUCKET: client})
            else:
                result = await reconcile(db, {MEDIA_BUCKET: client})
                assert result["sidecars_restored"] == 0 and result["errors"] == 1
            assert await garage.head(key) is None

            if deletion == "gc":
                assert (await expire(db, ENABLED))["expired"] == 5
                await admin("UPDATE weather.media_asset SET state_changed_at="
                            "clock_timestamp()-interval '100 days'")
            else:
                async with db.begin() as connection:
                    await catalog.withdraw(connection, sidecar, reason="privacy", actor="test")
            # Session and process loss: nothing about the PUT survives except its row.
            await db.dispose()

            async def delete() -> None:
                if deletion == "gc":
                    assert (await gc(db, garage, ENABLED))["deleted"] == 4 + mutate
                    assert PUT_UNRESOLVED.labels(MEDIA_BUCKET)._value.get() == 1 - mutate
                elif mutate:
                    await purge(db, garage, sidecar, reason="privacy", actor="test")
                else:
                    with pytest.raises(PurgeRefused, match="put_unresolved"):
                        await purge(db, garage, sidecar, reason="privacy", actor="test")

            await late_put_after(key, late, garage, delete)
            # Seeing the object proves nothing about the request; no later pass settles it.
            await reconcile(db, buckets)
            assert (await gc(db, garage, ENABLED))["deleted"] == 0
            [attempt] = await rows(
                db, "SELECT outcome FROM weather.object_put WHERE completed_at IS NULL"
            )
            assert attempt.outcome is None
            await settle(db, key)
            if deletion == "gc":
                assert (await gc(db, garage, ENABLED))["deleted"] == 1
            else:
                await purge(db, garage, sidecar, reason="privacy", actor="test")
            assert await garage.head(key) is None
        finally:
            await client.aclose()
            for each in buckets.values():
                await each.aclose()
            await db.dispose()

    broken_must_fail(mutate, check)


@pytest.mark.parametrize("role", ["native", "poster"], ids=["multipart", "single"])
@pytest.mark.parametrize("mutate", [False, True], ids=["guarded", "broken-attempt"])
def test_late_publisher_put_never_follows_gc_of_its_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str, mutate: bool,
) -> None:
    """The intent is resolved long before the grace period ends; the attempt is not."""
    async def check() -> None:
        db, buckets = engine("weather_worker"), stores()
        garage = buckets[MEDIA_BUCKET]
        late = LateServer("timeout")
        client = store(MEDIA_BUCKET, httpx2.AsyncClient(transport=late))
        product = video(media(tmp_path, large=True), day=date(2020, 1, 1))
        # The chosen file goes first, so its loss ends the attempt.
        first = next(file for file in product.files if file.role == role)
        ordered = (first, *(file for file in product.files if file is not first))
        product = type(product)(**{**vars(product), "files": ordered})
        try:
            if mutate:
                forget_attempts(monkeypatch)
            with pytest.raises(StoreError):
                await Publisher(db, {**buckets, MEDIA_BUCKET: client}).stage(
                    product, expected_revision=0, deadline=DEADLINE
                )
            result = await reconcile(db, buckets, older_than=timedelta(0), intents_only=True)
            assert result["orphaned"] == 1
            await admin("UPDATE weather.upload_intent SET resolved_at="
                        "clock_timestamp()-interval '100 days'")
            [attempt] = await rows(db, "SELECT object_key FROM weather.object_put")
            key = str(attempt.object_key)
            assert key.startswith("video/" if role == "native" else "poster/")
            await db.dispose()

            async def delete() -> None:
                assert (await gc(db, garage, ENABLED))["errors"] == 0

            await late_put_after(key, late, garage, delete)
            await settle(db, key)
            assert (await gc(db, garage, ENABLED))["deleted"] == 1
            assert await garage.head(key) is None
        finally:
            await client.aclose()
            for each in buckets.values():
                await each.aclose()
            await db.dispose()

    if role == "native":
        broken_must_fail(mutate, check, "deletion ignored an unanswered PUT")
    else:
        broken_must_fail(mutate, check)


@pytest.mark.parametrize("mutate", [False, True], ids=["guarded", "broken-key-lock"])
def test_a_deletion_decision_waits_for_a_put_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutate: bool,
) -> None:
    async def check() -> None:
        db, buckets = engine("weather_worker"), stores()
        garage = buckets[MEDIA_BUCKET]
        purging: asyncio.Task[dict[str, str]] | None = None
        try:
            published = await Publisher(db, buckets).publish(
                video(media(tmp_path), sidecar={"t": secrets.token_hex(8)}),
                expected_revision=0, deadline=DEADLINE,
            )
            sidecar = published.assets["sidecar"]
            async with db.begin() as connection:
                await catalog.withdraw(connection, sidecar, reason="privacy", actor="test")
            [asset] = await rows(
                db, "SELECT object_key FROM weather.media_asset WHERE id=:id", id=sidecar
            )
            if mutate:
                async def unlocked(*args: Any) -> None:
                    return None

                monkeypatch.setattr(catalog, "lock_objects", unlocked)
            async with db.begin() as connection:
                await catalog.start_put(connection, MEDIA_BUCKET, asset.object_key)
                purging = asyncio.create_task(
                    purge(db, garage, sidecar, reason="privacy", actor="test")
                )
                await asyncio.wait({purging}, timeout=1)
                assert not purging.done(), "purge must wait for the reservation"
            with pytest.raises(PurgeRefused, match="put_unresolved"):
                await asyncio.wait_for(purging, 5)
            assert await garage.head(asset.object_key) is not None
        finally:
            if purging is not None:
                await asyncio.gather(purging, return_exceptions=True)
            for each in buckets.values():
                await each.aclose()
            await db.dispose()

    if mutate:
        with pytest.raises(AssertionError, match="purge must wait for the reservation"):
            asyncio.run(check())
    else:
        asyncio.run(check())


def test_a_put_that_never_left_the_client_blocks_nothing(tmp_path: Path) -> None:
    async def check() -> None:
        db, buckets = engine("weather_worker"), stores()

        def refuse(request: httpx2.Request) -> httpx2.Response:
            if request.method == "HEAD":
                return httpx2.Response(404)
            raise httpx2.ConnectError("refused", request=request)

        client = store(
            MEDIA_BUCKET, httpx2.AsyncClient(transport=httpx2.MockTransport(refuse))
        )
        try:
            with pytest.raises(StoreError):
                await Publisher(db, {**buckets, MEDIA_BUCKET: client}).stage(
                    video(media(tmp_path)), expected_revision=0, deadline=DEADLINE
                )
            [attempt] = await rows(db, "SELECT completed_at,outcome FROM weather.object_put")
            assert attempt.outcome == "refused" and attempt.completed_at is not None
        finally:
            await client.aclose()
            for each in buckets.values():
                await each.aclose()
            await db.dispose()

    asyncio.run(check())
