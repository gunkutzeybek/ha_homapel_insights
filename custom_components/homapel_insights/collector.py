"""Periodic recorder-history collection (HA-coupled).

Reads significant state history for the analyzed domains and reconstructs
`StateSpan`s, then hands them to the pure rollup. Also builds two context
streams shipped with each observation so the cloud LLM can reason about them:

* an occupancy timeline (from the history of the household's `person` entities,
  the same rule as `binary_sensor.laris_home_occupied` — spec §5) → each on-event
  is tagged `away` when the home was empty for the majority of its span;
* per-entity energy totals (from sibling kWh sensors on the same device).

Each on-event is also tagged `manual` (a person started it, not an automation).
The history API returns states without their context, so that comes from a
second, narrow read of the recorder's context columns (`_read_change_origins`)
and of the automation and script runs it kept (`_read_automation_contexts`).

An on-event is real use (spec §17.1, §17.2): a connection drop inside it does
not end it, and its origin is the row that began the change
(`analysis.rollup.on_periods`).

Periodic-only for MVP (the plan's recommendation); live streaming is deferred to
a later safety allowlist.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .analysis.household import tracked_person_ids
from .analysis.models import EntityWindow
from .analysis.occupancy import OccupancyTimeline, build_occupancy, presence_intervals
from .analysis.origin import ChangeOrigins
from .analysis.rollup import StateSpan, build_windows, on_periods
from .household import person_snapshots

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State

_LOGGER = logging.getLogger(__name__)


@dataclass
class CollectionResult:
    """One tick's collected observations plus the context the cloud needs.

    `window_start`/`window_end` bound the lookback this tick covered.
    `had_presence_data` is the OccupancyTimeline's `has_data` — whether any
    tracked person had history, so the cloud can read absent "away" tags correctly.
    """

    windows: list[EntityWindow] = field(default_factory=list)
    window_start: datetime | None = None
    window_end: datetime | None = None
    had_presence_data: bool = False

# Domains the analyzers care about. Energy/power live in `sensor` and are pulled
# separately as a context stream (see _collect_energy).
ANALYZED_DOMAINS = {"light", "switch", "fan", "climate", "cover", "media_player"}

# Context rows are read in chunks so the IN (...) list stays well under SQLite's
# bound-variable limit on any install.
_ORIGIN_CHUNK = 500

# The events Home Assistant records when an automation or a script starts a run.
_RUN_EVENT_TYPES = ("automation_triggered", "script_started")
# A run can change a state long after it started (a `delay`, a `wait`): runs
# that began this long before the window are read too.
_RUN_LOOKBEHIND = timedelta(days=1)

# Energy sensor units we know how to total (cumulative meters).
_ENERGY_UNITS = {"kWh": 1.0, "Wh": 0.001}


def _entities_in_domains(hass: HomeAssistant, domains: set[str]) -> list[str]:
    return [
        state.entity_id
        for state in hass.states.async_all()
        if state.entity_id.split(".", 1)[0] in domains
    ]


def entity_area_id(
    entry: er.RegistryEntry | None, device_registry: dr.DeviceRegistry
) -> str | None:
    """An entity's area: its own, else the area of the device it belongs to.

    Most entities are placed through their device and carry no area of their
    own, so reading only the entity's `area_id` loses the room for most of a home.
    """
    if entry is None:
        return None
    if entry.area_id:
        return entry.area_id
    if entry.device_id and (device := device_registry.async_get(entry.device_id)):
        return device.area_id
    return None


def _area_map(hass: HomeAssistant, entity_ids: list[str]) -> dict[str, str]:
    registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    out: dict[str, str] = {}
    for entity_id in entity_ids:
        if area_id := entity_area_id(registry.async_get(entity_id), device_registry):
            out[entity_id] = area_id
    return out


def _state_spans(states: list[State], end_ts) -> list[tuple]:  # noqa: ANN001
    """(state, start, end) for each contiguous stretch one entity held a state.

    Consecutive rows with the same state are one stretch: for some domains
    (climate, humidifier, water heater…) the history API also returns
    attribute-only updates, and a thermostat reporting a new temperature has not
    been switched on again.
    """
    spans: list[tuple] = []
    for st in states:
        start = getattr(st, "last_changed", None)
        if start is None:
            continue
        state = str(st.state)
        if spans and spans[-1][0] == state:
            continue
        if spans:
            previous_state, previous_start, _ = spans[-1]
            spans[-1] = (previous_state, previous_start, start)
        spans.append((state, start, end_ts))
    return spans


def _states_to_spans(
    entity_id: str,
    states: list[State],
    end_ts,  # noqa: ANN001
    origins: ChangeOrigins | None = None,
) -> list[StateSpan]:
    """One entity's on-periods, each with who started it."""
    domain = entity_id.split(".", 1)[0]
    return [
        StateSpan(
            entity_id=entity_id,
            state=period.state,
            start=period.start,
            end=period.end,
            # `manual` is looked up, not read off the state: recorder history
            # states carry an empty context. Unknown stays None.
            manual=origins.lookup(entity_id, period.origin_at)
            if origins is not None and period.origin_at is not None
            else None,
        )
        for period in on_periods(domain, _state_spans(states, end_ts))
    ]


