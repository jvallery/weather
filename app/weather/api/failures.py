# SPDX-License-Identifier: MIT
"""Bounded read diagnostics: classify types/codes, never inspect driver error text."""

import logging
import time
from collections.abc import Callable
from threading import Lock
from typing import Literal

from prometheus_client import CollectorRegistry, Counter
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from weather.logs import event

Reason = Literal["timeout", "pool", "connection", "other"]
Reader = Literal["weather", "search", "timelapses", "stills", "keograms"]
REASONS: tuple[Reason, ...] = ("timeout", "pool", "connection", "other")
READERS: tuple[Reader, ...] = ("weather", "search", "timelapses", "stills", "keograms")
LOG_INTERVAL_SECONDS = 60
LOG = logging.getLogger("weather.api.reads")


def failure_reason(error: Exception) -> Reason:
    if isinstance(error, PoolTimeout):
        return "pool"
    if isinstance(error, TimeoutError):
        return "timeout"
    # SQLAlchemy's asyncpg adapter exposes SQLSTATE on orig, not on the wrapper.
    driver = error.orig if isinstance(error, DBAPIError) else error
    code = getattr(driver, "sqlstate", None)
    if isinstance(driver, TimeoutError) or code in ("57014", "55P03"):
        return "timeout"
    if code == "53300":
        return "pool"
    if (
        isinstance(driver, OSError)
        or isinstance(error, DBAPIError) and error.connection_invalidated
        or isinstance(code, str) and (code.startswith("08") or code in ("57P01", "57P02", "57P03"))
    ):
        return "connection"
    return "other"


class ReadFailures:
    """Shared by all API readers; count every failure, log once per reason per minute."""

    def __init__(
        self,
        registry: CollectorRegistry | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.total = Counter(
            "weather_api_read_failures_total",
            "Failed API reads by reader and bounded failure reason",
            ["reader", "reason"],
            registry=registry,
        )
        for reader in READERS:
            for reason in REASONS:
                self.total.labels(reader, reason)
        self._clock = clock
        self._last: dict[Reason, float] = {}
        self._lock = Lock()

    def record(self, reader: Reader, error: Exception) -> None:
        reason = failure_reason(error)
        self.total.labels(reader, reason).inc()
        now = self._clock()
        with self._lock:
            last = self._last.get(reason)
            if last is not None and now - last < LOG_INTERVAL_SECONDS:
                return
            self._last[reason] = now
        event(LOG, "api_read_failed", level=logging.WARNING, reader=reader, reason=reason)
