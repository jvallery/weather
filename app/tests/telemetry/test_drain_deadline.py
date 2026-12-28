# SPDX-License-Identifier: MIT
"""Only the drain's own expired deadline reduces its receipt batch."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from weather.telemetry.drain import MAX_BATCH_RECEIPTS, Drain
from weather.telemetry.spool import Receipt, Spool


@pytest.mark.parametrize("failure", ["deadline", "timeout_error", "cancelled"])
def test_only_expired_drain_deadline_shrinks_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    timeout = asyncio.timeout
    deadline: asyncio.Timeout | None = None

    def capture_timeout(delay: float | None) -> asyncio.Timeout:
        nonlocal deadline
        deadline = timeout(delay)
        return deadline

    class Database:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[Database]:
            if failure == "timeout_error":
                # An unrelated connection timeout must not be mistaken for our work bound.
                raise TimeoutError("synthetic connection timeout")
            yield self

        begin_nested = begin

    async def interrupted(self: Drain, db: object, item: Receipt, counts: Counter[str]) -> None:
        if failure == "cancelled":
            raise asyncio.CancelledError
        assert deadline is not None
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    spool = Spool(tmp_path / "spool", 1 << 20)
    try:
        receipts = [Receipt.create(b"{}", spool.incarnation, 1700000000000000000) for _ in range(3)]
        for receipt in receipts:
            assert spool.append(receipt)
        drain = Drain(spool, cast(AsyncEngine, Database()))
        monkeypatch.setattr(asyncio, "timeout", capture_timeout)
        monkeypatch.setattr(Drain, "_receipt", interrupted)
        if failure == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(drain.once())
            assert drain.counts["drain_errors"] == 0
        else:
            assert asyncio.run(drain.once()) == 0
            assert drain.counts["drain_errors"] == 1
        assert drain.batch_size == (1 if failure == "deadline" else MAX_BATCH_RECEIPTS)
        assert [item.receipt for item in spool.batch()] == receipts
        assert drain.counts["committed"] == drain.counts["drain_quarantined"] == 0
        assert drain.last_commit_ns is None
        if failure == "deadline":
            # Even when one receipt times out, retain it for recovery rather than blame data.
            assert asyncio.run(drain.once()) == 0
            assert drain.batch_size == 1
            assert [item.receipt for item in spool.batch()] == receipts
    finally:
        spool.close()