def _build_occupancy(
    history: dict, person_ids: list[str], end  # noqa: ANN001
) -> OccupancyTimeline:
    """The home-vs-away timeline of the tracked persons (spec §5)."""
    if not person_ids:
        return build_occupancy([], has_data=False)
    home: list[tuple] = []
    known: list[tuple] = []
    for entity_id in person_ids:
        person_home, person_known = presence_intervals(
            _state_spans(history.get(entity_id, []), end)
        )
        home.extend(person_home)
        known.extend(person_known)
    return build_occupancy(home, has_data=bool(known), known_intervals=known)


def _read_change_origins(
    hass: HomeAssistant, start: datetime, end: datetime, entity_ids: list[str]
) -> ChangeOrigins:
    """Read who started each state change of `entity_ids` (recorder executor).

    The recorder stores the context of every state change (`context_id_bin`,
    `context_user_id_bin`, `context_parent_id_bin`) but its history API drops
    it, so this reads those columns directly — only for rows that are a real
    state change; user and parent only as "set / not set", the context id to
    match it against the automation and script runs. It leans on the recorder's
    table layout, which is not a public API; the caller treats any failure as
    "origin unknown".
    """
    # Imported here, not at module level: if a future Home Assistant moves these
    # internals, only this lookup fails — not the whole integration.
    from homeassistant.components.recorder.db_schema import States
    from homeassistant.components.recorder.util import session_scope
    from sqlalchemy import select

    origins = ChangeOrigins()
    start_ts = start.timestamp()
    end_ts = end.timestamp()
    with session_scope(hass=hass, read_only=True) as session:
        metadata = get_instance(hass).states_meta_manager.get_many(entity_ids, session, False)
        entity_by_metadata_id = {
            metadata_id: entity_id
            for entity_id, metadata_id in metadata.items()
            if metadata_id is not None
        }
        metadata_ids = list(entity_by_metadata_id)
        for offset in range(0, len(metadata_ids), _ORIGIN_CHUNK):
            stmt = (
                select(
                    States.metadata_id,
                    States.last_updated_ts,
                    States.context_user_id_bin.is_not(None),
                    States.context_parent_id_bin.is_not(None),
                    States.context_id_bin,
                )
                .where(States.metadata_id.in_(metadata_ids[offset : offset + _ORIGIN_CHUNK]))
                .where(States.last_updated_ts > start_ts)
                .where(States.last_updated_ts < end_ts)
                # A row whose last_changed differs from its last_updated is an
                # attribute-only update, not a change of state.
                .where(
                    States.last_changed_ts.is_(None)
                    | (States.last_changed_ts == States.last_updated_ts)
                )
            )
            for metadata_id, updated_ts, has_user, has_parent, context_id in session.execute(stmt):
                if updated_ts is None:
                    continue
                origins.add(
                    entity_by_metadata_id[metadata_id],
                    updated_ts,
                    has_user=bool(has_user),
                    has_parent=bool(has_parent),
                    context_id=context_id,
                )
    return origins


def _read_automation_contexts(hass: HomeAssistant, start: datetime, end: datetime) -> set[bytes]:
    """Context ids of the automation and script runs recorded around the window.

    An automation triggered by the clock or the sun starts a context with no
    parent, so the state change alone looks like a wall switch. The recorded
    `automation_triggered` / `script_started` event carries the same context id
    — that is how Home Assistant's own logbook ties the two together (spec
    §17.2). Recorder internals again: the caller treats any failure as "no runs
    known", which is what this integration did before.
    """
    from homeassistant.components.recorder.db_schema import Events, EventTypes
    from homeassistant.components.recorder.util import session_scope
    from sqlalchemy import select

    stmt = (
        select(Events.context_id_bin)
        .join(EventTypes, Events.event_type_id == EventTypes.event_type_id)
        .where(EventTypes.event_type.in_(_RUN_EVENT_TYPES))
        .where(Events.time_fired_ts > (start - _RUN_LOOKBEHIND).timestamp())
        .where(Events.time_fired_ts < end.timestamp())
        .where(Events.context_id_bin.is_not(None))
    )
    with session_scope(hass=hass, read_only=True) as session:
        return {context_id for (context_id,) in session.execute(stmt)}


