# SPDX-License-Identifier: MIT
"""Delayed previews (#39) without a database or NAS: P14 timing on a fake clock, the pointer and
bytes routes, sanitized derivatives, the producer's sealed-only selection, outages and cleanup.
The database view's own clock enforcement is covered by test_preview_integration.py."""

import asyncio
import hashlib
import io
import os
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.request import urlopen
from uuid import UUID, uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from PIL import Image
from prometheus_client import CollectorRegistry, start_http_server
from prometheus_client.parser import text_string_to_metric_families
from weather.api import build_app
from weather.capture.chunks import ChunkWriter, IOHealth
from weather.capture.config import CaptureConfig
from weather.capture.timing import Slot
from weather.media.origin import MediaMetrics, MediaOrigin, Unavailable
from weather.pipeline import synthetic
from weather.pipeline.intake import Expected
from weather.preview import bundles, policy, producer
from weather.preview.jpeg import DerivativeError, check_clean, derive
from weather.preview.server import (
    FileBody,
    Files,
    PreviewMetrics,
    PreviewService,
    Row,
    _read_file,
    build_preview_app,
    preview_routes,
)

ROOT = Path(__file__).resolve().parents[2]
NS = 1_000_000_000
MS = timedelta(milliseconds=1)
CAPTURED = datetime(2026, 10, 24, 18, 0, 0, tzinfo=UTC)


# ---- policy ------------------------------------------------------------------------------------


def test_p14_publication_boundary_and_unknown_future_reversed_bounds() -> None:
    lower, upper = CAPTURED, CAPTURED + timedelta(seconds=1)
    at = upper + timedelta(seconds=630)
    assert policy.publishable(lower, upper, at)
    assert not policy.publishable(lower, upper, at - MS)
    # A larger skew margin only delays; below the 30 s floor nothing is publishable.
    assert not policy.publishable(lower, upper, at, timedelta(seconds=60))
    assert not policy.publishable(lower, upper, at, timedelta(seconds=29))
    assert not policy.publishable(None, upper, at)
    assert not policy.publishable(lower, None, at)
    assert not policy.publishable(upper, lower, at)  # reversed
    assert not policy.publishable(lower - timedelta(seconds=301), upper, at)  # implausibly wide
    assert not policy.plausible(lower, at + MS, at)  # future upper bound
    # Too old to be worth publishing: it would already be unavailable.
    assert not policy.publishable(lower, upper, lower + timedelta(seconds=1800) + MS)


def test_age_classification_and_half_open_expiry() -> None:
    assert policy.state(CAPTURED, CAPTURED + timedelta(seconds=1200)) == "fresh"
    assert policy.state(CAPTURED, CAPTURED + timedelta(seconds=1200) + MS) == "stale"
    assert policy.state(CAPTURED, CAPTURED + timedelta(seconds=1800)) == "stale"
    assert policy.state(CAPTURED, CAPTURED + timedelta(seconds=1800) + MS) == "unavailable"
    timing = _timing()
    timing = replace(timing, first_published_at=timing.public_not_before)
    assert policy.servable(timing, timing.public_not_before)
    assert not policy.servable(timing, timing.public_not_before - MS)
    assert policy.servable(timing, timing.expires_at - MS)
    assert not policy.servable(timing, timing.expires_at)
    for bad in (
        replace(timing, captured_lower=timing.captured_upper + MS),  # reversed
        replace(timing, public_not_before=timing.captured_upper + timedelta(seconds=629)),
        replace(timing, first_published_at=timing.expires_at),
        replace(timing, expires_at=timing.captured_lower + timedelta(seconds=3601)),
    ):
        assert not policy.servable(bad, timing.public_not_before + timedelta(seconds=1))


def _timing(lower: datetime = CAPTURED) -> policy.Timing:
    upper = lower + timedelta(seconds=1)
    return policy.Timing(
        captured_lower=lower,
        captured_upper=upper,
        public_not_before=upper + timedelta(seconds=630),
        first_published_at=upper + timedelta(seconds=640),
        expires_at=lower + timedelta(seconds=3600),
    )


# ---- sanitized derivatives -------------------------------------------------------------------


def _camera_jpeg(width: int = 1600, height: int = 800) -> bytes:
    """A frame carrying every kind of metadata a camera could add."""
    image = Image.new("RGB", (width, height), (90, 120, 200))
    exif = Image.Exif()
    exif[0x010F] = "SecretCam"  # Make
    exif[0x0131] = "firmware-serial-123"  # Software
    exif.get_ifd(0x8825)[2] = (40.0, 1.0, 2.0)  # GPSLatitude
    buffer = io.BytesIO()
    image.save(
        buffer,
        format="JPEG",
        exif=exif.tobytes(),
        comment=b"camera-192.0.2.10",
        xmp=b"<x:xmpmeta>GPS secret</x:xmpmeta>",
        icc_profile=b"\0" * 128,
    )
    return buffer.getvalue()


