"""`binary_sensor.laris_home_occupied` on a real HA — LARIS_SITUATIONS_SPEC.md §5."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.homapel_insights.const import (
    CONF_API_KEY,
    CONF_CLOUD_BASE_URL,
    CONF_EXCLUDED_PERSONS,
    CONF_OPT_IN,
    CONF_UNIT_ID,
    CONF_VOICE_API_BASE,
    DOMAIN,
    OCCUPANCY_ENTITY_ID,
)

CLOUD_BASE_URL = "https://insights.test"
TRACKED = {"device_trackers": ["device_tracker.phone"]}


@pytest.fixture(autouse=True)
def setup_harness(
    recorder_mock: Any, enable_custom_integrations: None, aioclient_mock: AiohttpClientMocker
) -> None:
    """A stub recorder, and a cloud that takes the inventory and has no situations."""
    aioclient_mock.post(
        f"{CLOUD_BASE_URL}/v1/insights/inventory", json={"schema_version": 3, "status": "queued"}
    )
    aioclient_mock.get(f"{CLOUD_BASE_URL}/v1/insights/situations", status=404)


async def _setup(hass: HomeAssistant, options: dict[str, Any] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-1234",
        data={
            CONF_API_KEY: "laris_key_1",
            CONF_CLOUD_BASE_URL: CLOUD_BASE_URL,
            CONF_VOICE_API_BASE: "https://api.test",
            CONF_UNIT_ID: "unit-1234",
            CONF_OPT_IN: True,
        },
        options=options or {},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _state(hass: HomeAssistant) -> str:
    state = hass.states.get(OCCUPANCY_ENTITY_ID)
    assert state is not None, "the occupancy entity must get the id the spec names"
    return state.state


async def test_unavailable_when_nobody_is_counted(hass: HomeAssistant) -> None:
    # No person at all.
    await _setup(hass)
    assert _state(hass) == "unavailable"

    # A person without a tracker never counts, whatever its state says.
    hass.states.async_set("person.kid", "home", {"device_trackers": []})
    await hass.async_block_till_done()
    assert _state(hass) == "unavailable"

    # A tracked person whose whereabouts are unknown does not count either.
    hass.states.async_set("person.ayse", "unknown", TRACKED)
    await hass.async_block_till_done()
    assert _state(hass) == "unavailable"


async def test_follows_the_counted_persons(hass: HomeAssistant) -> None:
    hass.states.async_set("person.ayse", "home", TRACKED)
    hass.states.async_set("person.ali", "not_home", TRACKED)
    await _setup(hass)
    assert _state(hass) == "on"
    assert hass.states.get(OCCUPANCY_ENTITY_ID).attributes["device_class"] == "occupancy"

    hass.states.async_set("person.ayse", "Work", TRACKED)
    await hass.async_block_till_done()
    assert _state(hass) == "off"

    hass.states.async_set("person.ali", "home", TRACKED)
    await hass.async_block_till_done()
    assert _state(hass) == "on"


async def test_a_bare_device_tracker_does_not_make_the_home_occupied(
    hass: HomeAssistant,
) -> None:
    """The bug the old rule had: one stationary tracker = occupied forever."""
    hass.states.async_set("device_tracker.wall_tablet", "home")
    hass.states.async_set("person.ayse", "not_home", TRACKED)
    await _setup(hass)
    assert _state(hass) == "off"


async def test_a_person_added_later_is_picked_up(hass: HomeAssistant) -> None:
    await _setup(hass)
    assert _state(hass) == "unavailable"

    hass.states.async_set("person.ayse", "home", TRACKED)
    await hass.async_block_till_done()
    assert _state(hass) == "on"


async def test_excluded_persons_are_ignored_and_the_option_applies_live(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("person.ayse", "home", TRACKED)
    hass.states.async_set("person.guest", "not_home", TRACKED)
    entry = await _setup(hass, {CONF_EXCLUDED_PERSONS: ["person.ayse"]})
    assert _state(hass) == "off"

    # Excluding everyone leaves no signal at all.
    hass.config_entries.async_update_entry(
        entry, options={CONF_EXCLUDED_PERSONS: ["person.ayse", "person.guest"]}
    )
    await hass.async_block_till_done()
    assert _state(hass) == "unavailable"

    hass.config_entries.async_update_entry(entry, options={CONF_EXCLUDED_PERSONS: []})
    await hass.async_block_till_done()
    assert _state(hass) == "on"


async def test_unload_removes_the_entity_cleanly(hass: HomeAssistant) -> None:
    hass.states.async_set("person.ayse", "home", TRACKED)
    entry = await _setup(hass)
    assert _state(hass) == "on"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass) == "unavailable"

    # A person changing after unload must not reach a dead entity.
    hass.states.async_set("person.ayse", "not_home", TRACKED)
    await hass.async_block_till_done()
    assert _state(hass) == "unavailable"


@pytest.mark.parametrize(
    ("language", "name"), [("en", "Laris home occupied"), ("tr", "Laris ev dolu")]
)
async def test_the_entity_name_follows_the_home_language(
    hass: HomeAssistant, language: str, name: str
) -> None:
    hass.config.language = language
    await _setup(hass)
    assert hass.states.get(OCCUPANCY_ENTITY_ID).attributes["friendly_name"] == name
