"""Household occupancy (HA-free) — LARIS_SITUATIONS_SPEC.md §5.

One rule, used everywhere the edge needs "is somebody home?": the live
`binary_sensor.laris_home_occupied` entity, the `away` tag of the observation
upload and the inventory's `occupancy_available`.

Only HA `person` entities count, never raw `device_tracker`s: a single
stationary tracker (a tablet on the wall, a router that reports itself) made
every home look occupied forever under the old "any person or tracker is home"
rule.

A person is **tracked** when the customer has not excluded it and it has at
least one device tracker attached; a tracked person is **counted** while its
state is known. The home is occupied when at least one counted person is
`home`; with nobody counted there is no occupancy signal at all (None), which is
different from "empty".
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass

STATE_HOME = "home"
# States that say nothing about where the person is.
UNKNOWN_STATES = frozenset({"unknown", "unavailable", ""})


@dataclass(frozen=True)
class PersonSnapshot:
    """The part of a `person` entity the occupancy rule looks at."""

    entity_id: str
    state: str | None
    has_tracker: bool


def is_known_state(state: str | None) -> bool:
    return state is not None and state.lower() not in UNKNOWN_STATES


def is_tracked(person: PersonSnapshot, excluded: Collection[str] = ()) -> bool:
    """Structural half of the rule: this person can ever be counted."""
    return person.has_tracker and person.entity_id not in excluded


def is_counted(person: PersonSnapshot, excluded: Collection[str] = ()) -> bool:
    """A tracked person whose whereabouts are known right now."""
    return is_tracked(person, excluded) and is_known_state(person.state)


def tracked_person_ids(
    persons: Iterable[PersonSnapshot], excluded: Collection[str] = ()
) -> list[str]:
    return sorted(p.entity_id for p in persons if is_tracked(p, excluded))


def home_occupied(
    persons: Iterable[PersonSnapshot], excluded: Collection[str] = ()
) -> bool | None:
    """True/False when at least one person is counted, None when nobody is."""
    counted = [p for p in persons if is_counted(p, excluded)]
    if not counted:
        return None
    return any((p.state or "").lower() == STATE_HOME for p in counted)
