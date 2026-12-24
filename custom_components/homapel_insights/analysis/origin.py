"""Who started a state change (HA-free).

The observation upload tags each on-event `manual`: started by a person rather
than by a Home Assistant automation or script. Home Assistant records that in
the *context* of every state change:

* `user_id` set            → a signed-in person did it through HA (app,
                              dashboard, voice) → manual;
* `parent_id` set, no user → an automation or script did it → not manual;
* neither                  → the change came from the device side (wall switch,
                              remote, the vendor's own app) → manual, as far as
                              HA can tell.

The states the recorder's history API returns carry no context, so the
collector reads the two context columns itself and looks each on-event up here
by entity and change time. An on-event with no matching row (it began before the
window, or the lookup failed) stays unknown — `None`, never a guess.
"""

from __future__ import annotations

from datetime import datetime


def is_manual(*, has_user: bool, has_parent: bool) -> bool:
    """Classify one recorded state change from its context columns."""
    return has_user or not has_parent


def timestamp_key(timestamp: float) -> int:
    """A change time as whole microseconds — the resolution of a datetime."""
    return round(timestamp * 1_000_000)


class ChangeOrigins:
    """`manual` per (entity, change time), filled from recorder rows."""

    def __init__(self) -> None:
        self._by_entity: dict[str, dict[int, bool]] = {}

    def add(self, entity_id: str, timestamp: float, *, has_user: bool, has_parent: bool) -> None:
        self._by_entity.setdefault(entity_id, {})[timestamp_key(timestamp)] = is_manual(
            has_user=has_user, has_parent=has_parent
        )

    def lookup(self, entity_id: str, changed_at: datetime) -> bool | None:
        """`manual` for the change at `changed_at`, or None when not recorded.

        The recorder stores a float and the history API hands back a datetime
        rounded to the microsecond, so the neighbouring microseconds are checked
        too.
        """
        changes = self._by_entity.get(entity_id)
        if not changes:
            return None
        key = timestamp_key(changed_at.timestamp())
        for candidate in (key, key - 1, key + 1):
            if candidate in changes:
                return changes[candidate]
        return None

    def __len__(self) -> int:
        return sum(len(changes) for changes in self._by_entity.values())
