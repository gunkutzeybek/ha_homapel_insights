"""What Laris Situations leans on in Home Assistant itself.

The watcher arms cloud-authored `trigger` / `condition` configs with HA's own
helpers — no automation entity, nothing written to `automations.yaml`
(LARIS_SITUATIONS_SPEC.md §11, the edge spike). These tests pin the behaviour
of those helpers, without this integration in the way: if a Home Assistant
release changes them, this file is what goes red.
"""

from __future__ import annotations

import logging
import os
from datetime import timedelta
from typing import Any

import pytest
import voluptuous as vol
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition as condition_helper
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import trigger as trigger_helper
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

_LOGGER = logging.getLogger(__name__)

OCCUPANCY = "binary_sensor.laris_home_occupied"

# The example of spec §4 A2, as the cloud sends it (plain JSON).
AWAY_TRIGGER = [{"platform": "state", "entity_id": OCCUPANCY, "to": "off", "for": {"minutes": 10}}]
CLIMATE_NOT_OFF = [
    {
        "condition": "not",
        "conditions": [{"condition": "state", "entity_id": "climate.salon", "state": "off"}],
    }
]


class _Fires:
    """Collects what a trigger hands to its action."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    @property
    def action(self):
        # HA looks at the callable itself to decide how to run it: it has to be
        # a real coroutine function (or a @callback), not an object with an
        # async `__call__` — that one is called and never awaited.
        async def _action(run_variables: dict[str, Any], context: Context | None = None) -> None:
            self.calls.append(run_variables)

        return _action


def _log(level: int, msg: str, **kwargs: Any) -> None:
    """`log_cb` of async_initialize_triggers."""


async def _arm(hass: HomeAssistant, raw: list[dict], fires: _Fires):
    config = await trigger_helper.async_validate_trigger_config(hass, cv.TRIGGER_SCHEMA(raw))
    return await trigger_helper.async_initialize_triggers(
        hass, config, fires.action, "homapel_insights", "situation test", _log
    )


async def _checker(hass: HomeAssistant, raw: list[dict]):
    config = await condition_helper.async_validate_conditions_config(
        hass, cv.CONDITIONS_SCHEMA(raw)
    )
    return await condition_helper.async_conditions_from_config(
        hass, config, _LOGGER, "situation test"
    )


async def _tick(hass: HomeAssistant, freezer, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def test_state_trigger_with_for_fires_without_an_automation(
    hass: HomeAssistant, freezer
) -> None:
    hass.states.async_set(OCCUPANCY, "on")
    hass.states.async_set("climate.salon", "cool")
    fires = _Fires()
    remove = await _arm(hass, AWAY_TRIGGER, fires)
    check = await _checker(hass, CLIMATE_NOT_OFF)
    assert remove is not None

    hass.states.async_set(OCCUPANCY, "off")
    await hass.async_block_till_done()
    await _tick(hass, freezer, timedelta(minutes=9))
    assert fires.calls == []  # `for` has not elapsed

    await _tick(hass, freezer, timedelta(minutes=2))
    assert len(fires.calls) == 1
    assert fires.calls[0]["trigger"]["platform"] == "state"
    assert fires.calls[0]["trigger"]["entity_id"] == OCCUPANCY
    assert check() is True

    hass.states.async_set("climate.salon", "off")
    await hass.async_block_till_done()
    assert check() is False

    # Nothing of this is an automation: no entity, no state, no file.
    assert hass.states.async_entity_ids("automation") == []
    assert [e for e in er.async_get(hass).entities.values() if e.domain == "automation"] == []
    assert not os.path.exists(hass.config.path("automations.yaml"))
    remove()


async def test_for_is_cancelled_when_the_state_goes_back(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set(OCCUPANCY, "on")
    fires = _Fires()
    remove = await _arm(hass, AWAY_TRIGGER, fires)

    hass.states.async_set(OCCUPANCY, "off")
    await hass.async_block_till_done()
    await _tick(hass, freezer, timedelta(minutes=5))
    hass.states.async_set(OCCUPANCY, "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, timedelta(minutes=30))

    assert fires.calls == []
    remove()


async def test_removed_triggers_stop_firing_and_can_be_armed_again(
    hass: HomeAssistant, freezer
) -> None:
    hass.states.async_set("light.salon", "off")
    raw = [{"platform": "state", "entity_id": "light.salon", "to": "on", "for": {"minutes": 1}}]
    fires = _Fires()
    remove = await _arm(hass, raw, fires)

    # Removed while the `for` timer is running: the pending fire is dropped too.
    hass.states.async_set("light.salon", "on")
    await hass.async_block_till_done()
    remove()
    await _tick(hass, freezer, timedelta(minutes=5))
    assert fires.calls == []

    hass.states.async_set("light.salon", "off")
    await hass.async_block_till_done()
    remove = await _arm(hass, raw, fires)
    hass.states.async_set("light.salon", "on")
    await hass.async_block_till_done()
    await _tick(hass, freezer, timedelta(minutes=2))
    assert len(fires.calls) == 1
    remove()


async def test_a_state_that_already_holds_does_not_fire_on_arming(
    hass: HomeAssistant, freezer
) -> None:
    """Automation semantics: only a change fires, not the state found at arming."""
    hass.states.async_set(OCCUPANCY, "off")
    fires = _Fires()
    remove = await _arm(hass, AWAY_TRIGGER, fires)

    await _tick(hass, freezer, timedelta(hours=1))

    assert fires.calls == []
    remove()


async def test_numeric_state_time_and_sun_triggers(hass: HomeAssistant, freezer) -> None:
    freezer.move_to("2026-12-23 10:00:00+00:00")
    await hass.config.async_set_time_zone("UTC")
    hass.states.async_set("sensor.salon_co2", "600")

    numeric = _Fires()
    remove_numeric = await _arm(
        hass,
        [{"platform": "numeric_state", "entity_id": "sensor.salon_co2", "above": 1200}],
        numeric,
    )
    at_time = _Fires()
    remove_time = await _arm(hass, [{"platform": "time", "at": "10:30:00"}], at_time)
    sun = _Fires()
    remove_sun = await _arm(hass, [{"platform": "sun", "event": "sunset"}], sun)
    assert remove_numeric and remove_time and remove_sun

    hass.states.async_set("sensor.salon_co2", "1500")
    await hass.async_block_till_done()
    assert len(numeric.calls) == 1

    await _tick(hass, freezer, timedelta(minutes=31))
    assert len(at_time.calls) == 1

    await _tick(hass, freezer, timedelta(hours=24))
    assert len(sun.calls) == 1

    for remove in (remove_numeric, remove_time, remove_sun):
        remove()


async def test_condition_kinds(hass: HomeAssistant, freezer) -> None:
    # The test home sits in California; 07:30 UTC is 23:30 there.
    await hass.config.async_set_time_zone("America/Los_Angeles")
    freezer.move_to("2026-12-24 07:30:00+00:00")
    hass.states.async_set("media_player.tv", "playing")
    hass.states.async_set("sensor.salon_temperature", "27.5")

    night_tv = await _checker(
        hass,
        [
            {"condition": "state", "entity_id": "media_player.tv", "state": ["playing", "on"]},
            {"condition": "time", "after": "23:00:00", "before": "06:00:00"},
            {
                "condition": "or",
                "conditions": [
                    {
                        "condition": "numeric_state",
                        "entity_id": "sensor.salon_temperature",
                        "above": 30,
                    },
                    {
                        "condition": "and",
                        "conditions": [
                            {
                                "condition": "numeric_state",
                                "entity_id": "sensor.salon_temperature",
                                "below": 28,
                            },
                            {"condition": "sun", "after": "sunset"},
                        ],
                    },
                ],
            },
        ],
    )
    assert night_tv() is True

    hass.states.async_set("media_player.tv", "off")
    await hass.async_block_till_done()
    assert night_tv() is False


async def test_a_missing_entity_reads_as_not_true(hass: HomeAssistant) -> None:
    """A condition on an entity that is gone is false (and logged), never an error."""
    check = await _checker(
        hass, [{"condition": "state", "entity_id": "climate.gone", "state": "cool"}]
    )
    assert check() is False


@pytest.mark.parametrize(
    "raw",
    [
        [{"platform": "state", "entity_id": "not an entity id", "to": "off"}],
        [{"platform": "state", "entity_id": OCCUPANCY, "to": "off", "nonsense": 1}],
        [{"platform": "no_such_platform"}],
        [{"platform": "numeric_state", "entity_id": "sensor.x"}],
    ],
)
async def test_bad_trigger_configs_are_rejected_by_validation(
    hass: HomeAssistant, raw: list[dict]
) -> None:
    with pytest.raises(vol.Invalid):
        await trigger_helper.async_validate_trigger_config(hass, cv.TRIGGER_SCHEMA(raw))


@pytest.mark.parametrize(
    "raw",
    [
        [{"condition": "state", "entity_id": "climate.salon"}],
        [{"condition": "no_such_condition"}],
        [{"condition": "numeric_state", "entity_id": "sensor.x"}],
    ],
)
async def test_bad_condition_configs_are_rejected_by_validation(
    hass: HomeAssistant, raw: list[dict]
) -> None:
    # An unknown condition is a HomeAssistantError, not a vol.Invalid.
    with pytest.raises((vol.Invalid, HomeAssistantError)):
        await condition_helper.async_validate_conditions_config(hass, cv.CONDITIONS_SCHEMA(raw))