def test_derivatives_are_re_encoded_without_exif_xmp_gps_or_comments() -> None:
    source = _camera_jpeg()
    for marker in (b"SecretCam", b"camera-192.0.2.10", b"GPS secret", b"Exif\0\0"):
        assert marker in source
    with pytest.raises(DerivativeError):
        check_clean(source)
    results = derive(source)
    assert [(v, w, h) for v, _, w, h in results] == [("large", 1280, 640), ("small", 480, 240)]
    for _, data, _, _ in results:
        check_clean(data)
        for marker in (b"SecretCam", b"192.0.2.10", b"GPS", b"Exif", b"xmpmeta", b"ICC_PROFILE"):
            assert marker not in data
        with Image.open(io.BytesIO(data)) as image:
            assert not image.getexif() and "comment" not in image.info and "xmp" not in image.info
    # Never upscaled.
    assert [(w, h) for _, _, w, h in derive(_camera_jpeg(320, 160))] == [(320, 160), (320, 160)]
    with pytest.raises(DerivativeError):
        derive(b"\xff\xd8not a jpeg")


# ---- the pointer and bytes routes ------------------------------------------------------------


class FakeSource:
    """Answers like a view that admits every row, so only the request-time re-check denies."""

    def __init__(self) -> None:
        self.now = CAPTURED
        self.rows: list[Row] = []
        self.down = False
        self.calls = 0

    async def latest(self, camera: str) -> tuple[datetime, list[Row]]:
        self.calls += 1
        if self.down:
            raise Unavailable("catalog")
        rows = [r for r in self.rows if r.camera_id == camera]
        top = max((r.generation for r in rows), default=None)
        return self.now, [r for r in rows if r.generation == top]

    async def one(self, identity: UUID) -> tuple[datetime, Row] | None:
        self.calls += 1
        if self.down:
            raise Unavailable("catalog")
        row = next((r for r in self.rows if r.id == identity), None)
        return (self.now, row) if row is not None else None


class Harness:
    def __init__(self, root: Path, **files: Any) -> None:
        self.root = root
        self.source = FakeSource()
        self.metrics = PreviewMetrics(CollectorRegistry())
        self.files = Files(root, self.metrics, **files)
        self.service = PreviewService(self.source, self.files, self.metrics)
        self.registry = CollectorRegistry()
        origin = MediaOrigin(
            preview_routes(self.service.resolve), FileBody(), MediaMetrics(self.registry)
        )
        self.client = TestClient(build_preview_app(self.service, origin))

    def publish(
        self, generation: int = 29_000_000, lower: datetime = CAPTURED, camera: str = "skycam_east"
    ) -> dict[str, Row]:
        rows = {}
        for variant, data, width, height in derive(_camera_jpeg()):
            path = f"previews/{camera}/{generation}-{variant}.jpg"
            (self.root / camera).mkdir(parents=True, exist_ok=True)
            (self.root / camera / f"{generation}-{variant}.jpg").write_bytes(data)
            row = Row(
                id=uuid4(),
                camera_id=camera,
                generation=generation,
                variant=variant,
                width=width,
                height=height,
                bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                path=path,
                timing=_timing(lower),
            )
            self.source.rows.append(row)
            rows[variant] = row
        return rows

    def pointer(self, camera: str = "skycam_east") -> dict[str, Any]:
        response = self.client.get(f"/api/v1/cameras/{camera}/preview")
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        return dict(response.json())


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    h = Harness(tmp_path)
    yield h
    h.files.close()


def test_pointer_fake_clock_embargo_age_and_expiry(harness: Harness) -> None:
    rows = harness.publish()
    timing = rows["large"].timing
    harness.source.now = timing.public_not_before - MS
    assert harness.pointer() | {"generated_at": None} == harness.pointer() | {"generated_at": None}
    body = harness.pointer()
    assert (body["state"], body["reason"], body["images"]) == ("unavailable", "no_preview", [])
    assert body["source_interval"] is None
    # Equality is eligible. First published is after the embargo here, so age is what counts.
    harness.source.now = timing.public_not_before
    assert harness.pointer()["reason"] == "no_preview"  # first_published_at is still ahead
    harness.source.now = timing.first_published_at
    body = harness.pointer()
    assert body["state"] == "fresh" and body["reason"] is None
    assert [i["variant"] for i in body["images"]] == ["large", "small"]
    assert body["images"][0]["url"] == f"/media/previews/{rows['large'].id}"
    assert body["source_interval"] == {
        "start": "2026-10-24T18:00:00Z",
        "end": "2026-10-24T18:00:01Z",
    }
    assert body["exposure_upper_bound"] == "2026-10-24T18:00:01Z"
    windows = (body["refresh_seconds"], body["fresh_seconds"], body["stale_seconds"])
    assert windows == (60, 1200, 1800)
    assert (body["minimum_delay_seconds"], body["skew_margin_seconds"]) == (600, 30)
    for age, state in (
        (timedelta(seconds=1200), "fresh"),
        (timedelta(seconds=1200) + MS, "stale"),
        (timedelta(seconds=1800), "stale"),
        (timedelta(seconds=1800) + MS, "unavailable"),
    ):
        harness.source.now = CAPTURED + age
        body = harness.pointer()
        assert body["state"] == state, age
        assert body["age_seconds"] == (None if state == "unavailable" else age.total_seconds())
    assert body["reason"] == "too_old" and body["images"] == []
    # The bytes stay eligible after the pointer stopped calling them current, until expires_at.
    assert harness.client.get(f"/media/previews/{rows['large'].id}").status_code == 200
    harness.source.now = timing.expires_at - MS
    assert harness.client.get(f"/media/previews/{rows['large'].id}").status_code == 200
    harness.source.now = timing.expires_at
    assert harness.client.get(f"/media/previews/{rows['large'].id}").status_code == 404
    assert harness.pointer()["reason"] == "no_preview"


