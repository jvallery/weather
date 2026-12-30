# SPDX-License-Identifier: MIT
"""Publication rules without services: signing, product validation, privacy, store errors."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from weather.publish import catalog, metrics
from weather.publish.model import (
    MEDIA_BUCKET,
    Product,
    ProductError,
    ProductFile,
    StagedObject,
    check_public_document,
    product_from_manifest,
    product_manifest,
    role_class,
)
from weather.publish.objects import ObjectInfo, ObjectStore, StoreError, sign
from weather.publish.publisher import (
    ObjectConflict,
    Publisher,
    ReadbackFailed,
    describe,
    put_fence,
    upload,
    verify,
)

END = datetime(2026, 10, 24, 0, 30, tzinfo=UTC)
START = END - timedelta(hours=11)
EMBARGO = END + timedelta(seconds=630)
EMPTY = hashlib.sha256(b"").hexdigest()


def video(
    state: str = "published", roles: tuple[str, ...] | None = None, **changes: object
) -> Product:
    names = ("native", "web", "mobile", "poster") if roles is None else roles
    files = tuple(
        ProductFile(
            role=role,
            extension="jpg" if role == "poster" else "mp4",
            data=None,
            path=Path("/nonexistent") / role,
            width=1920,
            height=870,
        )
        for role in names
    )
    values: dict[str, object] = {
        "camera_id": "skycam_east",
        "cycle_date": date(2026, 10, 23),
        "segment": "daytime",
        "starts_at": START,
        "ends_at": END,
        "frames": 4200,
        "public_not_before": EMBARGO,
        "state": state,
        "reason": None if state == "published" else "low_coverage",
        "files": files,
    }
    values.update(changes)
    return Product.video(**values)  # type: ignore[arg-type]


def test_aws_signature_v4_vectors() -> None:
    # The two GET examples of the AWS S3 Signature Version 4 documentation.
    common = {
        "host": "examplebucket.s3.amazonaws.com",
        "payload_sha256": EMPTY,
        "access_key": "AKIAIOSFODNN7EXAMPLE",
        "secret_key": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "region": "us-east-1",
        "now": datetime(2013, 5, 24, tzinfo=UTC),
    }
    get = sign(method="GET", path="/test.txt", query=[], headers={"Range": "bytes=0-9"}, **common)  # type: ignore[arg-type]
    assert get["authorization"].endswith(
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date,"
        " Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )
    lifecycle = sign(method="GET", path="/", query=[("lifecycle", "")], headers={}, **common)  # type: ignore[arg-type]
    assert lifecycle["authorization"].endswith(
        "Signature=fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"
    )


def test_products_fail_before_upload() -> None:
    video().validate()
    video(
        "unavailable", roles=(), files=(ProductFile.sidecar({"state": "unavailable"}),)
    ).validate()
    for bad in (
        video(public_not_before=END + timedelta(seconds=629)),
        video(roles=("native", "web", "poster")),
        video("partial", reason=None),
        video(reason="low_coverage"),
        video("unavailable"),
        video(frames=7201),
        video(starts_at=END),
    ):
        with pytest.raises(ProductError):
            bad.validate()
    # Originals belong only to stills, under their own role and extension.
    assert role_class("still", "original") == "original"
    assert role_class("video", "poster_960") == "poster"
    for product, role in (("video", "original"), ("keogram", "original"), ("video", "native_x")):
        with pytest.raises(ProductError):
            role_class(product, role)
    on_disk = ProductFile(role="sidecar", extension="json", path=Path("/nonexistent"))
    with pytest.raises(ProductError):
        video(files=(*video().files, on_disk)).validate()
    with pytest.raises(ProductError):
        Product.still(
            camera_id="skycam_east",
            slot_start=datetime(2026, 10, 23, 18, 30, tzinfo=UTC),
            source_start=START,
            source_end=END,
            public_not_before=EMBARGO,
            files=(),
        )


def test_sidecars_never_name_private_storage() -> None:
    check_public_document({"time_map": [{"frame": 1}], "input_manifest_hash": "a" * 64})
    for bad in (
        {"bucket": "weather-media"},
        {"nested": [{"object_key": "video/x.mp4"}]},
        {"recipe": {"config_hash": "x"}},
        {"original_asset_id": "x"},
        {"note": "copied from weather-originals"},
        {"note": "original/" + "0" * 64 + ".jpg"},
    ):
        with pytest.raises(ProductError):
            ProductFile.sidecar(bad)
        # Building the file by hand does not bypass the check.
        raw = ProductFile(role="sidecar", extension="json", data=json.dumps(bad).encode())
        with pytest.raises(ProductError):
            video(files=(*video().files, raw)).validate()


def test_manifest_round_trip_keeps_everything_reconcile_needs() -> None:
    product = video()
    objects = (StagedObject("native", "video", "a" * 64, 10, "mp4", 1920, 870),)
    restored, items = product_from_manifest(
        json.loads(json.dumps(product_manifest(product, objects)))
    )
    assert items == objects
    assert restored.key == "2026-10-23/daytime"
    assert (restored.public_not_before, restored.source_end, restored.frames) == (
        EMBARGO,
        END,
        4200,
    )


class FakeStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []

    async def head(self, key: str) -> ObjectInfo | None:
        data = self.objects.get(key)
        return None if data is None else ObjectInfo(len(data), hashlib.sha256(data).hexdigest())

    async def read(self, key: str, *, keep: bool = False) -> tuple[int, str, bytes | None]:
        data = self.objects[key]
        return len(data), hashlib.sha256(data).hexdigest(), data if keep else None

    async def put(self, key: str, *, data: bytes | None = None, **_: object) -> bool:
        self.puts.append(key)
        assert data is not None
        self.objects[key] = data
        return True


class Database:
    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Database]:
        yield self


def attempts(monkeypatch: pytest.MonkeyPatch) -> dict[int, str | None]:
    """The durable attempts by number; None is one that nobody has answered."""
    made: dict[int, str | None] = {}

    async def start(connection: object, bucket: str, key: str) -> int:
        made[len(made)] = None
        return len(made) - 1

    async def finish(connection: object, attempt: int, outcome: str) -> None:
        made[attempt] = outcome

    monkeypatch.setattr(catalog, "start_put", start)
    monkeypatch.setattr(catalog, "finish_put", finish)
    return made


@pytest.mark.parametrize("multipart", [False, True], ids=["single", "multipart"])
@pytest.mark.parametrize(("answer", "outcome"), [
    (200, "acknowledged"), (412, "acknowledged"), (403, "refused"),
    ("connect", "refused"), ("connect_timeout", "refused"), ("pool", "refused"),
    (408, None), (499, None), (500, None), (502, None), (503, None),
    ("read_timeout", None), ("write", None), ("cancel", None),
])
def test_only_a_terminal_answer_settles_a_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, multipart: bool, answer: int | str,
    outcome: str | None,
) -> None:
    made = attempts(monkeypatch)
    data = b"p" * (11 * 1024 * 1024 if multipart else 64)
    path = tmp_path / "file.mp4"
    path.write_bytes(data)

    def handle(request: httpx2.Request) -> httpx2.Response:
        query = request.url.query.decode()
        if query == "uploads=":
            return httpx2.Response(200, content=b"<R><UploadId>u4</UploadId></R>")
        if query.startswith("partNumber="):
            assert not made, "a part cannot create the object, so it needs no attempt"
            return httpx2.Response(200, headers={"etag": '"e"'})
        if request.method == "DELETE":
            return httpx2.Response(204)
        assert list(made.values()) == [None], "the attempt is committed before the request"
        if isinstance(answer, int):
            return httpx2.Response(answer, content=b"<R/>")
        if answer == "cancel":
            raise asyncio.CancelledError
        errors: dict[str, type[httpx2.TransportError]] = {
            "connect": httpx2.ConnectError, "connect_timeout": httpx2.ConnectTimeout,
            "pool": httpx2.PoolTimeout, "read_timeout": httpx2.ReadTimeout,
            "write": httpx2.WriteError,
        }
        raise errors[str(answer)]("lost", request=request)

    async def check() -> None:
        sha = hashlib.sha256(data).hexdigest()
        item = StagedObject("native", "video", sha, len(data), "mp4", None, None)
        store = ObjectStore(
            endpoint="http://store.invalid", bucket="weather-media",
            access_key="test", secret_key="test",
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
            part_size=5 * 1024 * 1024, multipart_threshold=6 * 1024 * 1024,
        )
        engine: Any = Database()
        uncertain = metrics.PUTS_UNCERTAIN.labels("video")._value.get()

        async def put() -> bool:
            return await store.put(
                item.key, sha256=sha, size=len(data), content_type="video/mp4", path=path,
                fence=put_fence(engine, item),
            )

        if outcome == "acknowledged":
            assert await put() is (answer == 200)
        else:
            with pytest.raises(asyncio.CancelledError if answer == "cancel" else StoreError):
                await put()
        assert made == {0: outcome}
        assert metrics.PUTS_UNCERTAIN.labels("video")._value.get() == (
            uncertain + (outcome is None)
        )
        await store.aclose()

    asyncio.run(check())


def test_an_answer_whose_settlement_fails_stays_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    made = attempts(monkeypatch)

    async def lost(*args: object) -> None:
        raise ConnectionError("database lost")

    monkeypatch.setattr(catalog, "finish_put", lost)

    async def check() -> None:
        engine: Any = Database()
        item = StagedObject("sidecar", "sidecar", "a" * 64, 2, "json", None, None)
        before = metrics.PUTS_UNCERTAIN.labels("sidecar")._value.get()
        with pytest.raises(ConnectionError):
            async with put_fence(engine, item)():
                pass
        assert made == {0: None}
        assert metrics.PUTS_UNCERTAIN.labels("sidecar")._value.get() == before + 1

    asyncio.run(check())


def test_a_completion_that_answers_with_an_error_document_stays_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = attempts(monkeypatch)
    data = b"q" * (11 * 1024 * 1024)
    path = tmp_path / "file.mp4"
    path.write_bytes(data)

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.query == b"uploads=":
            return httpx2.Response(200, content=b"<R><UploadId>u5</UploadId></R>")
        if request.method == "POST":
            return httpx2.Response(200, content=b"<Error><Code>InternalError</Code></Error>")
        return httpx2.Response(200, headers={"etag": '"e"'})

    async def check() -> None:
        sha = hashlib.sha256(data).hexdigest()
        item = StagedObject("native", "video", sha, len(data), "mp4", None, None)
        store = ObjectStore(
            endpoint="http://store.invalid", bucket="weather-media",
            access_key="test", secret_key="test",
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
            part_size=5 * 1024 * 1024, multipart_threshold=6 * 1024 * 1024,
        )
        engine: Any = Database()
        with pytest.raises(StoreError):
            await store.put(
                item.key, sha256=sha, size=len(data), content_type="video/mp4", path=path,
                fence=put_fence(engine, item),
            )
        assert made == {0: None}
        await store.aclose()

    asyncio.run(check())


def test_keys_come_from_local_hashes_and_conflicts_are_never_overwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts(monkeypatch)

    async def check() -> None:
        store = FakeStore()
        product = Product.keogram(
            camera_id="skycam_east",
            cycle_date=date(2026, 10, 23),
            segment="daytime",
            source_start=START,
            source_end=END,
            public_not_before=EMBARGO,
            files=(ProductFile.sidecar({"bins": 1440}),),
        )
        file = product.files[0]
        item = await describe(product, file)
        assert file.data is not None
        assert item.key == f"sidecar/{hashlib.sha256(file.data).hexdigest()}.json"
        await upload(Database(), store, item, file)  # type: ignore[arg-type]
        assert await verify(store, item, keep=True) == file.data  # type: ignore[arg-type]
        # The same bytes again: no second PUT.
        await upload(Database(), store, item, file)  # type: ignore[arg-type]
        assert store.puts == [item.key]
        # Different bytes under the key: fail loudly and leave the stored object alone.
        store.objects[item.key] = b"tampered"
        with pytest.raises(ObjectConflict):
            await upload(Database(), store, item, file)  # type: ignore[arg-type]
        assert store.objects[item.key] == b"tampered" and store.puts == [item.key]
        with pytest.raises(ReadbackFailed):
            await verify(store, item)  # type: ignore[arg-type]

    asyncio.run(check())


@pytest.mark.parametrize("abort_status", [204, 503, "timeout"])
@pytest.mark.parametrize("cancel", [False, True])
def test_failed_multipart_upload_is_aborted(
    tmp_path: Path, abort_status: int | str, cancel: bool,
) -> None:
    calls: list[tuple[str, str]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        query = request.url.query.decode()
        calls.append((request.method, query))
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=")
        if request.method == "POST" and query == "uploads=":
            return httpx2.Response(
                200,
                content=b"<InitiateMultipartUploadResult><UploadId>u1</UploadId>"
                b"</InitiateMultipartUploadResult>",
            )
        if request.method == "PUT" and query.startswith("partNumber=1&"):
            return httpx2.Response(200, headers={"etag": '"e1"'})
        if request.method == "PUT":
            if cancel:
                raise asyncio.CancelledError("publisher cancelled")
            return httpx2.Response(500)
        if request.method == "DELETE":
            if abort_status == "timeout":
                raise httpx2.ReadTimeout("abort timeout", request=request)
            assert isinstance(abort_status, int)
            return httpx2.Response(abort_status)
        raise AssertionError(request.method)

    async def check() -> None:
        path = tmp_path / "large.mp4"
        path.write_bytes(b"x" * (11 * 1024 * 1024))
        store = ObjectStore(
            endpoint="http://store.invalid",
            bucket="weather-media",
            access_key="test",
            secret_key="test",
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
            part_size=5 * 1024 * 1024,
            multipart_threshold=6 * 1024 * 1024,
        )
        with pytest.raises(asyncio.CancelledError if cancel else StoreError) as failure:
            await store.put(
                "video/" + "a" * 64 + ".mp4",
                sha256="a" * 64,
                size=path.stat().st_size,
                content_type="video/mp4",
                path=path,
            )
        assert str(failure.value) == (
            "publisher cancelled" if cancel else "Object store multipart part failed (500)"
        )
        assert calls[-1] == ("DELETE", "uploadId=u1")
        await store.aclose()

    asyncio.run(check())


@pytest.mark.parametrize("status", [200, 204, 404, 403, 503])
def test_multipart_abort_reports_acknowledged_result(status: int) -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "DELETE" and request.url.params["uploadId"] == "u1"
        return httpx2.Response(status)

    async def check() -> None:
        store = ObjectStore(
            endpoint="http://store.invalid", bucket="weather-media",
            access_key="test", secret_key="test",
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
        )
        try:
            result = await store.abort_multipart("video/test.mp4", "u1")
            assert result is (status in {200, 204, 404})
        finally:
            await store.aclose()

    asyncio.run(check())


def test_multipart_never_completes_bytes_that_differ_from_the_key(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        query = request.url.query.decode()
        calls.append((request.method, query))
        if query == "uploads=":
            return httpx2.Response(200, content=b"<R><UploadId>u2</UploadId></R>")
        if request.method == "PUT":
            return httpx2.Response(200, headers={"etag": '"e"'})
        if request.method == "DELETE":
            return httpx2.Response(204)
        raise AssertionError("CompleteMultipartUpload must not be sent")

    async def check() -> None:
        path = tmp_path / "changed.mp4"
        path.write_bytes(b"y" * (11 * 1024 * 1024))
        store = ObjectStore(
            endpoint="http://store.invalid",
            bucket="weather-media",
            access_key="test",
            secret_key="test",
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
            part_size=5 * 1024 * 1024,
            multipart_threshold=6 * 1024 * 1024,
        )
        # The local hash was taken before the file changed on disk.
        with pytest.raises(StoreError, match="multipart content changed"):
            await store.put(
                "video/" + "b" * 64 + ".mp4",
                sha256="b" * 64,
                size=path.stat().st_size,
                content_type="video/mp4",
                path=path,
            )
        assert calls[-1] == ("DELETE", "uploadId=u2")
        assert [method for method, _ in calls].count("PUT") == 3
        await store.aclose()

    asyncio.run(check())


@pytest.mark.parametrize("abort_status", [204, 503])
def test_multipart_completion_is_conditional(tmp_path: Path, abort_status: int) -> None:
    calls: list[tuple[str, str, str | None]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        query = request.url.query.decode()
        calls.append((request.method, query, request.headers.get("if-none-match")))
        if query == "uploads=":
            return httpx2.Response(200, content=b"<R><UploadId>u3</UploadId></R>")
        if request.method == "PUT":
            return httpx2.Response(200, headers={"etag": '"e"'})
        if request.method == "POST":
            return httpx2.Response(412)
        return httpx2.Response(abort_status)

    async def check() -> None:
        path = tmp_path / "exists.mp4"
        data = b"z" * (11 * 1024 * 1024)
        path.write_bytes(data)
        store = ObjectStore(
            endpoint="http://store.invalid",
            bucket="weather-media",
            access_key="test",
            secret_key="test",
            client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
            part_size=5 * 1024 * 1024,
            multipart_threshold=6 * 1024 * 1024,
        )
        sha = hashlib.sha256(data).hexdigest()
        created = await store.put(
            f"video/{sha}.mp4", sha256=sha, size=len(data), content_type="video/mp4", path=path
        )
        # Another writer completed the key first: report it, and abort this upload.
        assert created is False
        assert ("POST", "uploadId=u3", "*") in calls
        assert calls[-1][:2] == ("DELETE", "uploadId=u3")
        await store.aclose()

    asyncio.run(check())


@pytest.mark.parametrize("change", ["bytes", "size", "missing"])
def test_a_file_that_is_not_the_prepared_one_is_refused_before_anything_is_recorded(
    tmp_path: Path, change: str
) -> None:
    from weather.publish.model import ProductChanged

    class Untouched:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("the catalog or the store was reached")

    files = []
    for role in ("native", "web", "mobile", "poster"):
        path = tmp_path / role
        path.write_bytes(role.encode() * 100)
        prepared = (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_size)
        kind = "jpg" if role == "poster" else "mp4"
        files.append(ProductFile(role, kind, path, None, 1920, 870, prepared))
    product = video(files=tuple(files))
    assert asyncio.run(describe(product, files[-1])).sha256 == prepared[0]
    damaged = tmp_path / "poster"
    if change == "missing":
        damaged.unlink()
    else:
        data = b"X" + damaged.read_bytes()[1:]
        damaged.write_bytes(data if change == "bytes" else data + b"X")
    item = Publisher(Untouched(), {MEDIA_BUCKET: Untouched()})  # type: ignore[arg-type, dict-item]
    with pytest.raises(ProductChanged):
        asyncio.run(item.publish(product, expected_revision=0, deadline=END))
