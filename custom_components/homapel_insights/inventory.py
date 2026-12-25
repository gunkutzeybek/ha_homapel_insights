"""Inventory upload (HA-coupled) — LARIS_SITUATIONS_SPEC.md §4 A1.

Reads the entity/device/area registries into the A1 body and keeps the cloud's
copy current:

* once on setup (after Home Assistant has started, so the registries are whole);
* when a registry change that can alter the inventory — or a reload of the
  home's automations — has been quiet for 10 minutes, and only if the inventory
  really differs from what was last sent;
* on the hourly poll: a failed upload is retried, and an unchanged inventory is
  re-sent once a day at most.

The inventory describes what the home has, never what it is doing: no states,
no person or tracker entities, no coordinates, and nothing that hangs off a
tracked personal device (a phone's battery sensor carries its owner's name).
What qualifies, the cap, the hash and the "is it due?" decision are the HA-free
`analysis.inventory`.

Since 0.7.0 it also says what the home already does by itself (spec §17.3): the
enabled automations, reduced to triggers and service calls on the entities
listed here (`automations.py`, `analysis.automations`).

The whole module sits behind the opt-in: it is only ever constructed by
`async_setup_entry`, after the consent gate.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.const import __version__ as ha_version
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .analysis.inventory import (
    DEVICE_CHANGE_KEYS,
    ENTITY_CHANGE_KEYS,
    INVENTORY_DOMAINS,
    cap_entities,
    debounce_delay,
    is_inventory_entity,
    registry_change_is_relevant,
    state_options,
    upload_due,
)
from .automations import EVENT_AUTOMATION_RELOADED, read_automations
from .binary_sensor import occupancy_unique_id
from .collector import entity_area_id
from .const import DOMAIN, OCCUPANCY_ENTITY_ID
from .contracts import build_inventory_upload_request
from .household import excluded_persons, has_tracked_person

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .storage import InsightsStore
    from .uploader import InsightsUploader

_LOGGER = logging.getLogger(__name__)

_TRACKER_DOMAIN = "device_tracker"
# The Companion app's sensors describe a person's phone, not the home.
_PERSONAL_PLATFORMS = frozenset({"mobile_app"})

REASON_SETUP = "setup"
REASON_CHANGE = "change"
REASON_POLL = "poll"


def _plain(value: Any) -> str | None:
    """A registry value as a plain string (device classes may be enum members)."""
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _tracked_device_ids(entity_registry: er.EntityRegistry) -> set[str]:
    """Devices that are somebody's tracker (phones, watches, cars)."""
    return {
        entry.device_id
        for entry in entity_registry.entities.values()
        if entry.domain == _TRACKER_DOMAIN and entry.device_id
    }


def _entity_name(entry: er.RegistryEntry, device: dr.DeviceEntry | None) -> str | None:
    """The name the customer sees, from the registries alone."""
    if entry.name:
        return entry.name
    device_name = (device.name_by_user or device.name) if device else None
    if entry.has_entity_name and device_name:
        if not entry.original_name:
            return device_name
        return f"{device_name} {entry.original_name}"
    return entry.original_name or device_name


def _device_block(entry: er.RegistryEntry, device: dr.DeviceEntry | None) -> dict[str, Any] | None:
    if device is None:
        return None
    return {
        "id": device.id,
        "manufacturer": device.manufacturer,
        "model": device.model,
        "integration": entry.platform,
    }