def test_pointer_and_bytes_agree_at_the_embargo_instant(harness: Harness) -> None:
    rows = harness.publish()
    large = rows["large"]
    for variant in ("large", "small"):
        row = rows[variant]
        at_embargo = replace(row.timing, first_published_at=row.timing.public_not_before)
        harness.source.rows[[r.id for r in harness.source.rows].index(row.id)] = replace(
            row, timing=at_embargo
        )
    url = f"/media/previews/{large.id}"
    embargo = large.timing.public_not_before
    harness.source.now = embargo - MS
    assert harness.pointer()["reason"] == "no_preview"
    assert harness.client.get(url).status_code == 404
    assert harness.client.head(url).status_code == 404
    harness.source.now = embargo
    assert harness.pointer()["state"] == "fresh"
    assert harness.client.get(url).status_code == 200
    assert harness.client.head(url).status_code == 200
    head = harness.client.head("/api/v1/cameras/skycam_east/preview")
    assert head.status_code == 200 and head.content == b""
    assert head.headers["cache-control"] == "no-store"
    refused = harness.client.post("/api/v1/cameras/skycam_east/preview")
    assert refused.status_code == 405 and refused.headers["cache-control"] == "no-store"
    assert harness.client.get("/elsewhere").headers["cache-control"] == "no-store"


def test_variants_of_one_generation_form_one_pointer(harness: Harness) -> None:
    rows = harness.publish()
    # Publication times of the two rows may differ; the capture is what identifies them.
    small = rows["small"]
    later = replace(small.timing, first_published_at=small.timing.first_published_at + MS)
    harness.source.rows[-1] = replace(small, timing=later)
    harness.source.now = later.first_published_at
    body = harness.pointer()
    assert body["state"] == "fresh" and len(body["images"]) == 2
    # Different captures under one generation are never mixed into one pointer.
    other = replace(
        later, captured_lower=later.captured_lower - MS, expires_at=later.expires_at - MS
    )
    harness.source.rows[-1] = replace(small, timing=other)
    assert harness.pointer()["reason"] == "no_preview"


def test_repeated_identical_bytes_never_reset_capture_time_or_age(harness: Harness) -> None:
    rows = harness.publish()
    harness.source.now = CAPTURED + timedelta(seconds=700)
    first = harness.pointer()
    again = harness.pointer()
    assert first == again
    harness.source.now += timedelta(seconds=60)
    later = harness.pointer()
    assert later["source_interval"] == first["source_interval"]
    assert later["first_published_at"] == first["first_published_at"]
    assert later["age_seconds"] == first["age_seconds"] + 60
    one = harness.client.get(f"/media/previews/{rows['small'].id}")
    two = harness.client.get(f"/media/previews/{rows['small'].id}")
    assert one.content == two.content and one.headers["etag"] == two.headers["etag"]


def _served_before(harness: Harness) -> float:
    return sum(
        item.value
        for metric in harness.registry.collect()
        for item in metric.samples
        if item.name == "weather_embargo_served_before_total"
        and item.labels["product"] == "preview"
    )


