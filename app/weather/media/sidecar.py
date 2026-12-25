# SPDX-License-Identifier: MIT
"""Public sidecars on the public sun schedule.

The stored object never changes. A video or keogram sidecar already on the public schedule is
served byte for byte. An older one is rewritten when it is served: interval, time map and frame
ranges are those of the public segment, and the details that only describe the stored boundaries
(slot counts, input count, the weather summary, capture times) are left out. The public API gives
measurements for any interval. A sidecar that cannot be read this way is not served.
"""

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, datetime
from fractions import Fraction
from typing import Any
from uuid import UUID

from weather.publish.model import EMBARGO, SIDECAR_LIMIT
from weather.timemodel import PublicSchedule, ScheduleError, Segment

from .origin import Body, Representation, Unavailable

KEOGRAM_BINS = 1440
Document = dict[str, Any]


def _ratio(value: Fraction) -> dict[str, int]:
    return {"numerator": value.numerator, "denominator": value.denominator}


def _ranges(items: list[Any], stored: int, frames: int) -> list[list[int]]:
    """Half-open frame ranges cut to the public frame count; one at the end moves with
    the end."""
    result = []
    for first, last in items:
        if last == stored:
            first, last = first and max(first + frames - stored, 0), frames
        if first < min(last, frames):
            result.append([first, min(last, frames)])
    return result


def _video(document: Document, segment: Segment) -> Document:
    stored, frames = int(document["time_map"]["frames"]), segment.frame_count
    exposure = document["coverage"]["exposure"]
    gaps = _ranges(exposure["gaps"], stored, frames)
    shares = list(exposure["frames"])[:frames]
    shares += shares[-1:] * (frames - len(shares))
    filled = []
    # The first sidecars were written before gaps were filled and have no such list.
    for run in exposure.get("filled", []):
        for first, last in _ranges([(run["first"], run["last"])], stored, frames):
            filled.append({**run, "first": first, "last": last})
    provenance = {k: v for k, v in document["provenance"].items() if k != "inputs"}
    builds = []
    for build in provenance["mezzanine_builds"]:
        for first, last in _ranges([(build["first"], build["last"])], stored, frames):
            builds.append({**build, "first": first, "last": last})
    return {
        **document,
        "label": segment.label,
        "time_map": {
            **document["time_map"],
            "frames": frames,
            "terminal_ticks": frames * 1000,
            "source_step_seconds": _ratio(segment.frame_map.source_step),
        },
        "coverage": {
            "slots": {"fraction": round(document["coverage"]["slots"]["fraction"], 3)},
            "exposure": {
                **exposure,
                "rendered": frames - sum(last - first for first, last in gaps),
                "gaps": gaps,
                **({"filled": filled} if "filled" in exposure else {}),
                "frames": shares,
            },
        },
        "renditions": [{**item, "frames": frames} for item in document["renditions"]],
        "provenance": {**provenance, "mezzanine_builds": builds},
        "weather": None,
    }


def _keogram(document: Document, segment: Segment) -> Document:
    step = segment.frame_map.source_step * segment.frame_count / KEOGRAM_BINS
    return {
        **{k: v for k, v in document.items() if k != "captures"},
        "bins": {**document["bins"], "step_seconds": _ratio(step)},
    }


def public_document(document: Document, schedule: PublicSchedule) -> Document:
    """The document itself when it is on the public schedule, else its public form."""
    segment = schedule.segment(date.fromisoformat(document["cycle_date"]), document["segment"])
    interval = document["source_interval"]
    keogram = document.get("product") == "keogram"
    if (
        datetime.fromisoformat(interval["start"]) == segment.start
        and datetime.fromisoformat(interval["end"]) == segment.end
        and (keogram or document["time_map"]["frames"] == segment.frame_count)
    ):
        return document
    changed = _keogram(document, segment) if keogram else _video(document, segment)
    return {
        **changed,
        "source_interval": {"start": segment.start.isoformat(), "end": segment.end.isoformat()},
        "public_not_before": (segment.end + EMBARGO).isoformat(),
    }


class SidecarResolver:
    """An asset resolver whose sidecars carry their public bytes. Eligibility stays with the
    wrapped resolver, so a refused asset is refused before anything is read."""

    def __init__(
        self,
        resolve: Callable[[UUID], Awaitable[Representation | None]],
        body: Body | None,
        schedule: PublicSchedule,
    ) -> None:
        self._resolve, self._body, self._schedule = resolve, body, schedule

    async def __call__(self, identity: UUID) -> Representation | None:
        found = await self._resolve(identity)
        if found is None or not found.locator.startswith("sidecar/"):
            return found
        if self._body is None:
            raise Unavailable("store")
        if found.length > SIDECAR_LIMIT:
            return None
        async with self._body.open(found, 0, found.length - 1) as chunks:
            data = b"".join([chunk async for chunk in chunks])
        try:
            document = json.loads(data)
            public = public_document(document, self._schedule)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, ScheduleError):
            return None
        if public is not document:
            data = json.dumps(public, sort_keys=True, separators=(",", ":")).encode()
        return replace(
            found, data=data, length=len(data), sha256=hashlib.sha256(data).hexdigest()
        )
