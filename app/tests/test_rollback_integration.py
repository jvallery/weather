# SPDX-License-Identifier: MIT
"""Going back to an older image when the database already has a newer revision.

docs/operations/deploy.md, "Roll back across a migration": this checkout is the previous
application. A copy of its migrations with one more revision stands for the newer release.
Run only through scripts/ci_integration.sh in the CI validation image.
"""

import asyncio
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import URL, make_url, text
from sqlalchemy.ext.asyncio import create_async_engine
from weather.api.cursors import CursorCodec
from weather.api.service import WeatherService
from weather.api.source import WeatherReader
from weather.db import jobs

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("WEATHER_CI_IN_CLUSTER") != "1", reason="CI validation image required"
    ),
]
ROOT = Path(__file__).resolve().parents[2]
DATABASE = "weather_ci_rollback"
NEWER = "ci_newer_release"
# An expand-only revision: what an older image must be able to work beside.
REVISION = f'''
from alembic import op
revision = "{NEWER}"
down_revision = "{{head}}"
branch_labels = None
depends_on = None
def upgrade():
    op.execute("ALTER TABLE weather.job ADD COLUMN ci_newer text")
    op.execute("CREATE TABLE weather.ci_newer (id integer PRIMARY KEY)")
'''


def address(role: str, database: str = DATABASE) -> URL:
    url = make_url(os.environ["WEATHER_CI_ADMIN_DATABASE_URL"])
    socket = Path(str(url.query.get("host", "")))
    if url.database != "weather_ci" or not socket.parent.name.startswith("weather-schema-ci."):
        pytest.fail("Integration requires its disposable socket-only database")
    return url.set(username=role, database=database)


def sql(statement: str, database: str = DATABASE) -> list[tuple]:
    async def run() -> list[tuple]:
        engine = create_async_engine(address("postgres", database), isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as connection:
                result = await connection.execute(text(statement))
                return [tuple(row) for row in result] if result.returns_rows else []
        finally:
            await engine.dispose()

    return asyncio.run(run())


def hook(release: Path) -> subprocess.CompletedProcess[str]:
    """The command of Job weather-migrate, in an image whose files are `release`."""
    return subprocess.run(
        [sys.executable, "-m", "weather.db.migrate"],
        cwd=release,
        env={
            **os.environ,
            "PYTHONPATH": str(release / "app"),
            "WEATHER_CI_DATABASE_URL": address("weather_migrator").render_as_string(False),
        },
        capture_output=True,
        text=True,
        timeout=240,
    )


def revision() -> str:
    ((found,),) = sql("SELECT version_num FROM public.alembic_version")
    return found


@pytest.fixture
def newer(tmp_path: Path) -> Iterator[Path]:
    """An empty database, and a copy of this release's files for the newer one."""
    release = tmp_path / "newer"
    for part in ("app/migrations", "app/weather"):
        shutil.copytree(ROOT / part, release / part, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "alembic.ini", release)
    sql(f"DROP DATABASE IF EXISTS {DATABASE}", "weather_ci")
    sql(f"CREATE DATABASE {DATABASE} OWNER weather_migrator", "weather_ci")
    sql("CREATE EXTENSION vector")
    yield release
    sql(f"DROP DATABASE {DATABASE} WITH (FORCE)", "weather_ci")


async def previous_application_works() -> None:
    """This checkout's API reads as its own role, and its worker takes and ends a job."""
    now = datetime.now(UTC)
    api, worker = (create_async_engine(address(role)) for role in ("weather_api", "weather_worker"))
    try:
        weather = WeatherService(
            WeatherReader(api), CursorCodec(b"x" * 32), registry=CollectorRegistry()
        )
        await weather.refresh()
        assert weather.ready()
        async with worker.begin() as connection:
            await jobs.enqueue(
                connection,
                kind="ci",
                key="rollback",
                payload={},
                not_before=now - timedelta(minutes=1),
                deadline=now + timedelta(hours=1),
            )
        async with worker.begin() as connection:
            job = await jobs.claim(connection, kinds=["ci"])
            assert job is not None and await jobs.complete(connection, job)
    finally:
        await api.dispose()
        await worker.dispose()


def test_an_older_image_goes_back_only_beside_the_newer_hook(newer: Path) -> None:
    first = hook(ROOT)
    assert first.returncode == 0, first.stderr
    added = newer / "app/migrations/versions/9999_ci_newer.py"
    added.write_text(REVISION.format(head=revision()))
    release = hook(newer)
    assert release.returncode == 0, release.stderr
    assert revision() == NEWER

    # A plain revert of the pin: the older hook does not know the revision, and Argo CD stops here.
    reverted = hook(ROOT)
    assert reverted.returncode != 0
    assert f"Can't locate revision identified by '{NEWER}'" in reverted.stdout + reverted.stderr
    assert revision() == NEWER

    # The written way back: the hook keeps the newer image and has nothing to do.
    kept = hook(newer)
    assert kept.returncode == 0, kept.stderr
    assert revision() == NEWER
    asyncio.run(previous_application_works())