def _occupancy_block(hass: HomeAssistant, entry: ConfigEntry) -> tuple[str, bool]:
    """(the occupancy entity's real id, whether this home has the signal)."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, occupancy_unique_id(entry))
    if entity_id is None:
        return OCCUPANCY_ENTITY_ID, False
    registered = registry.async_get(entity_id)
    if registered is not None and registered.disabled_by is not None:
        return entity_id, False
    return entity_id, has_tracked_person(hass, excluded_persons(entry))


def build_inventory(
    hass: HomeAssistant,
    entry: ConfigEntry,
    integration_version: str,
    *,
    with_automations: bool = True,
) -> dict[str, Any]:
    """Build the A1 request body from the registries (loop-side, no I/O).

    `with_automations=False` is for a caller that only wants to know which
    entities the inventory names.
    """
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)
    tracked_devices = _tracked_device_ids(entity_registry)

    entities: list[dict[str, Any]] = []
    secondary: set[str] = set()
    registered_ids: set[str] = set()
    for reg in entity_registry.entities.values():
        registered_ids.add(reg.entity_id)
        if reg.disabled_by is not None or reg.hidden_by is not None:
            continue
        device_class = _plain(reg.device_class or reg.original_device_class)
        if not is_inventory_entity(reg.domain, device_class):
            continue
        if reg.platform in _PERSONAL_PLATFORMS or reg.device_id in tracked_devices:
            continue
        device = device_registry.async_get(reg.device_id) if reg.device_id else None
        if reg.entity_category is not None:
            secondary.add(reg.entity_id)
        entities.append(
            {
                "entity_id": reg.entity_id,
                "domain": reg.domain,
                "device_class": device_class,
                "name": _entity_name(reg, device),
                "area_id": entity_area_id(reg, device_registry),
                "device": _device_block(reg, device),
                "state_options": state_options(reg.domain, reg.capabilities),
                "unit": _plain(reg.unit_of_measurement),
            }
        )

    # Entities set up in YAML without a unique id exist only as states.
    for state in hass.states.async_all():
        if state.entity_id in registered_ids or state.domain not in INVENTORY_DOMAINS:
            continue
        device_class = _plain(state.attributes.get("device_class"))
        if not is_inventory_entity(state.domain, device_class):
            continue
        entities.append(
            {
                "entity_id": state.entity_id,
                "domain": state.domain,
                "device_class": device_class,
                "name": state.name,
                "area_id": None,
                "device": None,
                "state_options": state_options(state.domain, state.attributes),
                "unit": _plain(state.attributes.get("unit_of_measurement")),
            }
        )

    entities = cap_entities(entities, secondary=secondary)

    used_areas = {e["area_id"] for e in entities if e["area_id"]}
    areas = sorted(
        (
            {"area_id": area.id, "name": area.name}
            for area in area_registry.async_list_areas()
            if area.id in used_areas
        ),
        key=lambda area: area["area_id"],
    )
    occupancy_entity, occupancy_available = _occupancy_block(hass, entry)
    home = {
        "occupancy_entity": occupancy_entity,
        "occupancy_available": occupancy_available,
        "areas": areas,
    }
    automations = None
    if with_automations:
        # Only entities of this inventory are named in them.
        automations = read_automations(hass, frozenset(e["entity_id"] for e in entities))
    return build_inventory_upload_request(
        ha_version=ha_version,
        integration_version=integration_version,
        language=hass.config.language,
        timezone=hass.config.time_zone,
        home=home,
        entities=entities,
        automations=automations,
    )


def inventory_entity_ids(hass: HomeAssistant, entry: ConfigEntry) -> frozenset[str]:
    """Every entity the inventory tells the cloud about, plus the occupancy entity.

    Laris Situations uses this as the edge's own boundary: only these entities
    may be acted on, and only their states go into a `fired` snapshot.
    """
    body = build_inventory(hass, entry, "", with_automations=False)
    return frozenset(e["entity_id"] for e in body["entities"]) | {
        body["home"]["occupancy_entity"]
    }


class InventoryReporter:
    """Keeps the cloud's copy of this home's inventory current."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        uploader: InsightsUploader,
        store: InsightsStore,
        integration_version: str,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._uploader = uploader
        self._store = store
        self._integration_version = integration_version
        self._unsubs: list[CALLBACK_TYPE] = []
        self._cancel_debounce: CALLBACK_TYPE | None = None
        self._first_change_at: datetime | None = None
        self._retry_pending = False

    # --- lifecycle ----------------------------------------------------------

    @callback
    def async_start(self) -> None:
        bus = self._hass.bus
        self._unsubs = [
            bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_entity_registry),
            bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._on_device_registry),
            bus.async_listen(ar.EVENT_AREA_REGISTRY_UPDATED, self._on_area_registry),
            bus.async_listen(EVENT_AUTOMATION_RELOADED, self._on_automations_reloaded),
            async_at_started(self._hass, self._on_started),
        ]

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        self._clear_debounce()

    async def _on_started(self, _hass: HomeAssistant) -> None:
        await self.async_sync(REASON_SETUP)

    # --- registry changes ---------------------------------------------------

    @callback
    def _on_entity_registry(self, event: Event) -> None:
        data = event.data
        domains = {str(data.get("entity_id", "")).partition(".")[0]}
        if old_entity_id := data.get("old_entity_id"):
            domains.add(str(old_entity_id).partition(".")[0])
        # Trackers are never listed, but gaining one hides its device's entities.
        if not domains & (INVENTORY_DOMAINS | {_TRACKER_DOMAIN}):
            return
        if registry_change_is_relevant(
            data.get("action", ""), data.get("changes"), ENTITY_CHANGE_KEYS
        ):
            self.async_schedule_change()

    @callback
    def _on_device_registry(self, event: Event) -> None:
        data = event.data
        if registry_change_is_relevant(
            data.get("action", ""), data.get("changes"), DEVICE_CHANGE_KEYS
        ):
            self.async_schedule_change()

    @callback
    def _on_area_registry(self, _event: Event) -> None:
        self.async_schedule_change()

    @callback
    def _on_automations_reloaded(self, _event: Event) -> None:
        """An automation was saved, added or removed (spec §17.3).

        Switching one on or off reloads nothing; the hourly poll sees that.
        """
        self.async_schedule_change()

    @callback
    def async_schedule_change(self) -> None:
        """Something that may alter the inventory changed: (re)start the quiet timer."""
        now = dt_util.utcnow()
        if self._first_change_at is None:
            self._first_change_at = now
        if self._cancel_debounce is not None:
            self._cancel_debounce()
        self._cancel_debounce = async_call_later(
            self._hass, debounce_delay(now, self._first_change_at), self._on_debounce
        )

    def _clear_debounce(self) -> None:
        if self._cancel_debounce is not None:
            self._cancel_debounce()
        self._cancel_debounce = None
        self._first_change_at = None

    async def _on_debounce(self, _now: datetime) -> None:
        self._cancel_debounce = None
        self._first_change_at = None
        await self.async_sync(REASON_CHANGE)

    # --- upload -------------------------------------------------------------

    async def async_poll(self) -> None:
        """Called from the hourly poll: retry, catch up, or send the daily copy."""
        if self._cancel_debounce is not None:
            return  # a change is settling; its own timer uploads it
        await self.async_sync(REASON_POLL)

    async def async_sync(self, reason: str) -> bool:
        """Build the inventory and upload it if `reason` warrants. True = sent."""
        try:
            body = build_inventory(self._hass, self._entry, self._integration_version)
        except Exception:  # never let a registry oddity kill setup or the poll
            _LOGGER.exception("building the inventory failed")
            return False

        now = dt_util.utcnow()
        last_sent_at = self._store.inventory_sent_at
        if not upload_due(
            reason=reason,
            current_hash=body["inventory_hash"],
            last_hash=self._store.inventory_hash,
            last_sent_at=dt_util.parse_datetime(last_sent_at) if last_sent_at else None,
            now=now,
            retry_pending=self._retry_pending,
        ):
            return False

        status = await self._uploader.upload_inventory(body)
        if status is None:
            self._retry_pending = True
            return False
        self._retry_pending = False
        self._store.set_inventory_sent(body["inventory_hash"], now.isoformat())
        await self._store.save()
        _LOGGER.debug(
            "inventory uploaded (%s, %d entities, %s automations): %s",
            reason,
            len(body["entities"]),
            len(body["automations"]) if "automations" in body else "unread",
            status,
        )
        return True
