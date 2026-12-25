"""Inventory rules (HA-free) — LARIS_SITUATIONS_SPEC.md §4 A1.

The inventory tells the cloud what the home *has* (never what it is doing), so
the profile run can decide which situations are possible here. Everything that
decides what leaves the home lives in this module so it can be tested without a
Home Assistant runtime: the entity filter, the cap, the state options, the hash
and the "is an upload due?" decision. `inventory.py` (HA-coupled) only reads the
registries and feeds these functions.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any

# Domains the cloud may build situations on (A1).
INVENTORY_DOMAINS = frozenset(
    {
        "light",
        "switch",
        "fan",
        "climate",
        "cover",
        "media_player",
        "lock",
        "vacuum",
        "humidifier",
        "water_heater",
        "valve",
        "binary_sensor",
        "sensor",
        "weather",
    }
)

# `sensor` / `binary_sensor` only describe a situation with one of these classes.
SENSOR_DEVICE_CLASSES = frozenset(
    {
        "motion",
        "occupancy",
        "presence",
        "door",
        "window",
        "garage_door",
        "opening",
        "lock",
        "smoke",
        "gas",
        "moisture",
        "battery",
        "plug",
        "running",
        "temperature",
        "humidity",
        "power",
        "energy",
        "illuminance",
        "co2",
    }
)
_CLASS_FILTERED_DOMAINS = frozenset({"sensor", "binary_sensor"})

MAX_ENTITIES = 500

# Registry changes are debounced: upload once things have been quiet this long…
QUIET_PERIOD = timedelta(minutes=10)
# …but a registry that never goes quiet must not postpone the upload forever.
MAX_DEBOUNCE = timedelta(hours=1)
# With nothing changed, the inventory is still re-sent this often (and no more).
HEARTBEAT_INTERVAL = timedelta(days=1)

# Keys of an entity/device registry "update" event that can change the inventory.
# Everything else (icons, options, capabilities of other domains…) is noise that
# some integrations emit every few minutes.
ENTITY_CHANGE_KEYS = frozenset(
    {
        "entity_id",
        "name",
        "original_name",
        "has_entity_name",
        "area_id",
        "device_id",
        "disabled_by",
        "hidden_by",
        "device_class",
        "original_device_class",
        "capabilities",
        "unit_of_measurement",
        "entity_category",
    }
)
DEVICE_CHANGE_KEYS = frozenset({"name", "name_by_user", "area_id", "manufacturer", "model"})

_ON_OFF = ["off", "on"]
_OPEN_CLOSE = ["closed", "closing", "open", "opening"]
# The values an entity's *state* can take, for domains where Home Assistant
# fixes them. `None` (not listed) = open-ended (numbers, weather conditions).
_FIXED_STATE_OPTIONS: dict[str, list[str]] = {
    "light": _ON_OFF,
    "switch": _ON_OFF,
    "fan": _ON_OFF,
    "humidifier": _ON_OFF,
    "binary_sensor": _ON_OFF,
    "cover": _OPEN_CLOSE,
    "valve": _OPEN_CLOSE,
    "lock": ["jammed", "locked", "locking", "open", "opening", "unlocked", "unlocking"],
    "media_player": ["buffering", "idle", "off", "on", "paused", "playing", "standby"],
    "vacuum": ["cleaning", "docked", "error", "idle", "paused", "returning"],
}
# Domains whose state is one of a list the entity itself publishes.
_PUBLISHED_STATE_OPTIONS = {"climate": "hvac_modes", "water_heater": "operation_list"}


def is_inventory_entity(domain: str, device_class: str | None) -> bool:
    """Whether an entity of this domain/device class belongs in the inventory."""
    if domain not in INVENTORY_DOMAINS:
        return False
    if domain in _CLASS_FILTERED_DOMAINS:
        return device_class in SENSOR_DEVICE_CLASSES
    return True


def state_options(domain: str, capabilities: Mapping[str, Any] | None) -> list[str] | None:
    """The states this entity can be in, or None when the set is open."""
    if (key := _PUBLISHED_STATE_OPTIONS.get(domain)) is not None:
        published = (capabilities or {}).get(key)
        if not isinstance(published, list | tuple) or not published:
            return None
        return [str(getattr(value, "value", value)) for value in published]
    fixed = _FIXED_STATE_OPTIONS.get(domain)
    return list(fixed) if fixed is not None else None


def _cap_rank(entity: Mapping[str, Any], secondary: Collection[str]) -> int:
    """Lower = kept first when the home has more than MAX_ENTITIES entities."""
    if entity["entity_id"] in secondary:
        return 3  # config / diagnostic helpers of a device
    if entity["domain"] == "binary_sensor":
        return 1
    if entity["domain"] in ("sensor", "weather"):
        return 2
    return 0  # things Laris can act on


def cap_entities(
    entities: list[dict[str, Any]],
    *,
    secondary: Collection[str] = (),
    limit: int = MAX_ENTITIES,
) -> list[dict[str, Any]]:
    """Keep at most `limit` entities, deterministically, sorted by entity_id.

    Controllable devices are kept before binary sensors, those before numeric
    sensors, and a device's config/diagnostic helpers (`secondary`) go first
    when something has to give. Ties break on entity_id so the same home always
    yields the same list — and the same hash.
    """
    ranked = sorted(entities, key=lambda e: (_cap_rank(e, secondary), e["entity_id"]))
    return sorted(ranked[:limit], key=lambda e: e["entity_id"])


def canonical_json(value: Any) -> str:
    """The one serialisation the hash is defined over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def inventory_hash(
    *,
    language: str,
    timezone: str,
    home: dict,
    entities: list[dict],
    automations: list[dict] | None = None,
) -> str:
    """sha256 over what a profile run would read.

    `ha_version` and `integration_version` are deliberately left out: a Home
    Assistant update changes neither the devices nor the situations they allow,
    and a changed hash costs a profile run.

    `automations` (spec §17.3) is part of it whenever the edge says it — an
    empty list too: "none" is a statement. None = they could not be read; the
    hash is then the one of a body without the field.
    """
    content: dict[str, Any] = {
        "language": language,
        "timezone": timezone,
        "home": home,
        "entities": entities,
    }
    if automations is not None:
        content["automations"] = automations
    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


