"""Who started a state change (HA-free).

The observation upload tags each on-event `manual`: started by a person rather
than by a Home Assistant automation or script. Home Assistant records that in
the *context* of every state change:

* `user_id` set            → a signed-in person did it through HA (app,
                              dashboard, voice) → manual;
* `parent_id` set, no user → an automation or script did it → not manual;
* the context of an automation or script run, no user
                            → not manual either. An automation triggered by the
                              clock or the sun has no parent: its run starts a
                              fresh context. Home Assistant ties the change to
                              it because the recorded `automation_triggered` /
                              `script_started` event has the same context id
                              (LARIS_SITUATIONS_SPEC.md §17.2);
* none of these            → the change came from the device side (wall switch,
                              remote, the vendor's own app) → manual, as far as
                              HA can tell.

The states the recorder's history API returns carry no context, so the
collector reads the context columns itself and looks each on-event up here by
entity and change time. An on-event with no matching row (it began before the
window, or the lookup failed) stays unknown — `None`, never a guess.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime


def is_manual(*, has_user: bool, has_parent: bool, automated: bool = False) -> bool:
    """Classify one recorded state change from its context.

    `automated`: the change carries the context of a recorded automation or
    script run. A person outranks both: somebody who runs a script did it.
    """
    return has_user or not (has_parent or automated)


def timestamp_key(timestamp: float) -> int:
    """A change time as whole microseconds — the resolution of a datetime."""
    return round(timestamp * 1_000_000)


class ChangeOrigins:
    """`manual` per (entity, change time), filled from recorder rows."""

    def __init__(self) -> None:
        self._by_entity: dict[str, dict[int, tuple[bool, bool, bytes | None]]] = {}
        self._automated: set[bytes] = set()

    def add(
        self,
        entity_id: str,
        timestamp: float,
        *,
        has_user: bool,
        has_parent: bool,
        context_id: bytes | None = None,
    ) -> None:
        self._by_entity.setdefault(entity_id, {})[timestamp_key(timestamp)] = (
            has_user,
            has_parent,
            context_id,
        )

    def mark_automated(self, context_ids: Iterable[bytes | None]) -> None:
        """Context ids of the automation and script runs the recorder kept."""
        self._automated.update(context_id for context_id in context_ids if context_id)

    @property
    def automated_contexts(self) -> int:
        return len(self._automated)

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
                has_user, has_parent, context_id = changes[candidate]
                return is_manual(
                    has_user=has_user,
                    has_parent=has_parent,
                    automated=context_id is not None and context_id in self._automated,
                )
        return None

    def __len__(self) -> int:
        return sum(len(changes) for changes in self._by_entity.values())
