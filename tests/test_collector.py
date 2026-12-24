"""The collector against a real recorder.

Covers the three things the foundations phase fixes: occupancy comes from the
household's persons (never a bare tracker), an entity inherits its device's
area, and `manual` is read from the recorded context instead of always being
false.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import ulid as ulid_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.homapel_insights import collector
from custom_components.homapel_insights.collector import collect_windows

TRACKED = {"device_trackers": ["device_tracker.phone"]}
LOOKBACK = timedelta(hours=1)


@pytest.fixture(autouse=True)
def setup_harness(recorder_mock: Any, enable_custom_integrations: None) -> None:
    """A real (in-memory) recorder."""


async def _windows(hass: HomeAssistant, **kwargs: Any) -> dict[str, Any]:
    await async_wait_recording_done(hass)
    result = await collect_windows(hass, LOOKBACK, **kwargs)
    return {w.entity_id: w for w in result.windows}


def _turn_on(hass: HomeAssistant, entity_id: str, context: Context | None = None) -> None:
    hass.states.async_set(entity_id, "off")
    hass.states.async_set(entity_id, "on", context=context)


# ── manual ───────────────────────────────────────────────────────────────────
async def test_manual_is_read_from_the_recorded_context(hass: HomeAssistant) -> None:
    _turn_on(hass, "light.from_app", Context(user_id=uuid.uuid4().hex))
    _turn_on(hass, "light.from_automation", Context(parent_id=ulid_util.ulid()))
    _turn_on(hass, "light.from_wall_switch")

    windows = await _windows(hass)

    assert [e.manual for e in windows["light.from_app"].on_events] == [True]
    assert [e.manual for e in windows["light.from_automation"].on_events] == [False]
    assert [e.manual for e in windows["light.from_wall_switch"].on_events] == [True]


async def test_manual_is_unknown_when_the_context_cannot_be_read(hass: HomeAssistant) -> None:
    """A recorder layout this code does not know must not break collection."""
    _turn_on(hass, "light.a", Context(parent_id=ulid_util.ulid()))

    with patch.object(collector, "_read_change_origins", side_effect=RuntimeError("schema")):
        windows = await _windows(hass)

    assert [e.manual for e in windows["light.a"].on_events] == [None]


async def test_manual_is_unknown_for_an_interval_that_began_before_the_window(
    hass: HomeAssistant, freezer: Any
) -> None:
    hass.states.async_set("light.old", "on", context=Context(parent_id=ulid_util.ulid()))
    await async_wait_recording_done(hass)
    freezer.tick(timedelta(hours=3))

    windows = await _windows(hass)

    # The change itself is outside the lookback: who started it is not known.
    assert [e.manual for e in windows["light.old"].on_events] == [None]


async def test_attribute_updates_do_not_split_an_on_interval(hass: HomeAssistant) -> None:
    """A thermostat reporting a new temperature is still the same 'on'."""
    context = Context(user_id=uuid.uuid4().hex)
    hass.states.async_set("climate.salon", "off")
    hass.states.async_set("climate.salon", "heat", {"current_temperature": 20}, context=context)
    hass.states.async_set("climate.salon", "heat", {"current_temperature": 21})
    hass.states.async_set("climate.salon", "heat", {"current_temperature": 22})

    windows = await _windows(hass)

    events = windows["climate.salon"].on_events
    assert len(events) == 1
    assert events[0].manual is True


# ── occupancy ────────────────────────────────────────────────────────────────
async def test_away_comes_from_persons_not_from_a_bare_tracker(hass: HomeAssistant) -> None:
    hass.states.async_set("person.ayse", "not_home", TRACKED)
    hass.states.async_set("device_tracker.wall_tablet", "home")
    _turn_on(hass, "light.salon")
    await async_wait_recording_done(hass)

    result = await collect_windows(hass, LOOKBACK)

    assert result.had_presence_data is True
    [window] = result.windows
    assert window.on_events[0].away is True


async def test_no_tracked_person_means_no_presence_data(hass: HomeAssistant) -> None:
    hass.states.async_set("person.kid", "not_home", {"device_trackers": []})
    hass.states.async_set("device_tracker.wall_tablet", "not_home")
    _turn_on(hass, "light.salon")
    await async_wait_recording_done(hass)

    result = await collect_windows(hass, LOOKBACK)

    assert result.had_presence_data is False
    assert result.windows[0].on_events[0].away is False


async def test_excluded_persons_do_not_shape_the_timeline(hass: HomeAssistant) -> None:
    hass.states.async_set("person.ayse", "not_home", TRACKED)
    hass.states.async_set("person.guest", "home", TRACKED)
    _turn_on(hass, "light.salon")
    await async_wait_recording_done(hass)

    counted = await collect_windows(hass, LOOKBACK)
    assert counted.windows[0].on_events[0].away is False  # the guest is home

    excluded = await collect_windows(hass, LOOKBACK, frozenset({"person.guest"}))
    assert excluded.windows[0].on_events[0].away is True


# ── area ─────────────────────────────────────────────────────────────────────
async def test_an_entity_inherits_its_devices_area(hass: HomeAssistant) -> None:
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    salon = ar.async_get(hass).async_create("Salon")
    mutfak = ar.async_get(hass).async_create("Mutfak")
    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("test", "d1")}
    )
    device_registry.async_update_device(device.id, area_id=salon.id)
    entity_registry = er.async_get(hass)
    via_device = entity_registry.async_get_or_create(
        "light", "test", "u1", device_id=device.id, suggested_object_id="via_device"
    )
    own_area = entity_registry.async_get_or_create(
        "light", "test", "u2", device_id=device.id, suggested_object_id="own_area"
    )
    entity_registry.async_update_entity(own_area.entity_id, area_id=mutfak.id)
    for entity_id in (via_device.entity_id, own_area.entity_id, "light.unregistered"):
        _turn_on(hass, entity_id)

    windows = await _windows(hass)

    assert windows["light.via_device"].area_id == salon.id
    assert windows["light.own_area"].area_id == mutfak.id  # its own area wins
    assert windows["light.unregistered"].area_id is None