def registry_change_is_relevant(
    action: str, changes: Collection[str] | None, relevant_keys: Collection[str]
) -> bool:
    """Whether a registry event can change the inventory at all."""
    if action != "update":
        return True  # create / remove
    if changes is None:
        return True  # an update that does not say what changed
    return any(key in relevant_keys for key in changes)


def debounce_delay(now: datetime, first_change_at: datetime) -> timedelta:
    """How long to wait after the latest registry change before uploading.

    Normally the full quiet period; shorter once the first unsent change is
    close to MAX_DEBOUNCE old, so constant churn cannot starve the upload.
    """
    remaining = first_change_at + MAX_DEBOUNCE - now
    return max(timedelta(0), min(QUIET_PERIOD, remaining))


def upload_due(
    *,
    reason: str,
    current_hash: str,
    last_hash: str | None,
    last_sent_at: datetime | None,
    now: datetime,
    retry_pending: bool = False,
) -> bool:
    """Decide whether to POST the inventory now.

    `setup`  — always (the cloud answers `unchanged` cheaply).
    `change` — only when the debounced registry change really altered it.
    `poll`   — a failed upload is retried, anything unsent goes out, and an
               unchanged inventory is re-sent once a day at most.
    """
    if reason == "setup":
        return True
    if current_hash != last_hash:
        return True
    if reason == "change":
        return False
    if retry_pending or last_sent_at is None:
        return True
    return now - last_sent_at >= HEARTBEAT_INTERVAL