def _read_history(
    hass: HomeAssistant,
    start: datetime,
    end: datetime,
    history_ids: list[str],
    origin_ids: list[str],
) -> tuple[dict, ChangeOrigins | None]:
    """One trip to the recorder executor: the history, then the change origins."""
    history = get_significant_states(hass, start, end, history_ids)
    try:
        origins = _read_change_origins(hass, start, end, origin_ids)
    except Exception:  # a recorder schema this code does not know
        _LOGGER.warning(
            "could not read state-change origins from the recorder; on-events "
            "are uploaded without the manual flag",
            exc_info=_LOGGER.isEnabledFor(logging.DEBUG),
        )
        origins = None
    if origins is not None:
        try:
            origins.mark_automated(_read_automation_contexts(hass, start, end))
        except Exception:  # the events tables are not what this code expects
            _LOGGER.warning(
                "could not read automation runs from the recorder; what a time- "
                "or sun-triggered automation did is uploaded as manual",
                exc_info=_LOGGER.isEnabledFor(logging.DEBUG),
            )
    return history, origins


def _energy_sensor_ids(hass: HomeAssistant) -> dict[str, float]:
    """Map kWh-capable energy sensor entity_id → unit scale factor (→ kWh)."""
    out: dict[str, float] = {}
    for state in hass.states.async_all("sensor"):
        unit = state.attributes.get("unit_of_measurement")
        if unit in _ENERGY_UNITS:
            out[state.entity_id] = _ENERGY_UNITS[unit]
    return out


def _device_energy_map(
    hass: HomeAssistant, controllable_ids: list[str], energy_scale: dict[str, float]
) -> dict[str, list[str]]:
    """Map each controllable entity → energy sensors sharing its device."""
    registry = er.async_get(hass)
    energy_by_device: dict[str, list[str]] = {}
    for sensor_id in energy_scale:
        entry = registry.async_get(sensor_id)
        if entry and entry.device_id:
            energy_by_device.setdefault(entry.device_id, []).append(sensor_id)
    out: dict[str, list[str]] = {}
    for entity_id in controllable_ids:
        entry = registry.async_get(entity_id)
        if entry and entry.device_id and entry.device_id in energy_by_device:
            out[entity_id] = energy_by_device[entry.device_id]
    return out


def _total_kwh(states: list[State], scale: float) -> float:
    """Sum positive deltas of a cumulative meter (resets count as 0)."""
    total = 0.0
    prev: float | None = None
    for st in states:
        try:
            value = float(st.state)
        except (TypeError, ValueError):
            continue
        if prev is not None and value >= prev:
            total += value - prev
        prev = value
    return total * scale


def _collect_energy(
    history: dict,
    energy_map: dict[str, list[str]],
    energy_scale: dict[str, float],
) -> dict[str, float]:
    per_entity: dict[str, float] = {}
    for entity_id, sensor_ids in energy_map.items():
        total = sum(
            _total_kwh(history.get(sid, []), energy_scale[sid]) for sid in sensor_ids
        )
        if total > 0:
            per_entity[entity_id] = total
    return per_entity


def _apply_context(
    windows: list[EntityWindow],
    occupancy: OccupancyTimeline,
    energy_by_entity: dict[str, float],
) -> None:
    """Tag on-events with `away` and windows with `energy_kwh` (in place)."""
    for w in windows:
        if (kwh := energy_by_entity.get(w.entity_id)) is not None:
            w.energy_kwh = kwh
        for ev in w.on_events:
            ev.away = occupancy.is_away(
                ev.start, ev.start + timedelta(seconds=ev.duration_s)
            )


async def collect_windows(
    hass: HomeAssistant,
    lookback: timedelta,
    excluded_persons: frozenset[str] = frozenset(),
) -> CollectionResult:
    end = dt_util.utcnow()
    start = end - lookback

    # Loop-side HA lookups (state machine + entity registry).
    entity_ids = _entities_in_domains(hass, ANALYZED_DOMAINS)
    if not entity_ids:
        return CollectionResult([], start, end, False)
    area_map = _area_map(hass, entity_ids)
    person_ids = tracked_person_ids(person_snapshots(hass), excluded_persons)
    energy_scale = _energy_sensor_ids(hass)
    energy_map = _device_energy_map(hass, entity_ids, energy_scale)

    history_ids = sorted(
        set(entity_ids)
        | set(person_ids)
        | {sid for ids in energy_map.values() for sid in ids}
    )

    # Single batched recorder read on the recorder executor.
    history, origins = await get_instance(hass).async_add_executor_job(
        _read_history, hass, start, end, history_ids, entity_ids
    )

    # Pure processing back on the loop.
    spans: list[StateSpan] = []
    for entity_id in entity_ids:
        spans.extend(_states_to_spans(entity_id, history.get(entity_id, []), end, origins))
    windows = build_windows(spans, area_map)

    occupancy = _build_occupancy(history, person_ids, end)
    energy_by_entity = _collect_energy(history, energy_map, energy_scale)
    _apply_context(windows, occupancy, energy_by_entity)
    return CollectionResult(windows, start, end, occupancy.has_data)
