# SPDX-License-Identifier: MIT
"""Weather #77 copy verdict with synthetic catalog and object-store responses."""

import hashlib
import importlib.util
import json
import os
import sys
import unittest
from collections import namedtuple
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]
Row = namedtuple("Row", "id bucket asset_class object_key sha256 bytes content_type")


GOOD_PROBES = {
    "day_page_status": 200,
    "day_page_has_media": True,
    "day_page_mentions_unavailable": True,
    "media_restored_still_status": 200,
    "media_deleted_status": 404,
    "media_original_status": 404,
}


class FakeStoreError(RuntimeError):
    def __init__(self, status):
        super().__init__("synthetic object-store error")
        self.status = status


class FakeSpan:
    def __init__(self, body):
        self.body = body
        self.closed = False

    async def chunks(self, _chunk_size):
        for chunk in self.body:
            yield bytes([chunk])

    async def aclose(self):
        self.closed = True


def load_driver():
    spec = importlib.util.spec_from_file_location(
        "media_restore_driver", ROOT / "deploy/acceptance/restore/media-drill/driver.py"
    )
    driver = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode, before = True, sys.dont_write_bytecode
    try:
        spec.loader.exec_module(driver)
    finally:
        sys.dont_write_bytecode = before
    return driver


class MediaRestoreDriverTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_copy_and_receipts_for_unreadable_or_corrupt_objects(self):
        digest = hashlib.sha256(b"ok").hexdigest()
        rows = [
            Row("smallest", "weather-media", "still", "still-a", digest, 2, "image/jpeg"),
            Row("restore", "weather-media", "still", "still-b", digest, 2, "image/jpeg"),
            Row("extra", "weather-media", "video", "video", digest, 2, "video/mp4"),
            Row("original", "weather-originals", "original", "original", digest, 2, "image/jpeg"),
        ]
        for failure in (None, 403, 404, 416, "checksum"):
            with self.subTest(failure=failure), TemporaryDirectory() as directory:
                root = Path(directory)
                ready = root / "ready"
                ready.touch()
                (root / "drill-day").write_text("2026-10-29\n")
                (root / "catalog.json").write_text(json.dumps({"start_epoch": 1}))
                (root / "rpo-candidates.json").write_text(
                    json.dumps(
                        [
                            {
                                "bucket": "weather-media",
                                "object_key": "still-b",
                                "created_epoch": 1,
                            },
                            {
                                "bucket": "weather-originals",
                                "object_key": "original",
                                "created_epoch": 1,
                            },
                        ]
                    )
                )

                marked = [rows[0], rows[2]] if failure else [rows[0]]
                connection = AsyncMock()
                connection.execute.side_effect = [
                    SimpleNamespace(all=lambda: rows),
                    SimpleNamespace(all=lambda marked=marked: marked),
                ]
                engine = MagicMock()
                engine.connect.return_value.__aenter__.return_value = connection
                engine.dispose = AsyncMock()
                spans = []

                async def open_span(key, first, last, size, *, failure=failure, spans=spans):
                    self.assertEqual((first, last, size), (0, 1, 2))
                    body = b"ok"
                    if key == "object-custody/weather-media/video":
                        if isinstance(failure, int):
                            raise FakeStoreError(failure)
                        if failure == "checksum":
                            body = b"no"  # Same size: only the real SHA-256 can reject this.
                    span = FakeSpan(body)
                    spans.append(span)
                    return span

                custody = SimpleNamespace(
                    open_span=AsyncMock(side_effect=open_span),
                    head=AsyncMock(return_value=True),
                    aclose=AsyncMock(),
                )
                # The drill Garage: after the delete, HEAD finds nothing.
                drill = SimpleNamespace(
                    _origin="http://127.0.0.1:3900",
                    bucket="weather-media",
                    put=AsyncMock(),
                    delete=AsyncMock(),
                    head=AsyncMock(return_value=None),
                    aclose=AsyncMock(),
                )
                store_factory = MagicMock(return_value=custody)
                store_factory.from_environment.return_value = drill
                modules = {
                    "sqlalchemy": SimpleNamespace(text=str),
                    "weather.db.connection": SimpleNamespace(
                        create_database_engine=lambda engine=engine: engine,
                        wait_for_database=AsyncMock(),
                    ),
                    "weather.publish.objects": SimpleNamespace(
                        ObjectStore=store_factory, StoreError=FakeStoreError
                    ),
                }

                env = {
                    "JOB_NAME": "weather-media-restore-drill-test",
                    "CUSTODY_REGION": "test",
                    "CUSTODY_ACCESS_KEY_ID": "synthetic",
                    "CUSTODY_SECRET_ACCESS_KEY": "synthetic",
                }
                driver = load_driver()
                log = MagicMock()
                with (
                    patch.dict(sys.modules, modules),
                    patch.dict(os.environ, env),
                    patch.object(driver, "WORK", root),
                    patch.object(driver, "Path", side_effect=lambda _, ready=ready: ready),
                    patch.object(
                        driver.subprocess,
                        "run",
                        return_value=SimpleNamespace(stdout="{}", returncode=0),
                    ),
                    patch.object(driver, "probe", return_value=(GOOD_PROBES, 5.0)),
                    patch.object(driver, "log", log),
                ):
                    code = await driver.main()

                receipt = next(
                    c.kwargs
                    for c in log.call_args_list
                    if c.kwargs.get("event") == "weather_media_drill_receipt"
                )
                drill.delete.assert_awaited_once_with("still-a")
                self.assertEqual(receipt["deleted"], "still-a")
                self.assertEqual(receipt["run"], "weather-media-restore-drill-test")
                self.assertEqual(
                    receipt["marked_unavailable_exactly_expected"], failure != "checksum"
                )
                # A good RPO read and site probes cannot hide a positive-copy failure.
                self.assertTrue(receipt["rpo_ok"])
                media = receipt["buckets"]["weather-media"]
                self.assertEqual(media["copied"], 3 - int(failure is not None))
                self.assertEqual(media["custody_missing"], int(failure in (404, 416)))
                self.assertEqual(media["custody_missing_or_not_allowed"], int(failure == 403))
                self.assertEqual(
                    receipt["custody_read_failures"],
                    [
                        {
                            "bucket": "weather-media",
                            "object_key": "video",
                            "status": 403,
                            "reason": "missing or not allowed",
                        }
                    ]
                    if failure == 403
                    else [],
                )
                self.assertEqual(receipt["sha256_mismatches"], int(failure == "checksum"))
                self.assertEqual(
                    receipt["mismatched_keys"],
                    ["weather-media/video"] if failure == "checksum" else [],
                )
                self.assertEqual(receipt["result"], "fail" if failure else "pass")
                self.assertEqual(code, 1 if failure else 0)
                self.assertEqual(drill.put.await_count, 4 - int(failure is not None))
                if failure:
                    self.assertNotIn("video", [c.args[0] for c in drill.put.await_args_list])
                custody.open_span.assert_awaited()
                self.assertTrue(all(span.closed for span in spans))
                self.assertFalse((root / "object.tmp").exists())

    async def test_fetch_only_treats_404_and_416_as_missing(self):
        driver = load_driver()
        modules = {"weather.publish.objects": SimpleNamespace(StoreError=FakeStoreError)}
        for status in (403, 404, 416, 500):
            with self.subTest(status=status), TemporaryDirectory() as directory:
                target = Path(directory) / "object.tmp"
                error = FakeStoreError(status)
                custody = SimpleNamespace(open_span=AsyncMock(side_effect=error))
                with patch.dict(sys.modules, modules):
                    if status in (404, 416):
                        self.assertIsNone(await driver.fetch(custody, "synthetic-key", 2, target))
                    else:
                        with self.assertRaises(FakeStoreError) as raised:
                            await driver.fetch(custody, "synthetic-key", 2, target)
                        self.assertIs(raised.exception, error)
                custody.open_span.assert_awaited_once_with("synthetic-key", 0, 1, 2)
                self.assertFalse(target.exists())


class DrillDeleteGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_only_in_the_drill_garage_media_bucket(self):
        driver = load_driver()
        for origin, bucket, allowed in (
            ("http://127.0.0.1:3900", "weather-media", True),
            ("http://garage.example:3900", "weather-media", False),
            ("https://s3.example.com", "weather-media", False),
            ("http://127.0.0.1:3900", "weather-originals", False),
        ):
            with self.subTest(origin=origin, bucket=bucket):
                store = SimpleNamespace(_origin=origin, bucket=bucket, delete=AsyncMock())
                if allowed:
                    await driver.drill_delete(store, "k")
                    store.delete.assert_awaited_once_with("k")
                else:
                    with self.assertRaises(RuntimeError):
                        await driver.drill_delete(store, "k")
                    store.delete.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