def test_breach_detector_rechecks_preview_bytes_from_the_capture_bound(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = harness.publish()
    large = rows["large"]
    url = f"/media/previews/{large.id}"
    harness.source.now = large.timing.first_published_at
    found = asyncio.run(harness.service.resolve(large.id))
    assert found is not None and (found.product, found.captured_upper, found.resolved_at) == (
        "preview",
        large.timing.captured_upper,
        harness.source.now,
    )
    assert harness.client.get(url).status_code == 200
    assert _served_before(harness) == 0
    # A denied request is not a breach.
    harness.source.now = large.timing.public_not_before - MS
    assert harness.client.get(url).status_code == 404
    assert _served_before(harness) == 0
    # If the request-time policy ever admitted bytes 599 s after capture, the origin counts it.
    monkeypatch.setattr(policy, "servable", lambda _timing, _now: True)
    harness.source.now = large.timing.captured_upper + timedelta(seconds=599)
    assert harness.client.head(url).status_code == 200
    assert _served_before(harness) == 0
    assert harness.client.get(url).status_code == 200
    assert _served_before(harness) == 1


def test_bytes_get_head_range_and_validators_are_authorized_each_time(harness: Harness) -> None:
    rows = harness.publish()
    large = rows["large"]
    url = f"/media/previews/{large.id}"
    data = (harness.root / "skycam_east" / f"{large.generation}-large.jpg").read_bytes()
    etag = f'"{large.sha256}"'
    harness.source.now = large.timing.first_published_at
    full = harness.client.get(url)
    assert full.status_code == 200 and full.content == data
    assert full.headers["content-type"] == "image/jpeg"
    assert full.headers["cache-control"] == "no-store, no-transform"
    assert full.headers["etag"] == etag and "last-modified" not in full.headers
    head = harness.client.head(url)
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(len(data))
    part = harness.client.get(url, headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == data[10:20]
    # No validator yields a 304 or skips authorization.
    assert harness.client.get(url, headers={"If-None-Match": etag}).status_code == 200
    harness.source.now = large.timing.public_not_before - MS
    unknown = harness.client.get(f"/media/previews/{uuid4()}")
    assert unknown.status_code == 404
    for method, headers in (
        ("GET", {}),
        ("HEAD", {}),
        ("GET", {"Range": "bytes=0-9"}),
        ("GET", {"Range": "bytes=0-9", "If-Range": etag}),
        ("GET", {"If-None-Match": etag}),
        ("HEAD", {"If-None-Match": etag, "Range": "bytes=0-9"}),
    ):
        denied = harness.client.request(method, url, headers=headers)
        assert denied.status_code == 404, (method, headers)
        assert "etag" not in denied.headers
        assert denied.headers["cache-control"].startswith("no-store")
        if method == "GET":
            assert denied.content == unknown.content
    assert harness.metrics.violations.labels("media")._value.get() >= 6


def test_preview_generation_directory_reads_both_sizes_and_rejects_links(harness: Harness) -> None:
    rows = harness.publish()
    camera = harness.root / "skycam_east"
    generation = camera / str(rows["large"].generation)
    generation.mkdir()
    moved = []
    for row in rows.values():
        source = harness.root / row.path.removeprefix("previews/")
        source.rename(generation / f"{row.variant}.jpg")
        moved.append(replace(row, path=row.path.replace(f"-{row.variant}", f"/{row.variant}")))
    harness.source.rows = moved
    harness.source.now = moved[0].timing.first_published_at
    assert harness.pointer()["state"] == "fresh"
    for row in moved:
        reply = harness.client.get(f"/media/previews/{row.id}")
        assert reply.status_code == 200
        assert hashlib.sha256(reply.content).hexdigest() == row.sha256

    # A database-authorized name alone cannot make a linked directory readable.
    other = harness.root / "other"
    generation.rename(other)
    generation.symlink_to(other, target_is_directory=True)
    assert harness.pointer()["reason"] == "media_unavailable"
    assert harness.client.get(f"/media/previews/{moved[0].id}").status_code == 404


def test_missing_or_changed_file_is_unavailable_and_its_bytes_the_identical_404(
    harness: Harness,
) -> None:
    rows = harness.publish()
    harness.source.now = rows["large"].timing.first_published_at
    unknown = harness.client.get(f"/media/previews/{uuid4()}")
    path = harness.root / "skycam_east" / f"{rows['large'].generation}-large.jpg"
    original = path.read_bytes()
    path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))  # same size, other hash
    body = harness.pointer()
    assert (body["state"], body["reason"]) == ("unavailable", "media_unavailable")
    assert body["images"] == []
    changed = harness.client.get(f"/media/previews/{rows['large'].id}")
    assert (changed.status_code, changed.content) == (404, unknown.content)
    path.unlink()
    assert harness.pointer()["reason"] == "media_unavailable"
    missing = harness.client.get(f"/media/previews/{rows['large'].id}")
    assert (missing.status_code, missing.content) == (404, unknown.content)
    # A symlink planted in previews/ is never followed.
    path.symlink_to(harness.root / "skycam_east" / f"{rows['small'].generation}-small.jpg")
    assert harness.client.get(f"/media/previews/{rows['large'].id}").status_code == 404


def test_unknown_camera_catalog_outage_and_methods(harness: Harness) -> None:
    response = harness.client.get("/api/v1/cameras/backyard/preview")
    assert response.status_code == 404 and response.headers["cache-control"] == "no-store"
    harness.source.down = True
    for url in ("/api/v1/cameras/skycam_west/preview", f"/media/previews/{uuid4()}"):
        response = harness.client.get(url)
        assert response.status_code == 503
        assert response.headers["cache-control"].startswith("no-store")
        assert "etag" not in response.headers
    assert harness.client.post(f"/media/previews/{uuid4()}").status_code == 405
    # Anything under the prefix that is not one canonical UUID is the same denial.
    for path in ("/media/previews/..%2fsealed", f"/media/previews/{uuid4()}/x", "/media/previews/"):
        assert harness.client.get(path).status_code == 404
    harness.source.down = False
    assert harness.pointer("frontyard_1")["reason"] == "no_preview"


def test_stalled_share_answers_unavailable_within_its_deadline(tmp_path: Path) -> None:
    release = threading.Event()

    def stalled(_path: Path, _size: int) -> bytes | None:
        release.wait(10)
        return None

    h = Harness(tmp_path, timeout=1, readers=2, read=stalled)
    try:
        rows = h.publish()
        h.source.now = rows["large"].timing.first_published_at
        started = time.monotonic()
        body = h.pointer()
        assert body["reason"] == "media_unavailable"
        # Both sizes were read concurrently: one deadline, not one per size.
        assert time.monotonic() - started < 1.8
        # Both readers are now stuck: later requests answer within their deadline, never queueing.
        assert h.client.get(f"/media/previews/{rows['small'].id}").status_code == 503
        assert h.pointer()["reason"] == "media_unavailable"
        assert time.monotonic() - started < 6
        assert h.metrics.files.labels("busy")._value.get() >= 1
    finally:
        release.set()
        h.files.close()


def test_api_never_serves_or_imports_previews() -> None:
    client = TestClient(build_app())
    assert client.get("/api/v1/cameras/skycam_east/preview").status_code == 404
    # The api's own origin admits only /media/<uuid>; preview bytes are not its to serve.
    assert client.get(f"/media/previews/{uuid4()}").status_code in {404, 503}
    code = "import sys, weather.api; sys.exit('weather.preview.server' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


# ---- the producer ----------------------------------------------------------------------------

