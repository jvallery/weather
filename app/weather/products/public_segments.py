# SPDX-License-Identifier: MIT
"""Stored segment rows as the public sees them, on the public sun schedule.

Segments planned before the public schedule keep their stored boundaries and media. Whatever
repeats a boundary (interval, frame count, coverage, playback offsets) is given here for the
public segment of the same cycle date and kind instead. A row already on the
public schedule passes unchanged. `coarse` marks a changed row for the builders.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from math import ceil
from typing import Any

from weather.timemodel import PublicSchedule, Segment, day_for
from weather.timemodel.public import NEAR

HOUR = timedelta(hours=1)
FPS = 60
# Frames the analysis samples from an hour window (`weather.ai.windows.SAMPLES`).
SAMPLES = 8
# `Asset.bytes` of a sidecar that is rewritten when served: an upper bound in this unit.
SIDECAR_UNIT = 16 * 1024

Row = dict[str, Any]
Stored = Mapping[str, Any]


def _hour(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _committed(row: Stored) -> Row:
    value = row.get("committed_at")
    return {} if value is None else {"committed_at": _hour(value)}


def _on_hour(value: datetime) -> bool:
    return value == _hour(value)


def _edge(segment: Segment, lo: datetime, hi: datetime) -> tuple[bool, bool]:
    """Whether a stored window touches a segment edge that lies close to a full hour. There the
    stored edge can be in another hour than the public one, so the hour next to it is not told
    apart from the cut-short one."""
    start, end = segment.start, segment.end
    at_start = not _on_hour(lo) and lo < start + HOUR or abs(lo - start) <= NEAR
    at_end = not _on_hour(hi) and hi > end - HOUR or abs(hi - end) <= NEAR
    at_start = at_start or hi <= start + NEAR
    at_end = at_end or lo >= end - NEAR
    return at_start and _near_hour(start), at_end and _near_hour(end)


def _near_hour(value: datetime) -> bool:
    return _hour(value - NEAR) != _hour(value + NEAR)


def _window(segment: Segment, lo: datetime, hi: datetime) -> tuple[datetime, datetime]:
    """A stored hour window inside the public segment. Windows are cut at UTC hours; any other
    edge is the segment's own."""
    start = max(segment.start, lo) if _on_hour(lo) else segment.start
    end = min(segment.end, hi) if _on_hour(hi) else segment.end
    at_start, at_end = _edge(segment, lo, hi)
    if at_start:
        start, end = segment.start, max(end, _hour(segment.start + NEAR) + HOUR)
    if at_end:
        start, end = min(start, _hour(segment.end - NEAR)), segment.end
    return start, end


def video_row(schedule: PublicSchedule, row: Stored) -> Row:
    """A `public_api.videos` row: starts_at, ends_at, frames and committed_at."""
    segment = schedule.segment(row["cycle_date"], row["segment"])
    frames = segment.frame_count if row["frames"] else row["frames"]
    if (row["starts_at"], row["ends_at"], row["frames"]) == (segment.start, segment.end, frames):
        return dict(row)
    return {
        **row,
        **_committed(row),
        "starts_at": segment.start,
        "ends_at": segment.end,
        "frames": frames,
        "coarse": True,
    }


def keogram_row(schedule: PublicSchedule, row: Stored) -> Row:
    """A `public_api.keograms` row, with the interval and frames of its video."""
    segment = schedule.segment(row["cycle_date"], row["segment"])
    public: Row = {"starts_at": segment.start, "ends_at": segment.end}
    if row["video_id"] is not None:
        public |= {"video_starts_at": segment.start, "video_ends_at": segment.end}
        if row["video_frames"]:
            public["video_frames"] = segment.frame_count
    if all(row[name] == value for name, value in public.items()):
        return dict(row)
    return {**row, **_committed(row), **public, "coarse": True}


def search_row(schedule: PublicSchedule, row: Stored) -> Row:
    """A search document row: the video interval and, when selected, the cited one."""
    # Both segments of a cycle start on its local date.
    segment = schedule.segment(day_for(row["video_start"]).local_date, row["segment"])
    result = {**row, "video_start": segment.start, "video_end": segment.end}
    if "source_start" not in row:
        return result
    start, end = segment.start, segment.end
    if row["kind"] != "video":
        start, end = _window(segment, row["source_start"], row["source_end"])
    result |= {"source_start": start, "source_end": end}
    if row["media_start_seconds"] is not None:
        # The first frame whose source centre is not before the cited start.
        step = segment.frame_map.source_step
        offset = Fraction((start - segment.start) // timedelta(microseconds=1), 10**6)
        frame = max(ceil(offset / step - Fraction(1, 2)), 0)
        result["media_start_seconds"] = min(frame, segment.frame_count - 1) / FPS
    return result


def _text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _coverage(stored: Stored, segment: Segment) -> Row:
    gaps: list[tuple[datetime, datetime]] = []
    for gap in stored["gaps"]:
        lo, hi = (datetime.fromisoformat(gap[name]) for name in ("start", "end"))
        found = _window(segment, lo, hi)
        if found not in gaps:
            gaps.append(found)
    # The public segment's windows: its UTC hours, the first and last cut short.
    hours = [_hour(segment.start)]
    while hours[-1] + HOUR < segment.end:
        hours.append(hours[-1] + HOUR)
    windows = [(max(at, segment.start), min(at + HOUR, segment.end)) for at in hours]
    reviewed = [
        (lo, hi) for lo, hi in windows if not any(start <= lo and hi <= end for start, end in gaps)
    ]
    if not stored["windows_reviewed"]:
        reviewed = []
    expected = (segment.end - segment.start).total_seconds()
    seconds = sum((hi - lo).total_seconds() for lo, hi in reviewed)
    return {
        **stored,
        "reviewed_seconds": seconds,
        "expected_seconds": expected,
        "fraction": min(seconds / expected, 1.0),
        "windows_reviewed": len(reviewed),
        "windows_total": len(windows),
        "gaps": [{"start": _text(start), "end": _text(end)} for start, end in gaps],
    }


def analysis_row(row: Stored, segment: Segment) -> Row:
    """The analysis of a changed video row: coverage over the public segment, rounded counts."""
    result = dict(row)
    if row.get("coverage"):
        result["coverage"] = _coverage(row["coverage"], segment)
    if row.get("inputs") and result.get("coverage"):
        frames = SAMPLES * result["coverage"]["windows_reviewed"]
        result["inputs"] = {**row["inputs"], "frames": frames}
    if row.get("evidence_count"):
        count = int(row["evidence_count"])
        result["evidence_count"] = round(count, min(2 - len(str(count)), 0))
    return result


def sidecar_bytes(size: int) -> int:
    return -(-size // SIDECAR_UNIT) * SIDECAR_UNIT
