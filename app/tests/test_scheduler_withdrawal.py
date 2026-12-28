# SPDX-License-Identifier: MIT
"""Exercise the installed outbox route and its fenced withdrawal callback."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from weather.ai import store
from weather.db import jobs
from weather.scheduler import handlers, outbox, registry, runner


def test_outbox_withdrawal_commits_search_and_all_visual_events_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 2, 12, tzinfo=UTC)
    video, row_id, job_id = (UUID(int=n) for n in (1, 2, 3))
    payload = {"target": "video", "id": str(video)}
    row = {
        "id": row_id,
        "topic": "media.withdrawn",
        "payload": payload,
        "not_before": now,
        "deadline": now + timedelta(hours=1),
    }
    dispatched = Mock()
    dispatched.mappings.return_value.all.return_value = [row]
    keys = Mock()
    keys.scalar_one_or_none.return_value = ["visual:b", "visual:a"]
    connection = Mock(execute=AsyncMock(side_effect=[dispatched, Mock(), Mock(), keys]))
    enqueue = AsyncMock(return_value=job_id)
    documents = AsyncMock()
    events = AsyncMock()
    complete = AsyncMock(return_value=True)
    transaction = []

    class Clock:
        @staticmethod
        def now(tz: object) -> datetime:
            return now

    @asynccontextmanager
    async def fenced(engine: object, job: jobs.Job):
        transaction.append("begin")
        yield connection
        documents.assert_awaited_once_with(connection, video)
        assert events.await_args_list == [
            ((connection, "visual:a", now), {}),
            ((connection, "visual:b", now), {}),
        ]
        complete.assert_awaited_once_with(connection, job, None)
        transaction.append("commit")

    monkeypatch.setattr(handlers, "datetime", Clock)
    monkeypatch.setattr(outbox, "enqueue", enqueue)
    monkeypatch.setattr(store.documents, "withdraw", documents)
    monkeypatch.setattr(store, "withdraw_event", events)
    monkeypatch.setattr(registry, "fenced_transaction", fenced)
    monkeypatch.setattr(registry, "complete", complete)

    async def check() -> None:
        routes = runner.installed_registry()
        assert await outbox.dispatch(connection, routes) == 1
        enqueue.assert_awaited_once_with(
            connection,
            kind=handlers.MEDIA_KIND,
            key=f"outbox:{row_id}",
            payload=payload,
            not_before=now,
            deadline=row["deadline"],
        )
        assert connection.execute.await_args_list[1].args[1] == {
            "job_id": job_id,
            "id": row_id,
        }
        context = registry.JobContext(
            Mock(), jobs.Job(job_id, handlers.MEDIA_KIND, payload, row["deadline"], 1)
        )
        await routes.handler(context.job.kind)(context)
        assert context.committed
        assert transaction == ["begin", "commit"]
        # Both SQL reads must target the withdrawn video, inside the fenced transaction.
        assert connection.execute.await_count == 4
        assert all(
            call.args[1] == {"video": video} for call in connection.execute.await_args_list[2:]
        )

    asyncio.run(check())
