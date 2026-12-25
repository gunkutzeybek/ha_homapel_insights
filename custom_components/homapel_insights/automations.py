"""The home's automations for the inventory (HA-coupled) — LARIS_SITUATIONS_SPEC.md §17.3.

Reads every enabled automation out of Home Assistant and hands its config to the
HA-free `analysis.automations`, which reduces it to triggers + service calls on
inventory entities. This module only answers the questions that need the home:
what a target (area, device, floor, label, group) resolves to, and what a called
script or scene contains.

None of this is a public API: the automation, script and scene integrations are
reached through `hass.data`, an automation's config through `raw_config` (what
Home Assistant's own config websocket serves) and — for one built from a
blueprint, whose raw config only names the blueprint — through what the entity
runs. So the same wall as the recorder reads: one automation that cannot be read
is left out, and when the list as a whole cannot be read the inventory goes out
without the field ("the edge does not say"), never with a wrong one.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from typing import Any

from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .analysis.automations import Home, canonical_automations, reduce_automation

_LOGGER = logging.getLogger(__name__)

# The `hass.data` keys of the integrations that hold the configs.
_AUTOMATION = "automation"
_SCRIPT = "script"
_SCENE_PLATFORM = "homeassistant_scene"

# Fired by the automation integration after it has (re)loaded its configs —
# also when a single automation is saved in the UI.
EVENT_AUTOMATION_RELOADED = "automation_reloaded"


def _automation_config(entity: Any) -> Mapping[str, Any] | None:
    """What one automation is made of: its triggers and its action tree."""
    raw = getattr(entity, "raw_config", None)
    if isinstance(raw, Mapping) and "use_blueprint" not in raw:
        return raw
    # Built from a blueprint (or no raw config kept): read what the entity runs.
    triggers = getattr(entity, "_trigger_config", None)
    sequence = getattr(getattr(entity, "action_script", None), "sequence", None)
    if sequence is None:
        return None
    return {"triggers": triggers or [], "actions": sequence}


def _target_resolver(hass: HomeAssistant):  # noqa: ANN202
    """Areas, devices, floors, labels and groups → entities, the way a service call does."""
    try:
        from homeassistant.helpers import target as target_helper
    except ImportError:  # a Home Assistant older than the helper
        target_helper = None

    def resolve(
        target: Mapping[str, list[str]],
    ) -> tuple[Collection[str], Collection[str]] | None:
        indirect = any(ids for key, ids in target.items() if key != "entity_id")
        if target_helper is None:
            return None if indirect else (target.get("entity_id", ()), ())
        selected = target_helper.async_extract_referenced_entity_ids(
            hass, target_helper.TargetSelection(dict(target)), expand_group=True
        )
        return selected.referenced, selected.indirectly_referenced

    return resolve


def _script_sequence(hass: HomeAssistant, entity_id: str) -> Any:
    component = hass.data.get(_SCRIPT)
    entity = component.get_entity(entity_id) if component is not None else None
    if entity is None:
        return None
    raw = getattr(entity, "raw_config", None)
    if isinstance(raw, Mapping) and "sequence" in raw:
        return raw["sequence"]
    return getattr(getattr(entity, "script", None), "sequence", None)


def _scene_states(hass: HomeAssistant, entity_id: str) -> Mapping[str, Any] | None:
    """{entity_id: state} of a scene Home Assistant itself holds; None for any other."""
    platform = hass.data.get(_SCENE_PLATFORM)
    entity = platform.entities.get(entity_id) if platform is not None else None
    states = getattr(getattr(entity, "scene_config", None), "states", None)
    if not isinstance(states, Mapping):
        return None
    return {target: getattr(state, "state", state) for target, state in states.items()}


def read_automations(hass: HomeAssistant, entities: frozenset[str]) -> list[dict[str, Any]] | None:
    """The enabled automations in the A1 shape; None when they cannot be read.

    `entities` are the entity ids of the inventory being built: nothing else is
    named. `[]` is a statement — this home has none.
    """
    component = hass.data.get(_AUTOMATION)
    if component is None:
        return []  # the automation integration is not set up: there are none
    try:
        automation_entities = list(component.entities)
        registry = er.async_get(hass)
        home = Home(
            entities=entities,
            resolve_target=_target_resolver(hass),
            script_sequence=lambda entity_id: _script_sequence(hass, entity_id),
            scene_states=lambda entity_id: _scene_states(hass, entity_id),
            registry_entity_id=lambda reference: er.async_resolve_entity_id(registry, reference),
        )
    except Exception:  # not the layout this code knows
        _LOGGER.warning(
            "could not read the home's automations; the inventory goes out without them",
            exc_info=_LOGGER.isEnabledFor(logging.DEBUG),
        )
        return None

    reduced: list[dict[str, Any]] = []
    for entity in automation_entities:
        try:
            state = hass.states.get(entity.entity_id)
            if state is None or state.state != STATE_ON:
                continue  # switched off, or its config did not load
            config = _automation_config(entity)
            automation = reduce_automation(config, home) if config is not None else None
        except Exception:  # one odd automation must not cost the others
            _LOGGER.debug("an automation could not be read and is left out", exc_info=True)
            continue
        if automation is not None:
            reduced.append(automation)
    return canonical_automations(reduced)
