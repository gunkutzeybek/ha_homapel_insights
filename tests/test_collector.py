"""The collector against a real recorder.

Covers the three things the foundations phase fixes: occupancy comes from the
household's persons (never a bare tracker), an entity inherits its device's
area, and `manual` is read from the recorded context instead of always being
false. And real use (LARIS_SITUATIONS_SPEC.md §17.1, §17.2): a connection drop
is not a use, and what an automation did is not manual — both rebuilt from what
the owner's home recorded on 2026-12-25.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util import ulid as ulid_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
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


# ── real use: a connection drop is not a use (§17.1) ─────────────────────────
def _later(
    hass: HomeAssistant,
    freezer: Any,
    seconds: float,
    entity_id: str,
    state: str,
    context: Context | None = None,
) -> None:
    """`seconds` later the entity is in `state`."""
    freezer.tick(timedelta(seconds=seconds))
    hass.states.async_set(entity_id, state, context=context)


async def test_a_shutter_that_keeps_dropping_off_the_network_was_opened_once(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The owner's terrace shutter: `open` ↔ `unavailable`, about 12 s each, never moved.

    It was uploaded with 1382 on-events in ten days.
    """
    shutter = "cover.salonteraspanjur_cover_1"
    hass.states.async_set(shutter, "closed")
    _later(hass, freezer, 60, shutter, "open", Context(user_id=uuid.uuid4().hex))
    for _ in range(40):
        _later(hass, freezer, 30, shutter, "unavailable")
        _later(hass, freezer, 12, shutter, "open")
    freezer.tick(timedelta(seconds=60))

    windows = await _windows(hass)

    [event] = windows[shutter].on_events
    assert event.manual is True  # the person who opened it, forty drops ago
    assert event.duration_s == pytest.approx(40 * (30 + 12) + 60)


async def test_real_openings_are_still_counted_between_the_drops(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The kitchen shutter: 128 on-events were uploaded for 11 real openings."""
    shutter = "cover.mutfakpanjur_cover_1"
    hass.states.async_set(shutter, "closed")
    for _ in range(3):
        _later(hass, freezer, 60, shutter, "open")
        for _ in range(5):
            _later(hass, freezer, 30, shutter, "unavailable")
            _later(hass, freezer, 12, shutter, "unknown")
            _later(hass, freezer, 1, shutter, "open")
        _later(hass, freezer, 60, shutter, "closed")
    freezer.tick(timedelta(seconds=60))

    windows = await _windows(hass)

    events = windows[shutter].on_events
    assert len(events) == 3
    assert [event.duration_s for event in events] == [pytest.approx(5 * 43 + 60)] * 3


async def test_what_a_gap_ends_and_what_it_hides(hass: HomeAssistant, freezer: Any) -> None:
    person = Context(user_id=uuid.uuid4().hex)
    hass.states.async_set("light.switched_off_while_away", "off")
    hass.states.async_set("light.came_back_on", "off")
    _later(hass, freezer, 10, "light.switched_off_while_away", "on", person)
    _later(hass, freezer, 100, "light.switched_off_while_away", "unavailable")
    _later(hass, freezer, 20, "light.switched_off_while_away", "off")
    _later(hass, freezer, 10, "light.came_back_on", "unavailable")
    _later(hass, freezer, 20, "light.came_back_on", "on", person)
    freezer.tick(timedelta(seconds=60))

    windows = await _windows(hass)

    # on → unavailable → off: it ends where the gap began.
    [ended] = windows["light.switched_off_while_away"].on_events
    assert (ended.duration_s, ended.manual) == (pytest.approx(100), True)
    # off → unavailable → on: a real on-event, but nobody saw who started it —
    # whatever context the row that came back carries.
    [hidden] = windows["light.came_back_on"].on_events
    assert (hidden.duration_s, hidden.manual) == (pytest.approx(60), None)


# ── real use: what an automation did is not manual (§17.2) ───────────────────
async def test_a_sunrise_automation_opening_a_slow_shutter_is_not_manual(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The owner's home, 2026-12-25, "Güneş Doğunca Panjurları Aç" (sun, sunrise + 00:30).

    08:57:51.000  the automation runs: a context of its own, no parent, no user
    08:57:52.310  closed → opening   (the automation's context)
    08:58:09.557  opening → open     (a context of its own: Home Assistant keeps
                                      a service call's context for five seconds)
    All 1541 shutter on-events of ten days were uploaded `manual: true`.
    """
    shutter = "cover.mutfakpanjur_cover_1"
    hass.states.async_set(shutter, "closed")
    freezer.tick(timedelta(minutes=5))
    run_at = dt_util.utcnow()
    run = Context()
    assert run.parent_id is None and run.user_id is None
    hass.bus.async_fire("automation_triggered", {"entity_id": "automation.sunrise"}, context=run)
    freezer.move_to(run_at + timedelta(seconds=1.310))
    hass.states.async_set(shutter, "opening", context=run)
    freezer.move_to(run_at + timedelta(seconds=18.557))
    hass.states.async_set(shutter, "open")
    freezer.move_to(run_at + timedelta(minutes=10))

    windows = await _windows(hass)

    [event] = windows[shutter].on_events
    assert event.start == run_at + timedelta(seconds=18.557)  # open from when it is open
    assert event.manual is False  # started by the row that began the change


async def test_a_real_time_triggered_automation_is_recognised(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The same through Home Assistant's own automation engine, not a hand-made event."""
    shutter = "cover.mutfakpanjur_cover_1"

    async def _open_cover(call: ServiceCall) -> None:
        for entity_id in call.data["entity_id"]:
            hass.states.async_set(entity_id, "opening", context=call.context)

    hass.services.async_register("cover", "open_cover", _open_cover)
    hass.states.async_set(shutter, "closed")
    hass.states.async_set("light.wall_switch", "off")
    run_at = (dt_util.utcnow() + timedelta(minutes=5)).replace(microsecond=0)
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "alias": "Güneş Doğunca Panjurları Aç",
                "trigger": {
                    "platform": "time",
                    "at": dt_util.as_local(run_at).strftime("%H:%M:%S"),
                },
                "action": {"service": "cover.open_cover", "target": {"entity_id": [shutter]}},
            }
        },
    )
    freezer.move_to(run_at)
    async_fire_time_changed(hass, run_at)
    await hass.async_block_till_done()
    assert hass.states.get(shutter).state == "opening"
    assert hass.states.get(shutter).context.parent_id is None  # nothing to go by but the run
    _later(hass, freezer, 17, shutter, "open")
    _later(hass, freezer, 1, "light.wall_switch", "on")
    freezer.tick(timedelta(minutes=5))

    windows = await _windows(hass)

    assert [event.manual for event in windows[shutter].on_events] == [False]
    assert [event.manual for event in windows["light.wall_switch"].on_events] == [True]


