# SPDX-License-Identifier: MIT
"""Publication metrics. Labels are bounded: asset class, camera ID and fixed reason codes."""

from collections.abc import Iterator

from prometheus_client import REGISTRY, Counter
from prometheus_client.core import GaugeMetricFamily

ATTEMPTS = Counter(
    "weather_publish_attempts_total", "Product publish attempts", ["product", "camera"]
)
FAILURES = Counter(
    "weather_publish_failures_total",
    "Failed product publish attempts by fixed reason",
    ["product", "camera", "reason"],
)
READBACK_FAILURES = Counter(
    "weather_publish_readback_failures_total",
    "Objects whose HEAD or GET-and-hash readback did not match the local hash",
    ["class"],
)
OBJECTS = Counter("weather_publish_objects_total", "Objects uploaded and read back", ["class"])
BYTES = Counter("weather_publish_bytes_total", "Bytes uploaded and read back", ["class"])
ORPHANS = Counter("weather_publish_orphans_total", "Upload intents resolved as orphans", ["reason"])
RECONCILED = Counter(
    "weather_publish_reconciled_total",
    "Reconciler actions: committed intents, restored sidecars, aborted multipart uploads",
    ["action"],
)
RECONCILE_ERRORS = Counter(
    "weather_publish_reconcile_errors_total",
    "Reconciler failures by fixed stage",
    ["stage"],
)
PUTS_UNCERTAIN = Counter(
    "weather_publish_put_uncertain_total",
    "Object PUTs that ended without a terminal answer; their durable attempts block deletion",
    ["class"],
)


class PendingAge:
    """An unknown database observation must not be exported as a reassuring zero."""

    def __init__(self) -> None:
        self.value: float | None = None

    def set(self, value: float) -> None:
        self.value = value

    def clear(self) -> None:
        self.value = None

    def describe(self) -> Iterator[GaugeMetricFamily]:
        yield GaugeMetricFamily(
            "weather_publish_oldest_pending_seconds",
            "Database-observed age of the oldest pending upload intent; zero means none",
        )

    def collect(self) -> Iterator[GaugeMetricFamily]:
        metric = next(self.describe())
        value = self.value
        if value is not None:
            metric.add_metric([], value)
        yield metric


OLDEST_PENDING = PendingAge()
REGISTRY.register(OLDEST_PENDING)
