"""Occupancy timeline (HA-free).

Merges the "home" intervals of every tracked `person` into a single
home-vs-away timeline, then answers "was the home empty during [start, end]?".
Which persons take part is decided by `analysis.household` (spec §5) — never raw
device trackers.

Conservative by design: time during which no tracked person's whereabouts were
known counts as neither home nor away, and with no presence data at all the
timeline reports `away_fraction == 0` (assume home), so nothing is ever tagged
"away" on absent evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .household import STATE_HOME, is_known_state


def merge_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Union overlapping/adjacent (start, end) intervals; drop empty ones."""
    cleaned = [(s, e) for s, e in intervals if e > s]
    if not cleaned:
        return []
    cleaned.sort(key=lambda iv: iv[0])
    merged = [cleaned[0]]
    for start, end in cleaned[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _overlap_seconds(
    intervals: list[tuple[datetime, datetime]], start: datetime, end: datetime
) -> float:
    covered = 0.0
    for a, b in intervals:
        lo = max(a, start)
        hi = min(b, end)
        if hi > lo:
            covered += (hi - lo).total_seconds()
    return covered


@dataclass
class OccupancyTimeline:
    """Intervals during which at least one tracked person was home.

    `known_intervals` are the stretches during which at least one tracked
    person's whereabouts were known at all; None means "the whole window".
    """

    present_intervals: list[tuple[datetime, datetime]]
    has_data: bool = True
    known_intervals: list[tuple[datetime, datetime]] | None = None

    def away_fraction(self, start: datetime, end: datetime) -> float:
        """Fraction of [start, end] during which the home was known to be empty.

        Returns 0.0 (assume home) when there is no presence data or the span is
        degenerate, so callers never flag "away" on absent evidence.
        """
        total = (end - start).total_seconds()
        if total <= 0 or not self.has_data:
            return 0.0
        known = (
            total
            if self.known_intervals is None
            else _overlap_seconds(self.known_intervals, start, end)
        )
        present = _overlap_seconds(self.present_intervals, start, end)
        return min(1.0, max(0.0, (known - present) / total))

    def is_away(self, start: datetime, end: datetime, threshold: float = 0.5) -> bool:
        return self.away_fraction(start, end) >= threshold


def presence_intervals(
    spans: list[tuple[str, datetime, datetime]],
) -> tuple[list[tuple[datetime, datetime]], list[tuple[datetime, datetime]]]:
    """Split one person's (state, start, end) spans into (home, known) intervals."""
    home: list[tuple[datetime, datetime]] = []
    known: list[tuple[datetime, datetime]] = []
    for state, start, end in spans:
        if not is_known_state(state):
            continue
        known.append((start, end))
        if state.lower() == STATE_HOME:
            home.append((start, end))
    return home, known


def build_occupancy(
    present_intervals: list[tuple[datetime, datetime]],
    *,
    has_data: bool = True,
    known_intervals: list[tuple[datetime, datetime]] | None = None,
) -> OccupancyTimeline:
    """Build a timeline from raw per-person home (and known) intervals."""
    return OccupancyTimeline(
        merge_intervals(present_intervals),
        has_data=has_data,
        known_intervals=None if known_intervals is None else merge_intervals(known_intervals),
    )
