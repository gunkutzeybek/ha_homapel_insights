"""Read the household out of Home Assistant (HA-coupled).

The rule itself is `analysis.household` (spec §5); this module only turns
`person` entities and the entry's options into its inputs, so the occupancy
entity, the collector and the inventory all look at the same persons.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .analysis.household import PersonSnapshot, is_tracked
from .const import CONF_EXCLUDED_PERSONS

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

PERSON_DOMAIN = "person"
# State attribute of a `person` entity listing the trackers attached to it.
_ATTR_DEVICE_TRACKERS = "device_trackers"


def excluded_persons(entry: ConfigEntry) -> frozenset[str]:
    """Person entity ids the customer left out of the occupancy rule."""
    return frozenset(entry.options.get(CONF_EXCLUDED_PERSONS, ()))


def person_snapshots(hass: HomeAssistant) -> list[PersonSnapshot]:
    return [
        PersonSnapshot(
            entity_id=state.entity_id,
            state=state.state,
            has_tracker=bool(state.attributes.get(_ATTR_DEVICE_TRACKERS)),
        )
        for state in hass.states.async_all(PERSON_DOMAIN)
    ]


def has_tracked_person(hass: HomeAssistant, excluded: frozenset[str]) -> bool:
    """Whether this home can have an occupancy signal at all.

    Structural on purpose (a tracker is attached, the person is not excluded):
    it does not flip when a phone drops off the network for a while.
    """
    return any(is_tracked(person, excluded) for person in person_snapshots(hass))
