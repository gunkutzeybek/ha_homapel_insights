"""Inventory rules (HA-free) — LARIS_SITUATIONS_SPEC.md §4 A1.

What qualifies, what the cap keeps, what the hash covers, and when an upload is
due. `tests/test_inventory.py` covers reading the registries and the uploads.
"""

from datetime import UTC, datetime, timedelta

import pytest
from analysis.inventory import (
    DEVICE_CHANGE_KEYS,
    ENTITY_CHANGE_KEYS,
    HEARTBEAT_INTERVAL,
    MAX_DEBOUNCE,
    QUIET_PERIOD,
    cap_entities,
    debounce_delay,
    inventory_hash,
    is_inventory_entity,
    registry_change_is_relevant,
    state_options,
    upload_due,
)

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


# ── entity filter ────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("domain", "device_class", "expected"),
    [
        ("light", None, True),
        ("climate", None, True),
        ("weather", None, True),
        ("cover", "garage", True),
        ("binary_sensor", "motion", True),
        ("binary_sensor", "presence", True),
        ("sensor", "temperature", True),
        # sensors only with a class a situation can be built on
        ("sensor", None, False),
        ("sensor", "signal_strength", False),
        ("binary_sensor", None, False),
        ("binary_sensor", "connectivity", False),
        # never: who is home, where, or anything outside the list
        ("person", None, False),
        ("device_tracker", None, False),
        ("zone", None, False),
        ("alarm_control_panel", None, False),
        ("automation", None, False),
    ],
)
def test_is_inventory_entity(domain: str, device_class: str | None, expected: bool) -> None:
    assert is_inventory_entity(domain, device_class) is expected


# ── state options ────────────────────────────────────────────────────────────
def test_state_options_come_from_the_entity_when_it_publishes_them() -> None:
    assert state_options("climate", {"hvac_modes": ["off", "cool", "heat"]}) == [
        "off",
        "cool",
        "heat",
    ]
    assert state_options("water_heater", {"operation_list": ["eco", "off"]}) == ["eco", "off"]
    # Not published (yet): open, not an invented list.
    assert state_options("climate", None) is None
    assert state_options("climate", {"hvac_modes": []}) is None


def test_state_options_are_the_states_not_other_lists() -> None:
    # A media player's sources are not its states: "playing" must be an option.
    options = state_options("media_player", {"source_list": ["HDMI 1", "Netflix"]})
    assert options is not None
    assert "playing" in options and "HDMI 1" not in options
    assert state_options("light", None) == ["off", "on"]
    assert state_options("binary_sensor", None) == ["off", "on"]
    assert "closed" in (state_options("cover", None) or [])
    assert "locked" in (state_options("lock", None) or [])


def test_state_options_are_open_for_numbers_and_weather() -> None:
    assert state_options("sensor", {"options": ["a"]}) is None
    assert state_options("weather", None) is None


# ── cap ──────────────────────────────────────────────────────────────────────
def _entity(entity_id: str) -> dict:
    return {"entity_id": entity_id, "domain": entity_id.split(".", 1)[0]}


def test_cap_keeps_controllables_first_and_is_deterministic() -> None:
    entities = [
        _entity("sensor.temp"),
        _entity("binary_sensor.door"),
        _entity("switch.led_indicator"),
        _entity("light.salon"),
        _entity("climate.salon"),
    ]
    kept = cap_entities(entities, secondary={"switch.led_indicator"}, limit=3)
    # Controllable devices, then the binary sensor; the numeric sensor and the
    # device's config switch are what gives. Sorted by entity_id.
    assert [e["entity_id"] for e in kept] == ["binary_sensor.door", "climate.salon", "light.salon"]
    # Same home, any order in → same list out.
    again = cap_entities(list(reversed(entities)), secondary={"switch.led_indicator"}, limit=3)
    assert again == kept


def test_cap_leaves_a_small_home_whole_and_sorted() -> None:
    entities = [_entity("switch.b"), _entity("light.a")]
    assert [e["entity_id"] for e in cap_entities(entities)] == ["light.a", "switch.b"]


