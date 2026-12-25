"""Turn raw state spans into per-entity rollup windows (HA-free).

A 'span' is a contiguous period an entity held a single state, as reconstructed
from recorder history: (entity_id, state, start, end). We fold the "on" spans
into `OnEvent`s per entity. The collector produces spans from HA; this stays
pure so it's unit-testable.

`on_periods` is what makes an on-event *real use* (LARIS_SITUATIONS_SPEC.md
§17.1, §17.2): a device that drops off the network and comes back in the same
state has not been used again, and a slow device (a shutter that is `opening`
for seventeen seconds) was started by whoever began the movement, not by
whatever context the last row happens to carry.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from .models import EntityWindow, OnEvent

# States that count as "on" for the domains we analyze.
_ON_STATES = {"on", "open", "playing", "home", "heat", "cool", "auto"}

# Not states of the device: Home Assistant has lost it, or has not heard yet.
GAP_STATES = frozenset({"unavailable", "unknown"})

# States a device passes through on its way to another one, per collected
# domain. The row that enters such a state is where the change began. The other
# collected domains (light, switch, fan, climate) have none: they go straight
# from one state to the next, and a climate's activity is an attribute.
TRANSITIONAL_STATES: dict[str, frozenset[str]] = {
    "cover": frozenset({"opening", "closing"}),
    "media_player": frozenset({"buffering"}),
}
_NO_STATES: frozenset[str] = frozenset()


@dataclass
class StateSpan:
    entity_id: str
    state: str
    start: datetime
    end: datetime
    # Started by a person rather than an automation; None = not known.
    manual: bool | None = None

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]

    @property
    def duration_s(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds())


def is_on(state: str) -> bool:
    return state.lower() in _ON_STATES


@dataclass
class OnPeriod:
    """One real stretch of "on": connection drops inside it do not end it.

    `origin_at` is when the change that led to it began — the row whose recorded
    context says who started it. None = not known (it came out of a gap).
    """

    state: str
    start: datetime
    end: datetime
    origin_at: datetime | None


def on_periods(domain: str, stretches: Iterable[tuple[str, datetime, datetime]]) -> list[OnPeriod]:
    """Fold one entity's (state, start, end) stretches into its on-periods.

    * `open → unavailable → open` is one period: it began where the first `open`
      began and lasts until the device really leaves that state.
    * `on → unavailable → off`: the period ends where the gap began — as does a
      period whose gap has not ended yet.
    * `closed → unavailable → open` is a real period, but who started it is not
      known (`origin_at` None).
    * `closed → opening → open`: the period begins at `open`; its origin is the
      row that entered `opening`.
    """
    transitional = TRANSITIONAL_STATES.get(domain, _NO_STATES)
    periods: list[OnPeriod] = []
    current: OnPeriod | None = None
    previous: str | None = None  # the last state that was not a gap
    in_gap = False
    # Where the run of transitional states directly before this stretch began,
    # and whether that run itself came out of a gap.
    change_at: datetime | None = None
    change_from_gap = False

    for state, start, end in stretches:
        if state in GAP_STATES:
            in_gap = True
            continue
        resumed = in_gap and state == previous
        from_gap = in_gap and not resumed
        in_gap = False
        if resumed:
            # Back in the state it was lost in: nothing happened in between.
            if current is not None:
                current.end = end
            continue
        previous = state
        if current is not None:
            periods.append(current)
            current = None
        if is_on(state):
            if from_gap or (change_at is not None and change_from_gap):
                origin_at = None
            else:
                origin_at = change_at if change_at is not None else start
            current = OnPeriod(state, start, end, origin_at)
            change_at = None
        elif state in transitional:
            if change_at is None or from_gap:
                change_at, change_from_gap = start, from_gap
        else:
            change_at = None
    if current is not None:
        periods.append(current)
    return periods


def build_windows(
    spans: list[StateSpan], area_by_entity: dict[str, str] | None = None
) -> list[EntityWindow]:
    """Group "on" spans into one EntityWindow per entity."""
    area_by_entity = area_by_entity or {}
    windows: dict[str, EntityWindow] = {}
    for span in spans:
        if not is_on(span.state):
            continue
        window = windows.get(span.entity_id)
        if window is None:
            window = EntityWindow(
                entity_id=span.entity_id,
                domain=span.domain,
                area_id=area_by_entity.get(span.entity_id),
            )
            windows[span.entity_id] = window
        window.on_events.append(
            OnEvent(start=span.start, duration_s=span.duration_s, manual=span.manual)
        )
    return list(windows.values())
