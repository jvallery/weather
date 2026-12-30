# SPDX-License-Identifier: MIT
"""The media drill's RPO candidate query, as the script has it, on the CI database."""

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine
from weather.db.models import metadata

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("WEATHER_CI_IN_CLUSTER") != "1", reason="CI validation image required"
    ),
]
SCRIPT = (
    Path(__file__).resolve().parents[2] / "deploy/acceptance/restore/media-drill/catalog-init.sh"
)
HOUR = 3600
INSERT = """INSERT INTO weather.media_asset(class,bucket,visibility,sha256,extension,object_key,
  bytes,content_type,public_not_before,published_at,created_at)
VALUES(CAST(:class AS varchar),:bucket,:visibility,CAST(:sha AS varchar),'webp',
  :class || '/' || :sha || '.webp',1,'image/webp',:public,:public,
  date_trunc('hour', now()) - make_interval(secs => :ago))"""


def test_each_candidate_knows_the_next_row_of_its_bucket() -> None:
    found = re.search(
        r'q "(SELECT coalesce\(json_agg.*?)" > /work/rpo-candidates', SCRIPT.read_text(), re.S
    )
    assert found
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"])
    socket = Path(str(url.query.get("host", "")))
    if url.database != "weather_ci" or not socket.parent.name.startswith("weather-schema-ci."):
        pytest.fail("Integration requires its disposable socket-only database")

    async def run() -> tuple[list[dict], int]:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as c:
                tables = ",".join("weather." + t.name for t in metadata.sorted_tables)
                await c.execute(text("TRUNCATE TABLE " + tables + " CASCADE"))
                now = (await c.execute(text("SELECT now()"))).scalar_one()
                # Media: a 30 h gap, then two rows of one transaction. Originals: one between.
                for number, (kind, ago) in enumerate(
                    (
                        ("still", 32 * HOUR),
                        ("still", 2 * HOUR),
                        ("still", 2 * HOUR),
                        ("original", 20 * HOUR),
                    )
                ):
                    original = kind == "original"
                    await c.execute(
                        text(INSERT),
                        {
                            "class": kind,
                            "bucket": "weather-originals" if original else "weather-media",
                            "visibility": "private" if original else "public",
                            "sha": hashlib.sha256(str(number).encode()).hexdigest(),
                            "public": None if original else now,
                            "ago": ago,
                        },
                    )
                raw = (await c.exec_driver_sql(found[1])).scalar_one()
                base = (
                    await c.execute(
                        text("SELECT extract(epoch FROM date_trunc('hour', now()))::bigint")
                    )
                ).scalar_one()
                return (raw if isinstance(raw, list) else json.loads(raw)), base
        finally:
            await engine.dispose()

    candidates, base = asyncio.run(run())
    media, originals = (
        [
            tuple(
                None if c[key] is None else (base - c[key]) // HOUR
                for key in ("created_epoch", "next_created_epoch")
            )
            for c in candidates
            if c["bucket"] == bucket
        ]
        for bucket in ("weather-media", "weather-originals")
    )
    assert [created for created, _ in media] == [2, 2, 32]
    assert {following for _, following in media[:2]} == {None, 2}
    # The gap is not lateness: the next row is dated by its own age.
    assert media[2] == (32, 2)
    assert originals == [(20, None)]
