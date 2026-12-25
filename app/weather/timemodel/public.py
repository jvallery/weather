# SPDX-License-Identifier: MIT
"""The public sun schedule: every published sun time and segment boundary is calculated for one
fixed city-centre point, never for the configured station position.

`public_site` keeps only the commissioned dawn and dusk offsets of the private site.
"""

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from functools import lru_cache

from ._instant import as_utc
from .calendar import day_for
from .errors import ScheduleError
from .site import SiteConfig
from .solar import Segment, SolarCycle, solar_cycle

# The public city-centre point of docs/contracts/time-model-vectors.json.
PUBLIC_LATITUDE = 39.7392
PUBLIC_LONGITUDE = -104.9903
# Stored boundaries lie closer than this to the public ones.
NEAR = timedelta(minutes=10)


def public_site(site: SiteConfig | None) -> SiteConfig:
    """The site for everything that is published. Applying it twice changes nothing."""
    return SiteConfig(
        latitude=PUBLIC_LATITUDE,
        longitude=PUBLIC_LONGITUDE,
        dawn_offset_seconds=site.dawn_offset_seconds if site else 0,
        dusk_offset_seconds=site.dusk_offset_seconds if site else 0,
    )


@lru_cache(maxsize=4096)
def _cycle(cycle_date: date, site: SiteConfig) -> SolarCycle:
    return solar_cycle(cycle_date, site)


class PublicSchedule:
    """Public segments by cycle date and kind, calculated and never read from storage."""

    def __init__(self, site: SiteConfig | None = None) -> None:
        self._site = public_site(site)

    def segment(self, cycle_date: date, kind: str) -> Segment:
        cycle = _cycle(cycle_date, self._site)
        if kind == "daytime":
            return cycle.daytime
        if kind == "overnight":
            return cycle.overnight
        raise ScheduleError("Unknown solar segment kind")

    def _boundaries(self, near: datetime) -> Iterator[datetime]:
        today = day_for(near).local_date
        for offset in (-1, 0, 1):
            cycle = _cycle(today + timedelta(days=offset), self._site)
            yield cycle.dawn
            yield cycle.dusk

    def clear_of_boundary(self, instant: datetime, *, at_boundary_after: bool) -> datetime:
        """`instant`, moved off any public boundary B within `NEAR`: to B - NEAR when it is
        before B, else to B + NEAR. A filter bound moved this way selects the same segments from
        stored intervals as the original bound does from public ones. An instant equal to B
        counts as after it when `at_boundary_after`."""
        point = as_utc(instant)
        for boundary in self._boundaries(point):
            if abs(point - boundary) <= NEAR:
                after = point > boundary or (at_boundary_after and point == boundary)
                return boundary + NEAR if after else boundary - NEAR
        return point