async def test_a_person_who_runs_a_script_did_it_themselves(hass: HomeAssistant) -> None:
    person = Context(user_id=uuid.uuid4().hex)
    scheduled = Context()
    hass.bus.async_fire("script_started", {"entity_id": "script.movie"}, context=person)
    hass.bus.async_fire("script_started", {"entity_id": "script.night"}, context=scheduled)
    _turn_on(hass, "light.by_a_person", person)
    _turn_on(hass, "light.by_a_script", scheduled)

    windows = await _windows(hass)

    assert [e.manual for e in windows["light.by_a_person"].on_events] == [True]
    assert [e.manual for e in windows["light.by_a_script"].on_events] == [False]


async def test_a_run_that_began_before_the_window_still_counts(
    hass: HomeAssistant, freezer: Any
) -> None:
    """An automation that waits (a `delay`) changes a state long after it started."""
    run = Context()
    hass.bus.async_fire("automation_triggered", {"entity_id": "automation.slow"}, context=run)
    hass.states.async_set("light.late", "off")
    await async_wait_recording_done(hass)
    freezer.tick(timedelta(hours=3))
    hass.states.async_set("light.late", "on", context=run)
    freezer.tick(timedelta(minutes=1))

    windows = await _windows(hass)

    assert [e.manual for e in windows["light.late"].on_events] == [False]


async def test_runs_that_cannot_be_read_leave_things_as_they_were(hass: HomeAssistant) -> None:
    """The events tables are recorder internals: a failure there is not an error."""
    run = Context()
    hass.bus.async_fire("automation_triggered", {"entity_id": "automation.sunrise"}, context=run)
    _turn_on(hass, "light.by_the_clock", run)
    _turn_on(hass, "light.by_a_state_trigger", Context(parent_id=ulid_util.ulid()))

    with patch.object(collector, "_read_automation_contexts", side_effect=RuntimeError("schema")):
        windows = await _windows(hass)

    assert [e.manual for e in windows["light.by_the_clock"].on_events] == [True]  # as in 0.6.0
    assert [e.manual for e in windows["light.by_a_state_trigger"].on_events] == [False]
