# SPDX-License-Identifier: MIT
"""Sidecar repair observes real lifecycle state, delete fences and row locks."""

import asyncio
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from test_publish_integration import (
    DEADLINE,
    clean_test_database,  # noqa: F401 -- shared autouse fixture
    engine,
    media,
    stores,
    video,
)
from weather.publish import catalog
from weather.publish.publisher import Publisher
from weather.publish.reconcile import reconcile
from weather.scheduler.lifecycle import LifecycleSettings, expire, gc

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("transition", ["available", "expired", "collected", "fenced"])
@pytest.mark.parametrize("mutate", [False, True], ids=["guarded", "broken-guard"])
def test_sidecar_repair_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: str, mutate: bool,
) -> None:
    async def check() -> None:
        db = engine()
        buckets = stores()
        store = buckets["weather-media"]
        settings = LifecycleSettings(
            retention_enabled=True, gc_enabled=True,
            pitr_window_days=30, b2_version_retention_days=40,
        )
        try:
            published = await Publisher(db, buckets).publish(
                video(media(tmp_path), day=date(2020, 1, 1)),
                expected_revision=0, deadline=DEADLINE,
            )
            async with db.connect() as connection:
                snapshot = await catalog.current_sidecars(connection, after=None, limit=100)
            assert len(snapshot) == 1 and snapshot[0].id == published.assets["sidecar"]
            key = snapshot[0].object_key
            await store.delete(key)

            original_head = store.head
            changed = False

            async def head(object_key: str) -> Any:
                nonlocal changed
                if object_key == key and not changed:
                    changed = True
                    # The inline copy was already read. The lifecycle changes before PUT.
                    if transition in ("expired", "collected"):
                        assert (await expire(db, settings))["expired"] > 0
                    if transition == "collected":
                        async with db.begin() as connection:
                            await connection.execute(text(
                                "UPDATE weather.media_asset SET state_changed_at="
                                "clock_timestamp()-interval '100 days' WHERE state='expired'"
                            ))
                        assert (await gc(db, store, settings))["deleted"] > 0
                        async with db.connect() as connection:
                            assert (await connection.execute(text(
                                "SELECT count(*) FROM weather.object_delete "
                                "WHERE object_key=:key AND action='gc_deleted' "
                                "AND completed_at IS NOT NULL"
                            ), {"key": key})).scalar_one() == 1
                            assert (await connection.execute(text(
                                "SELECT count(*) FROM weather.object_event "
                                "WHERE object_key=:key AND action='gc_deleted'"
                            ), {"key": key})).scalar_one() == 1
                            assert (await connection.execute(text(
                                "SELECT count(*) FROM weather.object_delete "
                                "WHERE object_key=:key AND completed_at IS NULL"
                            ), {"key": key})).scalar_one() == 0
                    if transition == "fenced":
                        async with db.begin() as connection:
                            await connection.execute(text(
                                "INSERT INTO weather.object_delete "
                                "(bucket,object_key,action,asset_id,reason,actor) "
                                "VALUES ('weather-media',:key,'gc_deleted',:id,'tombstone','gc')"
                            ), {"key": key, "id": snapshot[0].id})
                return await original_head(object_key)

            monkeypatch.setattr(store, "head", head)
            if mutate:
                # Exercise the regression oracle too: bypass protection for retired/fenced
                # assets, or wrongly reject the available control. Each must fail below.
                monkeypatch.setattr(catalog, "lock_sidecar_repair", AsyncMock(
                    return_value=transition != "available",
                ))
                monkeypatch.setattr(catalog, "lock_objects", AsyncMock())
            result = await reconcile(db, buckets, older_than=timedelta(0))
            assert changed
            assert result["errors"] == 0
            assert result["sidecars_restored"] == int(transition == "available"), (
                "repair eligibility"
            )
            assert (await original_head(key) is not None) == (transition == "available")
            # A fresh inventory also excludes retired assets; repeated passes cannot revive them.
            async with db.connect() as connection:
                candidates = await catalog.current_sidecars(connection, after=None, limit=100)
                assert bool(candidates) == (transition in ("available", "fenced"))
                if transition == "fenced":
                    assert (await connection.execute(text(
                        "SELECT count(*) FROM weather.object_delete "
                        "WHERE object_key=:key AND completed_at IS NULL"
                    ), {"key": key})).scalar_one() == 1
            assert (await reconcile(db, buckets))["sidecars_restored"] == 0
        finally:
            for each in buckets.values():
                await each.aclose()
            await db.dispose()

    if mutate:
        with pytest.raises(AssertionError, match="repair eligibility"):
            asyncio.run(check())
    else:
        asyncio.run(check())