W, H = 64, 32
T0 = datetime(2026, 10, 23, 10, 0, 0, tzinfo=UTC)
EXPECTED = Expected("skycam_east", 2000, 0, W, H)


class FakeDatabase:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.deletes = 0
        self.fail_insert = False
        self.deny_grant = False
        self.clock = lambda: T0

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[Any]:
        database = self

        class Connection:
            async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
                params = params or {}
                sql = str(statement)
                if sql.startswith("SELECT weather.bind_camera_output") and database.deny_grant:
                    raise RuntimeError("grant changed")
                if sql == "SELECT clock_timestamp()":
                    return SimpleNamespace(scalar_one=database.clock)
                if sql.startswith("SELECT generation"):
                    mine = [r for r in database.rows if r["camera"] == params["camera"]]
                    top = max(mine, key=lambda r: r["generation"], default=None)
                    row = (
                        SimpleNamespace(
                            generation=top["generation"],
                            captured_lower=top["lower"],
                            captured_upper=top["upper"],
                            source_sha256=top["source"],
                        )
                        if top
                        else None
                    )
                    return SimpleNamespace(first=lambda: row)
                if "INSERT INTO weather.camera_preview" in sql:
                    if database.fail_insert:
                        raise RuntimeError("check violation")
                    database.rows.append(dict(params))
                elif sql.startswith("DELETE"):
                    database.deletes += 1
                return SimpleNamespace(first=lambda: None)

        yield Connection()

    def connect(self) -> Any:
        return self._connection()

    def begin(self) -> Any:
        return self._connection()


def _sealed(staging: Path, seconds: range, start: datetime = T0) -> list[Path]:
    frames = [
        synthetic.Frame(int(start.timestamp() + s) * NS, synthetic.solid(W, H, s % 250))
        for s in seconds
    ]
    paths = synthetic.write_chunks(staging, "skycam_east", frames, geometry=(W, H), cadence_ms=2000)
    # Seal times: each chunk is sealed just after its 60 s window.
    for index, path in enumerate(paths):
        sealed = start.timestamp() + seconds.start + 60 * (index + 1) + 1
        os.utime(path, ns=(int(sealed * NS), int(sealed * NS)))
    return paths


def _unsealed(staging: Path, slot: datetime) -> Path:
    config = CaptureConfig(
        camera="skycam_east",
        staging=staging,
        pod_uid="other",
        host="127.0.0.1",
        port=8080,
        username="synthetic",
        password="synthetic",
        geometry=(W, H),
        cadence_ms=2000,
        phase_ms=0,
        chunk_seconds=60,
    )
    first = Slot("x", 0, int(slot.timestamp()) * NS, "c")
    writer = ChunkWriter(config, "unsealed", 0, first, IOHealth())
    writer._file.flush()
    return writer.path


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _producer(staging: Path, db: FakeDatabase, clock: Clock) -> producer.PreviewProducer:
    db.clock = clock
    return producer.PreviewProducer(staging, EXPECTED, db, clock=clock)  # type: ignore[arg-type]


