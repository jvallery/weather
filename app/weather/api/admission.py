# SPDX-License-Identifier: MIT
"""Admission for history reads: few at once, a short bounded queue, and room for others.

A history read (observations, aggregates, almanac) holds one of `slots` for its whole request.
Expensive reads together hold at most `heavy` of them, so a cheap one always finds a lane, and one
client runs one read at a time; its next ones wait. A read that cannot start waits at most
`wait_seconds` in a queue of `queue` entries, of which one client holds `client_queue`. Anything
beyond that is refused at once (`Busy`, a 429) instead of piling up.
"""

import asyncio
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field


class Busy(Exception):
    """The read was not admitted; `reason` labels the metric."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


REASONS = ("client_limit", "queue_full", "wait")


@dataclass(eq=False)
class _Read:
    client: str | None
    heavy: bool
    started: asyncio.Event = field(default_factory=asyncio.Event)


class Admission:
    def __init__(
        self,
        *,
        slots: int = 3,
        heavy: int = 2,
        queue: int = 12,
        client_queue: int = 8,
        # Longer than a year view takes (about 4 s), so the third at once still gets its turn; the
        # total stays below the 12 s after which the web gives up.
        wait_seconds: float = 6.0,
        total_seconds: float = 11.0,
    ) -> None:
        self._slots, self._heavy = slots, heavy
        self._queue, self._client_queue = queue, client_queue
        self._wait_seconds, self._total_seconds = wait_seconds, total_seconds
        self._running: set[_Read] = set()
        # In arrival order; every entry is one that could not start yet.
        self._waiting: list[_Read] = []

    def _fits(self, read: _Read) -> bool:
        return (
            len(self._running) < self._slots
            and not (read.heavy and sum(r.heavy for r in self._running) >= self._heavy)
            and not (read.client and any(r.client == read.client for r in self._running))
        )

    def _start_waiting(self) -> None:
        for read in list(self._waiting):
            if self._fits(read):
                self._waiting.remove(read)
                self._running.add(read)
                read.started.set()

    def _leave(self, read: _Read) -> None:
        if read in self._running:
            self._running.remove(read)
            self._start_waiting()
        elif read in self._waiting:
            self._waiting.remove(read)

    @asynccontextmanager
    async def enter(self, client: str | None, *, heavy: bool) -> AsyncIterator[float]:
        """Hold a slot; yields the monotonic instant by which the whole request must end."""
        deadline = time.monotonic() + self._total_seconds
        read = _Read(client, heavy)
        try:
            if self._fits(read):
                self._running.add(read)
            else:
                if client and Counter(r.client for r in self._waiting)[client] >= (
                    self._client_queue
                ):
                    raise Busy("client_limit")
                if len(self._waiting) >= self._queue:
                    raise Busy("queue_full")
                self._waiting.append(read)
                try:
                    async with asyncio.timeout(self._wait_seconds):
                        await read.started.wait()
                except TimeoutError:
                    # A slot given in the same instant is still ours.
                    if not read.started.is_set():
                        raise Busy("wait") from None
            yield deadline
        finally:
            self._leave(read)
