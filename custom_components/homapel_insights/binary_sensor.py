"""`binary_sensor.laris_home_occupied` — LARIS_SITUATIONS_SPEC.md §5.

`on` while at least one counted person is home, `off` when every counted person
is away, `unavailable` when nobody is counted (no person has a tracker, all are
excluded, or none has a known state). Situations refer to this entity, so the
cloud learns *whether* somebody is home and never *who*.

Computed locally from `person` entities only; nothing here talks to the cloud.
"""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import TrackStates, async_track_state_change_filtered

from .analysis.household import home_occupied
from .const import OCCUPANCY_ENTITY_ID, OCCUPANCY_TRANSLATION_KEY, SIGNAL_OPTIONS_UPDATED
from .household import PERSON_DOMAIN, excluded_persons, person_snapshots


def occupancy_unique_id(entry: ConfigEntry) -> str:
    return f"{entry.entry_id}_{OCCUPANCY_TRANSLATION_KEY}"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([LarisHomeOccupiedSensor(entry)])


class LarisHomeOccupiedSensor(BinarySensorEntity):
    """Whether at least one counted household person is home."""

    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = OCCUPANCY_TRANSLATION_KEY

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._occupied: bool | None = None
        self._attr_unique_id = occupancy_unique_id(entry)
        # Ask for the id the spec names; the registry keeps it stable afterwards.
        self.entity_id = OCCUPANCY_ENTITY_ID

    @property
    def available(self) -> bool:
        return self._occupied is not None

    @property
    def is_on(self) -> bool | None:
        return self._occupied

    def _recompute(self) -> None:
        self._occupied = home_occupied(person_snapshots(self.hass), excluded_persons(self._entry))

    async def async_added_to_hass(self) -> None:
        self._recompute()

        @callback
        def _on_person_change(_event: Event[EventStateChangedData]) -> None:
            self._refresh()

        # Tracks the whole domain, so a person added later is picked up too.
        tracker = async_track_state_change_filtered(
            self.hass, TrackStates(False, set(), {PERSON_DOMAIN}), _on_person_change
        )
        self.async_on_remove(tracker.async_remove)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_OPTIONS_UPDATED.format(entry_id=self._entry.entry_id),
                self._refresh,
            )
        )

    @callback
    def _refresh(self) -> None:
        previous = self._occupied
        self._recompute()
        if self._occupied != previous:
            self.async_write_ha_state()