def test_preview_capture_timestamp_ages_during_a_stall_and_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metric = "weather_preview_capture_timestamp_seconds"
    age_metric = "weather_preview_age_seconds"
    db, clock = FakeDatabase(), Clock(T0 + timedelta(minutes=20))
    preview = _producer(tmp_path, db, clock)
    server, thread = start_http_server(0, addr="127.0.0.1")

    def scrape() -> dict[str, float]:
        with urlopen(f"http://127.0.0.1:{server.server_port}/metrics", timeout=2) as response:
            assert response.status == 200
            metrics = text_string_to_metric_families(response.read().decode())
            return {
                sample.name: sample.value
                for family in metrics
                for sample in family.samples
                if sample.name in {metric, age_metric}
                and sample.labels == {"camera": EXPECTED.camera}
            }

    async def stalled_step() -> None:
        entered = asyncio.Event()
        begin = db.begin

        @asynccontextmanager
        async def stalled_transaction() -> AsyncIterator[Any]:
            entered.set()
            await asyncio.Event().wait()
            yield  # pragma: no cover - the transaction never opens

        monkeypatch.setattr(db, "begin", stalled_transaction)
        clock.now += timedelta(minutes=1)
        task = asyncio.create_task(preview.step())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            before = scrape()
            # Only the monitoring clock advances; no producer tick or clock refresh is needed.
            monitoring_now = clock.now.timestamp() + 3600
            after = scrape()
            assert not task.done()
            assert after == before
            assert 600 < after[age_metric] < 1200  # the old gauge misleadingly looks healthy
            assert monitoring_now - after[metric] > 1800
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            monkeypatch.setattr(db, "begin", begin)

    try:
        assert scrape() == {metric: -1, age_metric: -1}
        assert not asyncio.run(preview.step())  # never published, even after a healthy tick
        assert scrape()[metric] == -1
        _sealed(tmp_path, range(0, 1200, 2))
        db.fail_insert = True
        assert not asyncio.run(preview.step())
        assert scrape()[metric] == -1  # durable files alone are not a publication
        db.fail_insert = False
        assert asyncio.run(preview.step())
        first = scrape()[metric]
        assert first == db.rows[-1]["lower"].timestamp()
        assert 600 < clock.now.timestamp() - first < 1200
        clock.now += timedelta(minutes=1)
        assert asyncio.run(preview.step())
        latest = scrape()[metric]
        assert latest == db.rows[-1]["lower"].timestamp() > first
        # A new process starts unknown, then recovers the capture time, not its startup time.
        preview = _producer(tmp_path, db, clock)
        assert scrape()[metric] == -1
        assert not asyncio.run(preview.step())
        assert scrape()[metric] == latest
        asyncio.run(stalled_step())
        # A restart after an outage must not make the persisted picture look newly captured.
        clock.now += timedelta(hours=1)
        restarted = _producer(tmp_path, db, clock)
        assert not asyncio.run(restarted.step())
        assert scrape()[metric] == latest
        assert clock.now.timestamp() - scrape()[metric] > 1800
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_producer_publishes_the_newest_eligible_sealed_frame_and_never_reads_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sealed(tmp_path, range(0, 2400, 2))
    tmp = _unsealed(tmp_path, T0 + timedelta(minutes=9))
    assert tmp.parent == tmp_path / "tmp" / "skycam_east"
    touched: list[str] = []
    real_scandir, real_parse, real_read = os.scandir, producer.parse_chunk, producer.read_frame

    def scandir(path: Any) -> Any:
        touched.append(str(path))
        return real_scandir(path)

    def parse(path: Path, expected: Expected) -> Any:
        touched.append(str(path))
        return real_parse(path, expected)

    def read(candidate: Any) -> bytes:
        touched.append(str(candidate.chunk))
        return real_read(candidate)

    monkeypatch.setattr(producer.os, "scandir", scandir)
    monkeypatch.setattr(producer, "parse_chunk", parse)
    monkeypatch.setattr(producer, "read_frame", read)
    db, clock = FakeDatabase(), Clock(T0 + timedelta(minutes=20))
    preview = _producer(tmp_path, db, clock)
    assert asyncio.run(preview.step())
    unsealed = str(tmp_path / "tmp")
    assert touched and not any(p.startswith(unsealed) for p in touched)
    assert all(p.startswith(str(tmp_path / "sealed")) or "previews" in p for p in touched)
    assert [r["variant"] for r in db.rows] == ["large", "small"]
    row = db.rows[0]
    # Newest slot with upper + 630 s <= now: 568 (its request ends 150 ms after the slot).
    assert row["upper"] == T0 + timedelta(seconds=568, milliseconds=150)
    assert row["lower"] == T0 + timedelta(seconds=568, milliseconds=50)
    assert row["not_before"] == row["upper"] + timedelta(seconds=630) <= clock.now
    generation = int(clock.now.timestamp()) // 60
    assert row["generation"] == generation
    assert row["path"] == f"previews/skycam_east/{generation}/large.jpg"
    written = (tmp_path / row["path"]).read_bytes()
    assert hashlib.sha256(written).hexdigest() == row["sha256"] and len(written) == row["bytes"]
    check_clean(written)
    assert not list((tmp_path / "previews/skycam_east").glob(".bundle-*"))


def test_one_generation_per_minute_none_for_an_old_frame_and_one_after_an_outage(
    tmp_path: Path,
) -> None:
    _sealed(tmp_path, range(0, 2400, 2))
    db, clock = FakeDatabase(), Clock(T0 + timedelta(minutes=20))
    preview = _producer(tmp_path, db, clock)
    assert asyncio.run(preview.step())
    clock.now += timedelta(seconds=40)  # same minute
    assert not asyncio.run(preview.step())
    # A 30 minute outage: exactly one new generation, the newest eligible frame, no backlog.
    clock.now = T0 + timedelta(minutes=50)
    assert asyncio.run(preview.step())
    assert len({r["generation"] for r in db.rows}) == 2
    assert db.rows[-1]["upper"] == T0 + timedelta(seconds=2368, milliseconds=150)
    # Input ends at 2398 s. Once it is published, a later minute republishes nothing.
    clock.now = T0 + timedelta(minutes=51)
    assert asyncio.run(preview.step())
    clock.now = T0 + timedelta(minutes=55)
    assert not asyncio.run(preview.step())
    # A restart reloads the newest generation and stays quiet in the same state.
    again = _producer(tmp_path, db, clock)
    assert not asyncio.run(again.step())
    assert len(db.rows) == 6


def test_a_frozen_camera_is_never_republished_and_ages_out(tmp_path: Path) -> None:
    frozen = synthetic.solid(W, H, 77)
    frames = [
        synthetic.Frame(
            int(T0.timestamp() + s) * NS,
            synthetic.solid(W, H, s % 250) if s < 300 else frozen,
            # The collector flags each repeat of the previous capture's bytes.
            extra=(("duplicate_hash", s > 300),),
        )
        for s in range(0, 2400, 2)
    ]
    paths = synthetic.write_chunks(
        tmp_path, "skycam_east", frames, geometry=(W, H), cadence_ms=2000
    )
    for index, path in enumerate(paths):
        sealed = T0.timestamp() + 60 * (index + 1) + 1
        os.utime(path, ns=(int(sealed * NS), int(sealed * NS)))
    db, clock = FakeDatabase(), Clock(T0 + timedelta(minutes=20))
    preview = _producer(tmp_path, db, clock)
    # The first frozen frame (slot 300) is the newest that is not a repeat.
    assert asyncio.run(preview.step())
    assert db.rows[-1]["upper"] == T0 + timedelta(seconds=300, milliseconds=150)
    for minutes in (25, 35, 45, 50):
        clock.now = T0 + timedelta(minutes=minutes)
        assert not asyncio.run(preview.step())
    # A restarted collector no longer flags the repeat, and a restarted producer reloads the
    # last source hash: still never republished.
    again = tmp_path / "again"
    synthetic.write_chunks(
        again,
        "skycam_east",
        [synthetic.Frame(int((T0 + timedelta(minutes=40)).timestamp()) * NS, frozen)],
        geometry=(W, H),
        cadence_ms=2000,
    )
    restarted = _producer(again, db, Clock(T0 + timedelta(minutes=52)))
    assert not asyncio.run(restarted.step())
    assert len({r["generation"] for r in db.rows}) == 1
    # So the pointer ages the one published capture out: unavailable after 1,800 s.
    assert policy.state(db.rows[-1]["lower"], T0 + timedelta(minutes=50)) == "unavailable"


