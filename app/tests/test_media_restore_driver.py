# SPDX-License-Identifier: MIT
"""Weather #77 copy verdict with synthetic catalog and object-store responses."""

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


class MediaRestoreDriverTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_copy_then_delete_one_still_and_unexpected_custody_miss(self):
        rows = [
            Row("smallest", "weather-media", "still", "still-a", "digest", 1, "image/jpeg"),
            Row("restore", "weather-media", "still", "still-b", "digest", 1, "image/jpeg"),
            Row("extra", "weather-media", "video", "video", "digest", 1, "video/mp4"),
            Row("original", "weather-originals", "original", "original", "digest", 1, "image/jpeg"),
        ]
        for missing in (False, True):
            with self.subTest(missing=missing), TemporaryDirectory() as directory:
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

                marked = [rows[0], rows[2]] if missing else [rows[0]]
                connection = AsyncMock()
                connection.execute.side_effect = [
                    SimpleNamespace(all=lambda: rows),
                    SimpleNamespace(all=lambda marked=marked: marked),
                ]
                engine = MagicMock()
                engine.connect.return_value.__aenter__.return_value = connection
                engine.dispose = AsyncMock()
                custody = SimpleNamespace(head=AsyncMock(return_value=True), aclose=AsyncMock())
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
                        ObjectStore=store_factory, StoreError=Exception
                    ),
                }

                async def fetch(_store, key, _size, target, *, missing=missing):
                    if missing and key == "object-custody/weather-media/video":
                        return None
                    target.write_bytes(b"x")
                    return "digest"

                env = {
                    "JOB_NAME": "weather-media-restore-drill-test",
                    "CUSTODY_REGION": "test",
                    "CUSTODY_ACCESS_KEY_ID": "synthetic",
                    "CUSTODY_SECRET_ACCESS_KEY": "synthetic",
                }
                spec = importlib.util.spec_from_file_location(
                    "media_restore_driver", ROOT / "deploy/acceptance/restore/media-drill/driver.py"
                )
                driver = importlib.util.module_from_spec(spec)
                log = MagicMock()
                sys.dont_write_bytecode, before = True, sys.dont_write_bytecode
                try:
                    with patch.dict(sys.modules, modules), patch.dict(os.environ, env):
                        spec.loader.exec_module(driver)
                        with (
                            patch.object(driver, "WORK", root),
                            patch.object(driver, "Path", side_effect=lambda _, ready=ready: ready),
                            patch.object(driver, "fetch", side_effect=fetch),
                            patch.object(
                                driver.subprocess,
                                "run",
                                return_value=SimpleNamespace(stdout="{}", returncode=0),
                            ),
                            patch.object(driver, "probe", return_value=(GOOD_PROBES, 5.0)),
                            patch.object(driver, "log", log),
                        ):
                            code = await driver.main()
                finally:
                    sys.dont_write_bytecode = before

                receipt = next(
                    c.kwargs
                    for c in log.call_args_list
                    if c.kwargs.get("event") == "weather_media_drill_receipt"
                )
                drill.delete.assert_awaited_once_with("still-a")
                self.assertEqual(receipt["deleted"], "still-a")
                self.assertEqual(receipt["run"], "weather-media-restore-drill-test")
                self.assertTrue(receipt["marked_unavailable_exactly_expected"])
                media = receipt["buckets"]["weather-media"]
                self.assertEqual(media["copied"], 3 - int(missing))
                self.assertEqual(media["custody_missing"], int(missing))
                self.assertEqual(receipt["result"], "fail" if missing else "pass")
                self.assertEqual(code, 1 if missing else 0)


class DrillDeleteGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_only_in_the_drill_garage_media_bucket(self):
        spec = importlib.util.spec_from_file_location(
            "media_restore_driver_guard", ROOT / "deploy/acceptance/restore/media-drill/driver.py"
        )
        driver = importlib.util.module_from_spec(spec)
        sys.dont_write_bytecode, before = True, sys.dont_write_bytecode
        try:
            spec.loader.exec_module(driver)
        finally:
            sys.dont_write_bytecode = before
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
