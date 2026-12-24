"""Safe actions (HA-free) — LARIS_SITUATIONS_SPEC.md §6.

What a situation may do in this home is decided here, in code, on the edge —
never by a model and never by trusting the cloud. The executor runs this check
before every execution; the watcher runs it when it arms a situation, so a bad
one is reported instead of waiting for somebody to say Yes.

An action is a list of service calls on explicit `entity_id` targets. Each call
falls into one class:

* `safe`     — switches something off, closes or locks it. Allowed in `ask` and
               in `act`.
* `ask_only` — switches something on or changes a setting. Only ever runs on a
               person's Yes.
* `never`    — everything else: refused, with a reason.

The action's class is its worst call.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

CLASS_SAFE = "safe"
CLASS_ASK_ONLY = "ask_only"
CLASS_NEVER = "never"

_HVAC_MODE = "hvac_mode"
_HVAC_OFF = "off"

# service → the data keys it may carry. Anything else in `data` is refused: a
# "turn off" has nothing to configure.
SAFE_SERVICES: Mapping[str, frozenset[str]] = {
    "light.turn_off": frozenset({"transition"}),
    "switch.turn_off": frozenset(),
    "fan.turn_off": frozenset(),
    "climate.turn_off": frozenset(),
    "climate.set_hvac_mode": frozenset({_HVAC_MODE}),  # `off` only, see below
    "media_player.turn_off": frozenset(),
    "media_player.media_pause": frozenset(),
    "media_player.media_stop": frozenset(),
    "humidifier.turn_off": frozenset(),
    "water_heater.turn_off": frozenset(),
    "cover.close_cover": frozenset(),
    "valve.close_valve": frozenset(),
    "lock.lock": frozenset(),
    "vacuum.return_to_base": frozenset(),
}

# Runs only on a Yes. These take settings (brightness, a temperature…), so
# their data is open — except for anything that would widen the target.
ASK_ONLY_SERVICES = frozenset(
    {
        "light.turn_on",
        "switch.turn_on",
        "fan.turn_on",
        "climate.turn_on",
        "climate.set_temperature",
        "climate.set_hvac_mode",  # any mode but `off`
        "cover.open_cover",
    }
)

# Opening one of these lets somebody into the home: never, in any mode.
COVER_CLASSES_NEVER_OPENED = frozenset({"garage", "door", "gate"})

# Keys that select what a service acts on. Only `target.entity_id` may do that.
_TARGETING_KEYS = frozenset({"entity_id", "area_id", "device_id", "floor_id", "label_id"})
_STEP_KEYS = frozenset({"service", "action", "target", "data"})

_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_TEMPLATE_MARKERS = ("{{", "{%", "{#")

# Worst class wins.
_RANK = {CLASS_SAFE: 0, CLASS_ASK_ONLY: 1, CLASS_NEVER: 2}


def contains_template(value: Any) -> bool:
    """True when a template hides anywhere in `value` (keys included)."""
    if isinstance(value, str):
        return any(marker in value for marker in _TEMPLATE_MARKERS)
    if isinstance(value, Mapping):
        return any(contains_template(k) or contains_template(v) for k, v in value.items())
    if isinstance(value, list | tuple | set | frozenset):
        return any(contains_template(item) for item in value)
    return False


def is_entity_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ENTITY_ID.match(value))


@dataclass(frozen=True)
class ServiceCall:
    """One vetted service call, ready for `hass.services.async_call`."""

    domain: str
    service: str
    entity_ids: tuple[str, ...]
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"{self.domain}.{self.service}"


@dataclass(frozen=True)
class ActionCheck:
    """Verdict on a whole action."""

    action_class: str
    reason: str | None = None
    calls: tuple[ServiceCall, ...] = ()

    @property
    def refused(self) -> bool:
        return self.action_class == CLASS_NEVER

    def allowed_in(self, mode: str) -> bool:
        """May this action run in `mode`? (`act` = without anybody saying Yes.)"""
        if self.refused:
            return False
        return self.action_class == CLASS_SAFE or mode != "act"


def _refuse(reason: str) -> ActionCheck:
    return ActionCheck(CLASS_NEVER, reason)


def _target_entity_ids(target: Any) -> tuple[str, ...] | str:
    """The explicit entity ids of a `target`, or the reason it is not acceptable."""
    if not isinstance(target, Mapping) or set(target) != {"entity_id"}:
        return "target must be an explicit entity_id (no area, device, label or floor)"
    raw = target["entity_id"]
    ids = [raw] if isinstance(raw, str) else raw
    if not isinstance(ids, list) or not ids:
        return "target.entity_id must name at least one entity"
    for entity_id in ids:
        if not is_entity_id(entity_id):
            return f"target {entity_id!r} is not an explicit entity id"
    return tuple(dict.fromkeys(ids))


def _classify_step(
    step: Any, device_class_of: Callable[[str], str | None]
) -> tuple[str, str | None, ServiceCall | None]:
    if not isinstance(step, Mapping):
        return CLASS_NEVER, "an action step must be a service call", None
    if unknown := set(step) - _STEP_KEYS:
        return CLASS_NEVER, f"unsupported action step keys: {sorted(unknown)}", None
    if contains_template(step):
        return CLASS_NEVER, "templates are not allowed in an action", None

    name = step.get("service", step.get("action"))
    if not isinstance(name, str) or name.count(".") != 1:
        return CLASS_NEVER, "an action step needs a `service` such as light.turn_off", None
    domain, service = name.split(".")

    entity_ids = _target_entity_ids(step.get("target"))
    if isinstance(entity_ids, str):
        return CLASS_NEVER, f"{name}: {entity_ids}", None
    for entity_id in entity_ids:
        if entity_id.split(".", 1)[0] != domain:
            return CLASS_NEVER, f"{name} cannot target {entity_id}", None

    data = step.get("data") or {}
    if not isinstance(data, Mapping):
        return CLASS_NEVER, f"{name}: data must be a mapping", None
    if widened := set(data) & _TARGETING_KEYS:
        return CLASS_NEVER, f"{name}: data may not carry {sorted(widened)}", None

    call = ServiceCall(domain, service, entity_ids, dict(data))

    if name == "climate.set_hvac_mode":
        if set(data) != {_HVAC_MODE} or not isinstance(data[_HVAC_MODE], str):
            return CLASS_NEVER, f"{name} needs exactly one hvac_mode", None
        return (CLASS_SAFE if data[_HVAC_MODE] == _HVAC_OFF else CLASS_ASK_ONLY), None, call

    if name in SAFE_SERVICES:
        if extra := set(data) - SAFE_SERVICES[name]:
            return CLASS_NEVER, f"{name}: unexpected data {sorted(extra)}", None
        return CLASS_SAFE, None, call

    if name in ASK_ONLY_SERVICES:
        if name == "cover.open_cover":
            for entity_id in entity_ids:
                if device_class_of(entity_id) in COVER_CLASSES_NEVER_OPENED:
                    return CLASS_NEVER, f"{entity_id} is a door, garage door or gate", None
        return CLASS_ASK_ONLY, None, call

    return CLASS_NEVER, f"{name} is not an allowed action", None


def check_action(
    action: Any, device_class_of: Callable[[str], str | None] | None = None
) -> ActionCheck:
    """Classify a situation's `action` ({"sequence": [service calls]}).

    `device_class_of` answers "what kind of cover is this?"; without it every
    cover is taken at face value, so pass it whenever the entities are known.
    """
    lookup = device_class_of or (lambda _entity_id: None)
    if not isinstance(action, Mapping) or set(action) != {"sequence"}:
        return _refuse("action must be {'sequence': [...]}")
    sequence = action["sequence"]
    if not isinstance(sequence, list) or not sequence:
        return _refuse("action.sequence must hold at least one service call")

    worst = CLASS_SAFE
    calls: list[ServiceCall] = []
    for step in sequence:
        step_class, reason, call = _classify_step(step, lookup)
        if call is None:
            return _refuse(reason or "action step refused")
        calls.append(call)
        if _RANK[step_class] > _RANK[worst]:
            worst = step_class
    return ActionCheck(worst, None, tuple(calls))