def test_unknown_or_future_timing_is_never_published(tmp_path: Path) -> None:
    unknown = synthetic.Frame(
        int(T0.timestamp()) * NS,
        synthetic.solid(W, H, 1),
        extra=(("capture_upper_bound", None), ("clock_discontinuity", True)),
    )
    synthetic.write_chunks(tmp_path, "skycam_east", [unknown], geometry=(W, H), cadence_ms=2000)
    db = FakeDatabase()
    # Only the unknown-timing frame exists, long past any embargo: nothing is publishable.
    assert not asyncio.run(_producer(tmp_path, db, Clock(T0 + timedelta(minutes=15))).step())
    # Frames whose bounds are still in the future of the producer's clock never qualify.
    _sealed(tmp_path / "b", range(0, 600, 2))
    assert not asyncio.run(_producer(tmp_path / "b", db, Clock(T0 - timedelta(minutes=1))).step())
    assert db.rows == []


def test_catalog_refusal_and_cleanup(tmp_path: Path) -> None:
    _sealed(tmp_path, range(0, 2400, 2))
    db, clock = FakeDatabase(), Clock(T0 + timedelta(minutes=20))
    preview = _producer(tmp_path, db, clock)
    db.fail_insert = True  # e.g. the database clock is behind: its CHECK refuses the row
    assert not asyncio.run(preview.step())
    assert db.rows == [] and not preview.loaded
    db.fail_insert = False
    assert asyncio.run(preview.step())  # same pair orphaned before catalog commit
    directory = tmp_path / "previews/skycam_east"
    old = int((clock.now - timedelta(minutes=66)).timestamp()) // 60
    (directory / f"{old}-large.jpg").write_bytes(b"x")
    kept = int((clock.now - timedelta(minutes=60)).timestamp()) // 60
    (directory / f"{kept}-small.jpg").write_bytes(b"x")
    stale_tmp = directory / ".tmp-1-large.jpg"
    stale_tmp.write_bytes(b"x")
    old_time = clock.now.timestamp() - 600
    os.utime(stale_tmp, (old_time, old_time))
    (directory / "unrelated.txt").write_bytes(b"x")
    deletes = db.deletes
    clock.now += timedelta(minutes=1)
    asyncio.run(preview.step())
    names = {p.name for p in directory.iterdir()}
    assert f"{old}-large.jpg" not in names and ".tmp-1-large.jpg" not in names
    assert {f"{kept}-small.jpg", "unrelated.txt"} <= names
    assert db.deletes == deletes + 1


def test_preview_pair_can_resume_but_cannot_replace_either_committed_size(tmp_path: Path) -> None:
    first = derive(_camera_jpeg())
    variant, data, width, height = first[1]
    different = [first[0], (variant, data + b"changed", width, height)]
    assert bundles.install(tmp_path, 73, first)
    originals = {path.name: path.read_bytes() for path in (tmp_path / "73").iterdir()}
    assert set(originals) == {"large.jpg", "small.jpg"}
    assert bundles.install(tmp_path, 73, first)
    assert not bundles.install(tmp_path, 73, different)
    assert {path.name: path.read_bytes() for path in (tmp_path / "73").iterdir()} == originals
    assert [p.name for p in tmp_path.iterdir()] == ["73"]


def test_overlapping_filesystem_writes_cannot_mix_two_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = derive(_camera_jpeg())
    second = [(n, data + b"other", w, h) for n, data, w, h in first]
    barrier = threading.Barrier(2)
    rename = Path.rename

    def install_together(path: Path, target: Path) -> Path:
        barrier.wait(timeout=5)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", install_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda pair: bundles.install(tmp_path, 73, pair), (first, second)))
    assert sorted(results) == [False, True]
    winner = (first, second)[results.index(True)]
    for name, data, _, _ in winner:
        assert (tmp_path / "73" / f"{name}.jpg").read_bytes() == data


def test_share_stall_cannot_publish_an_expired_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sealed(tmp_path, range(0, 1200, 2))
    db, clock = FakeDatabase(), Clock(T0 + timedelta(minutes=20))
    writer = _producer(tmp_path, db, clock)
    install = bundles.install

    def slow_install(directory: Path, generation: int, pair: list[bundles.Derivative]) -> bool:
        okay = install(directory, generation, pair)
        clock.now += timedelta(hours=1)
        return okay

    monkeypatch.setattr(bundles, "install", slow_install)
    assert not asyncio.run(writer.step())
    assert db.rows == []


