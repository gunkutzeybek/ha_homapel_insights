"""Inventory upload on a real HA — LARIS_SITUATIONS_SPEC.md §4 A1.

`build_inventory` reading the registries, and `InventoryReporter` deciding when
the cloud hears about it: on setup, after a debounced registry change, and from
the hourly poll (retry / daily copy). The HA-free rules are in
`tests/test_inventory_rules.py`.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.const import __version__ as ha_version
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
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
from custom_components.homapel_insights.inventory import build_inventory

CLOUD_BASE_URL = "https://insights.test"
INVENTORY_URL = f"{CLOUD_BASE_URL}/v1/insights/inventory"
OBSERVATIONS_URL = f"{CLOUD_BASE_URL}/v1/insights/observations"
TRACKED = {"device_trackers": ["device_tracker.phone"]}


@pytest.fixture(autouse=True)
def setup_harness(recorder_mock: Any, enable_custom_integrations: None) -> None:
    """Load custom_components/homapel_insights against a stub recorder."""


def _entry(hass: HomeAssistant, *, opt_in: bool = True, options: dict | None = None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-1234",
        data={
            CONF_API_KEY: "laris_key_1",
            CONF_CLOUD_BASE_URL: CLOUD_BASE_URL,
            CONF_VOICE_API_BASE: "https://api.test",
            CONF_UNIT_ID: "unit-1234",
            CONF_OPT_IN: opt_in,
        },
        options=options or {},
    )
    entry.add_to_hass(hass)
    return entry


def _mock_cloud(aioclient_mock: AiohttpClientMocker, *, inventory_status: int = 200) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        INVENTORY_URL,
        status=inventory_status,
        json={"schema_version": 3, "status": "queued"} if inventory_status == 200 else {},
    )
    aioclient_mock.post(OBSERVATIONS_URL, json={"pending_suggestions": []})
    # This home's cloud has no situations (tests/test_situations.py covers them).
    aioclient_mock.get(f"{CLOUD_BASE_URL}/v1/insights/situations", status=404)


def _inventory_posts(aioclient_mock: AiohttpClientMocker) -> list[dict]:
    return [call[2] for call in aioclient_mock.mock_calls if str(call[1]) == INVENTORY_URL]


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _advance(hass: HomeAssistant, freezer: Any, delta: timedelta) -> None:
    """Move the clock forward and let whatever became due run."""
    freezer.tick(delta)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)


def _home(hass: HomeAssistant) -> dict[str, Any]:
    """A small home: one device with a climate + sensors, and things to leave out."""
    source = MockConfigEntry(domain="daikin")
    source.add_to_hass(hass)
    salon = ar.async_get(hass).async_create("Salon")
    devices = dr.async_get(hass)
    entities = er.async_get(hass)

    klima = devices.async_get_or_create(
        config_entry_id=source.entry_id,
        identifiers={("daikin", "ac1")},
        manufacturer="Daikin",
        model="FTXM",
        name="Salon Kliması",
    )
    devices.async_update_device(klima.id, area_id=salon.id)
    entities.async_get_or_create(
        "climate",
        "daikin",
        "ac1",
        device_id=klima.id,
        suggested_object_id="salon",
        has_entity_name=True,
        capabilities={"hvac_modes": ["off", "cool", "heat"]},
    )
    entities.async_get_or_create(
        "sensor",
        "daikin",
        "ac1_temp",
        device_id=klima.id,
        suggested_object_id="salon_sicaklik",
        has_entity_name=True,
        original_name="Sıcaklık",
        original_device_class="temperature",
        unit_of_measurement="°C",
    )
    # Left out: no useful class, hidden, disabled.
    entities.async_get_or_create(
        "sensor", "daikin", "ac1_rssi", device_id=klima.id, original_device_class="signal_strength"
    )
    entities.async_get_or_create(
        "light", "daikin", "hidden", hidden_by=er.RegistryEntryHider.USER
    )
    entities.async_get_or_create(
        "switch", "daikin", "disabled", disabled_by=er.RegistryEntryDisabler.USER
    )

    # Left out: a phone (tracked device) and everything hanging off it.
    phone = devices.async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("mobile_app", "p1")}, name="Ayşe iPhone"
    )
    entities.async_get_or_create("device_tracker", "mobile_app", "p1", device_id=phone.id)
    entities.async_get_or_create(
        "sensor",
        "mobile_app",
        "p1_battery",
        device_id=phone.id,
        suggested_object_id="ayse_iphone_battery",
        original_device_class="battery",
    )
    # Left out: persons.
    hass.states.async_set("person.ayse", "home", TRACKED)
    # Kept: a YAML entity that exists only as a state.
    hass.states.async_set("light.yaml_lamba", "on", {"friendly_name": "YAML Lamba"})
    return {"salon": salon, "klima": klima}


# ── build_inventory ──────────────────────────────────────────────────────────
async def test_build_inventory_lists_what_the_home_has(hass: HomeAssistant) -> None:
    home = _home(hass)
    entry = _entry(hass)

    body = build_inventory(hass, entry, "0.5.0")

    assert body["schema_version"] == 3
    assert body["ha_version"] == ha_version
    assert body["integration_version"] == "0.5.0"
    assert body["language"] == hass.config.language
    assert body["timezone"] == hass.config.time_zone
    assert len(body["inventory_hash"]) == 64

    by_id = {e["entity_id"]: e for e in body["entities"]}
    assert sorted(by_id) == ["climate.salon", "light.yaml_lamba", "sensor.salon_sicaklik"]
    assert by_id["climate.salon"] == {
        "entity_id": "climate.salon",
        "domain": "climate",
        "device_class": None,
        # has_entity_name with no name of its own → the device's name
        "name": "Salon Kliması",
        # no area of its own → its device's area
        "area_id": home["salon"].id,
        "device": {
            "id": home["klima"].id,
            "manufacturer": "Daikin",
            "model": "FTXM",
            "integration": "daikin",
        },
        "state_options": ["off", "cool", "heat"],
        "unit": None,
    }
    assert by_id["sensor.salon_sicaklik"]["name"] == "Salon Kliması Sıcaklık"
    assert by_id["sensor.salon_sicaklik"]["device_class"] == "temperature"
    assert by_id["sensor.salon_sicaklik"]["unit"] == "°C"
    assert by_id["sensor.salon_sicaklik"]["state_options"] is None
    assert by_id["light.yaml_lamba"]["name"] == "YAML Lamba"
    assert by_id["light.yaml_lamba"]["device"] is None

    # Only the areas an entity is in.
    assert body["home"]["areas"] == [{"area_id": home["salon"].id, "name": "Salon"}]


async def test_nothing_personal_is_in_the_inventory(hass: HomeAssistant) -> None:
    _home(hass)
    body = build_inventory(hass, _entry(hass), "0.5.0")

    serialised = str(body)
    for forbidden in ("person.", "device_tracker.", "Ayşe", "iphone", "latitude"):
        assert forbidden not in serialised


async def test_inventory_hash_ignores_versions_but_not_the_home(hass: HomeAssistant) -> None:
    _home(hass)
    entry = _entry(hass)

    first = build_inventory(hass, entry, "0.5.0")
    assert build_inventory(hass, entry, "0.6.0")["inventory_hash"] == first["inventory_hash"]

    er.async_get(hass).async_update_entity("climate.salon", name="Oturma Odası Kliması")
    assert build_inventory(hass, entry, "0.5.0")["inventory_hash"] != first["inventory_hash"]


async def test_occupancy_block_reports_the_real_entity(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _mock_cloud(aioclient_mock)
    entry = _entry(hass)
    # Before the entity exists there is no signal to offer.
    assert build_inventory(hass, entry, "0.5.0")["home"]["occupancy_available"] is False

    await _setup(hass, entry)
    home = build_inventory(hass, entry, "0.5.0")["home"]
    assert home["occupancy_entity"] == OCCUPANCY_ENTITY_ID
    assert home["occupancy_available"] is False  # no tracked person yet

    hass.states.async_set("person.ayse", "not_home", TRACKED)
    assert build_inventory(hass, entry, "0.5.0")["home"]["occupancy_available"] is True

    # A phone off the network is not a home without the signal.
    hass.states.async_set("person.ayse", "unknown", TRACKED)
    assert build_inventory(hass, entry, "0.5.0")["home"]["occupancy_available"] is True

    hass.config_entries.async_update_entry(
        entry, options={CONF_EXCLUDED_PERSONS: ["person.ayse"]}
    )
    assert build_inventory(hass, entry, "0.5.0")["home"]["occupancy_available"] is False


# ── when it is uploaded ──────────────────────────────────────────────────────
async def test_inventory_is_uploaded_on_setup(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _home(hass)
    _mock_cloud(aioclient_mock)

    await _setup(hass, _entry(hass))

    [body] = _inventory_posts(aioclient_mock)
    assert body["schema_version"] == 3
    assert "climate.salon" in {e["entity_id"] for e in body["entities"]}
    # The occupancy entity is part of what the home has.
    assert OCCUPANCY_ENTITY_ID in {e["entity_id"] for e in body["entities"]}


async def test_nothing_is_uploaded_without_the_opt_in(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    _home(hass)
    _mock_cloud(aioclient_mock)
    entry = _entry(hass, opt_in=False)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    er.async_get(hass).async_update_entity("climate.salon", name="Yeni Ad")
    await _advance(hass, freezer, timedelta(hours=2))

    assert aioclient_mock.call_count == 0
    assert hass.states.get(OCCUPANCY_ENTITY_ID) is None


async def test_a_registry_change_is_uploaded_after_ten_quiet_minutes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    _home(hass)
    _mock_cloud(aioclient_mock)
    await _setup(hass, _entry(hass))
    assert len(_inventory_posts(aioclient_mock)) == 1

    registry = er.async_get(hass)
    registry.async_update_entity("climate.salon", name="Oturma Odası Kliması")
    await _advance(hass, freezer, timedelta(minutes=6))
    # A second change inside the quiet period restarts the wait.
    registry.async_get_or_create("light", "daikin", "new", suggested_object_id="yeni_lamba")
    await _advance(hass, freezer, timedelta(minutes=6))
    assert len(_inventory_posts(aioclient_mock)) == 1

    await _advance(hass, freezer, timedelta(minutes=5))

    posts = _inventory_posts(aioclient_mock)
    assert len(posts) == 2
    by_id = {e["entity_id"]: e for e in posts[1]["entities"]}
    assert by_id["climate.salon"]["name"] == "Oturma Odası Kliması"
    assert "light.yeni_lamba" in by_id
    assert posts[1]["inventory_hash"] != posts[0]["inventory_hash"]


async def test_a_change_that_leaves_the_inventory_alone_is_not_uploaded(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    _home(hass)
    _mock_cloud(aioclient_mock)
    await _setup(hass, _entry(hass))

    registry = er.async_get(hass)
    # Noise: an icon. Relevant but without effect: an entity that is filtered out.
    registry.async_update_entity("climate.salon", icon="mdi:air-conditioner")
    registry.async_get_or_create("sensor", "daikin", "noise", original_device_class="frequency")
    await _advance(hass, freezer, timedelta(minutes=11))

    assert len(_inventory_posts(aioclient_mock)) == 1


async def test_a_failed_upload_is_retried_by_the_hourly_poll(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    _home(hass)
    _mock_cloud(aioclient_mock, inventory_status=503)
    await _setup(hass, _entry(hass))
    assert len(_inventory_posts(aioclient_mock)) == 1

    _mock_cloud(aioclient_mock)
    await _advance(hass, freezer, timedelta(hours=1, minutes=1))
    assert len(_inventory_posts(aioclient_mock)) == 1  # the retry went through

    # Sent and unchanged: the next hourly poll stays quiet…
    await _advance(hass, freezer, timedelta(hours=1, minutes=1))
    assert len(_inventory_posts(aioclient_mock)) == 1
    # …until a day has passed.
    await _advance(hass, freezer, timedelta(hours=23))
    assert len(_inventory_posts(aioclient_mock)) == 2


async def test_an_update_is_told_on_the_next_setup_although_nothing_changed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The cloud reads `integration_version` to know what this edge understands (§15).

    An update restarts Home Assistant; the setup upload goes out even though the
    inventory, and so its hash, is what the cloud already has.
    """
    _home(hass)
    _mock_cloud(aioclient_mock)
    entry = _entry(hass)
    await _setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    await _setup(hass, entry)

    first, second = _inventory_posts(aioclient_mock)
    assert first["inventory_hash"] == second["inventory_hash"]
    manifest = Path(__file__).parents[1] / "custom_components" / DOMAIN / "manifest.json"
    released = json.loads(manifest.read_text(encoding="utf-8"))["version"]
    assert second["integration_version"] == released == "0.6.0"


async def test_a_cloud_without_the_route_does_not_break_the_poll(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    """An older cloud 404s the inventory; observations must keep flowing."""
    _home(hass)
    _mock_cloud(aioclient_mock, inventory_status=404)
    await _setup(hass, _entry(hass))

    await _advance(hass, freezer, timedelta(hours=1, minutes=1))

    urls = [str(call[1]) for call in aioclient_mock.mock_calls]
    assert OBSERVATIONS_URL in urls
    observation = next(c[2] for c in aioclient_mock.mock_calls if str(c[1]) == OBSERVATIONS_URL)
    assert observation["schema_version"] == 2  # the existing route stays on v2


async def test_unload_stops_listening(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    _home(hass)
    _mock_cloud(aioclient_mock)
    entry = _entry(hass)
    await _setup(hass, entry)

    er.async_get(hass).async_update_entity("climate.salon", name="Bekleyen Değişiklik")
    assert await hass.config_entries.async_unload(entry.entry_id)
    er.async_get(hass).async_update_entity("climate.salon", name="Sonraki Değişiklik")
    await _advance(hass, freezer, timedelta(hours=2))

    assert len(_inventory_posts(aioclient_mock)) == 1  # only the setup upload