# ── hash ─────────────────────────────────────────────────────────────────────
def _hash(**overrides) -> str:  # noqa: ANN003
    content = {
        "language": "tr",
        "timezone": "Europe/Istanbul",
        "home": {"occupancy_entity": "binary_sensor.laris_home_occupied", "areas": []},
        "entities": [{"entity_id": "light.a", "name": "Işık"}],
    }
    content.update(overrides)
    return inventory_hash(**content)


def test_hash_is_stable_and_sensitive_to_content() -> None:
    assert _hash() == _hash()
    assert len(_hash()) == 64
    assert _hash(language="en") != _hash()
    assert _hash(entities=[{"entity_id": "light.a", "name": "Lamba"}]) != _hash()
    # Key order inside the body does not matter.
    assert _hash(entities=[{"name": "Işık", "entity_id": "light.a"}]) == _hash()


def test_the_automations_are_hashed_whenever_they_are_said() -> None:
    """Spec §17.3. Not said (they could not be read) = the hash of a body without them."""
    automation = {
        "triggers": [{"platform": "sun", "event": "sunrise"}],
        "actions": [{"service": "cover.open_cover", "entity_ids": ["cover.a"]}],
        "partial": False,
    }

    assert _hash(automations=None) == _hash()
    assert _hash(automations=[]) != _hash()  # "none" is a statement
    assert _hash(automations=[automation]) != _hash(automations=[])
    assert _hash(automations=[{**automation, "partial": True}]) != _hash(automations=[automation])
    assert _hash(automations=[dict(reversed(automation.items()))]) == _hash(
        automations=[automation]
    )


# ── registry events ──────────────────────────────────────────────────────────
def test_only_changes_that_can_alter_the_inventory_are_relevant() -> None:
    assert registry_change_is_relevant("create", None, ENTITY_CHANGE_KEYS) is True
    assert registry_change_is_relevant("remove", None, ENTITY_CHANGE_KEYS) is True
    assert registry_change_is_relevant("update", {"area_id": None}, ENTITY_CHANGE_KEYS) is True
    assert registry_change_is_relevant("update", {"name": "x"}, DEVICE_CHANGE_KEYS) is True
    # A phone that rewrites its battery icon every few minutes is not a change.
    icon_change = {"original_icon": "mdi:battery-50"}
    assert registry_change_is_relevant("update", icon_change, ENTITY_CHANGE_KEYS) is False
    assert registry_change_is_relevant("update", {"sw_version": "1"}, DEVICE_CHANGE_KEYS) is False
    assert registry_change_is_relevant("update", {}, ENTITY_CHANGE_KEYS) is False


def test_debounce_waits_for_quiet_but_not_forever() -> None:
    assert debounce_delay(NOW, NOW) == QUIET_PERIOD
    # Churn has kept the timer restarting for 55 minutes: only 5 are left.
    assert debounce_delay(NOW, NOW - timedelta(minutes=55)) == timedelta(minutes=5)
    assert debounce_delay(NOW, NOW - MAX_DEBOUNCE - timedelta(minutes=1)) == timedelta(0)


# ── is an upload due? ────────────────────────────────────────────────────────
def _due(reason: str, **overrides) -> bool:  # noqa: ANN003
    args = {
        "current_hash": "h1",
        "last_hash": "h1",
        "last_sent_at": NOW - timedelta(hours=1),
        "now": NOW,
        "retry_pending": False,
    }
    args.update(overrides)
    return upload_due(reason=reason, **args)


def test_setup_always_uploads() -> None:
    assert _due("setup") is True


def test_a_registry_change_uploads_only_a_different_inventory() -> None:
    assert _due("change") is False
    assert _due("change", current_hash="h2") is True


def test_poll_retries_catches_up_and_sends_one_copy_a_day() -> None:
    assert _due("poll") is False
    assert _due("poll", retry_pending=True) is True
    assert _due("poll", last_hash=None, last_sent_at=None) is True
    assert _due("poll", current_hash="h2") is True
    assert _due("poll", last_sent_at=NOW - HEARTBEAT_INTERVAL) is True
    assert _due("poll", last_sent_at=NOW - HEARTBEAT_INTERVAL + timedelta(minutes=1)) is False