def test_cleanup_expires_known_pairs_and_leaves_unrecognized_entries(tmp_path: Path) -> None:
    now = T0 + timedelta(minutes=66)
    generation = int(T0.timestamp()) // 60
    first = derive(_camera_jpeg())
    for n in (generation, generation - 1, generation + 1):
        assert bundles.install(tmp_path, n, first)
    # Exactly 65 minutes is still retained. Unknown content in an expired directory stays.
    (tmp_path / str(generation - 1) / "unrelated").write_bytes(b"owned elsewhere")
    (tmp_path / str(generation - 2)).symlink_to(tmp_path / str(generation + 1))
    pending = tmp_path / f".bundle-{generation}-{uuid4().hex}"
    pending.mkdir()
    (pending / "large.jpg").write_bytes(b"incomplete")
    old_time = now.timestamp() - 301
    os.utime(pending, (old_time, old_time))
    bundles.clean(tmp_path, now)
    assert not (tmp_path / str(generation)).exists()
    assert (tmp_path / str(generation - 1) / "unrelated").is_file()
    assert (tmp_path / str(generation - 2)).is_symlink()
    assert (tmp_path / str(generation + 1) / "small.jpg").is_file()
    assert not pending.exists()


def test_stale_preview_writer_cannot_install_or_expire_output(tmp_path: Path) -> None:
    _sealed(tmp_path, range(0, 1200, 2))
    db, clock = FakeDatabase(), Clock(T0 + timedelta(minutes=20))
    writer = _producer(tmp_path, db, clock)
    db.deny_grant = True
    assert not asyncio.run(writer.step())
    assert not (tmp_path / "previews").exists()
    assert not db.rows and not db.deletes
    db.deny_grant = False
    assert asyncio.run(writer.step())
    before = [(tmp_path / r["path"]).read_bytes() for r in db.rows]
    stale = _producer(tmp_path, db, clock)
    clock.now += timedelta(minutes=70)
    db.deny_grant = True
    assert not asyncio.run(stale.step())
    assert [(tmp_path / r["path"]).read_bytes() for r in db.rows] == before


# ---- manifests -------------------------------------------------------------------------------


def _documents(relative: str) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all((ROOT / relative).read_text()) if d]


def test_weather_preview_is_the_only_public_pod_on_staging_and_reads_previews_only() -> None:
    root = yaml.safe_load((ROOT / "deploy/k8s/kustomization.yaml").read_text())
    assert "preview" in root["resources"]
    deployment = next(
        d for d in _documents("deploy/k8s/preview/preview.yaml") if d["kind"] == "Deployment"
    )
    assert int(deployment["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]) >= 2
    pod = deployment["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    # Without fsGroup the 0440 root-owned database files are unreadable and the pod crash-loops.
    assert pod["securityContext"]["fsGroup"] == pod["securityContext"]["runAsGroup"]
    container = pod["containers"][0]
    assert container["command"] == ["weather", "preview"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        assert container[probe]["httpGet"]["path"] == "/healthz"
    staging = next(m for m in container["volumeMounts"] if m["name"] == "staging")
    assert staging == {
        "name": "staging",
        "mountPath": "/previews",
        "subPath": "previews",
        "readOnly": True,
    }
    volume = next(v for v in pod["volumes"] if v["name"] == "staging")
    assert volume["persistentVolumeClaim"] == {"claimName": "weather-staging", "readOnly": True}
    labels = deployment["spec"]["template"]["metadata"]["labels"]
    assert labels["weather.vallery.net/database-role"] == "api"
    # The api has no NFS volume.
    api = next(d for d in _documents("deploy/k8s/application.yaml") if d["kind"] == "Deployment")
    assert all("persistentVolumeClaim" not in v for v in api["spec"]["template"]["spec"]["volumes"])
    policy_doc = _documents("deploy/k8s/preview/network-policy.yaml")[0]
    assert policy_doc["spec"]["podSelector"]["matchLabels"].items() <= labels.items()
    assert policy_doc["spec"]["policyTypes"] == ["Ingress"]
    sources = {
        rule["from"][0]["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]: [
            p["port"] for p in rule["ports"]
        ]
        for rule in policy_doc["spec"]["ingress"]
    }
    assert sources == {"traefik-apps": [8000], "observability": [9000]}
    route = next(
        r
        for doc in _documents("web/e2e/ingress-contract.yaml")
        if doc["kind"] == "IngressRoute"
        for r in doc["spec"]["routes"]
        if r["services"][0]["name"] == "weather-preview"
    )
    assert "/media/previews/" in route["match"] and "/preview$" in route["match"]
    assert route["priority"] > 100


def test_a_burst_of_reads_waits_for_a_reader_instead_of_failing(tmp_path: Path) -> None:
    """A page reads three cameras' previews at once: more reads than readers, all served."""
    gate = threading.Semaphore(0)

    def slow(path: Path, size: int) -> bytes | None:
        gate.acquire(timeout=0.05)
        return _read_file(path, size)

    h = Harness(tmp_path, timeout=1.0, readers=2, read=slow)
    try:
        rows = h.publish()
        h.source.now = rows["large"].timing.first_published_at

        async def burst() -> list[bytes | None]:
            return await asyncio.gather(
                *(
                    h.files.read(r.path, r.bytes, r.sha256)
                    for r in [rows["large"], rows["small"]] * 3
                )
            )

        results = asyncio.run(burst())
        assert all(data is not None for data in results)
        assert h.metrics.files.labels("busy")._value.get() == 0
    finally:
        h.files.close()
