"""What the home already does by itself — LARIS_SITUATIONS_SPEC.md §17.3 (HA-free).

The cloud once offered a customer the automation they already had. So the
inventory now says which automations the home runs — reduced to the little that
question needs: what starts each one and which service it calls on which
entity. Nothing a person typed travels (no alias, no description, no automation
entity id), no template's text, and no entity the inventory does not name.

The input is an automation's config as Home Assistant holds it — either as the
customer wrote it (`trigger:` / `triggers:`, `service:` / `action:`, one item or
a list) or validated (a `timedelta` offset, a `time`, template objects). What
this code cannot read is left out; an unread *action* also sets `partial`, which
tells the cloud "this automation does more than is listed". A reduced trigger
never does.

The home is asked through `Home`: the caller resolves areas, devices and labels,
and looks up the scripts and scenes an automation calls (expanded one level).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import time, timedelta
from typing import Any

from .inventory import INVENTORY_DOMAINS, canonical_json

MAX_AUTOMATIONS = 200
# Bounds of the contract's fields: a value beyond them is left out here, so one
# odd automation can never cost the home its whole inventory upload.
MAX_TRIGGERS = 100
MAX_ACTIONS = 500
MAX_PLATFORM_LENGTH = 64
MAX_SERVICE_LENGTH = 128
MAX_TEXT_LENGTH = 255

# Every key a trigger may carry on the wire. The cloud refuses others.
TRIGGER_KEYS = frozenset(
    {"platform", "event", "offset", "at", "entity_id", "to", "from", "above", "below"}
)

_SUN_EVENTS = frozenset({"sunrise", "sunset"})
_TARGET_KEYS = ("entity_id", "device_id", "area_id", "floor_id", "label_id")
_INDIRECT_KEYS = _TARGET_KEYS[1:]
# Domains `homeassistant.turn_on` and friends reach nothing in.
_READ_ONLY_DOMAINS = frozenset({"sensor", "binary_sensor", "weather"})
# Home Assistant's own entity domains the inventory does not list: a service of
# one of them reaches entities of its own kind only — never one named here.
_OTHER_ENTITY_DOMAINS = frozenset(
    {
        "alarm_control_panel",
        "automation",
        "button",
        "camera",
        "counter",
        "date",
        "datetime",
        "group",
        "input_boolean",
        "input_button",
        "input_datetime",
        "input_number",
        "input_select",
        "input_text",
        "lawn_mower",
        "notify",
        "number",
        "remote",
        "select",
        "siren",
        "text",
        "time",
        "timer",
        "update",
    }
)
# Steps that call no service.
_PASSIVE_STEPS = (
    "delay",
    "wait_template",
    "condition",
    "and",
    "or",
    "not",
    "event",
)
_PASSIVE_STEPS_LATE = ("wait_for_trigger", "variables")
_MAX_DEPTH = 20
_LITERAL_TIME = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_PERIOD = re.compile(r"^([+-])?(\d{1,3}):(\d{1,2})(?::(\d{1,2})(?:\.\d+)?)?$")

# What a device action (the UI's "Device" step) calls, where that is one service
# on the entity it names. Home Assistant's own tables, cover and lock.
_DEVICE_ACTIONS = {
    ("cover", "open"): "cover.open_cover",
    ("cover", "close"): "cover.close_cover",
    ("cover", "stop"): "cover.stop_cover",
    ("cover", "open_tilt"): "cover.open_cover_tilt",
    ("cover", "close_tilt"): "cover.close_cover_tilt",
    ("cover", "set_position"): "cover.set_cover_position",
    ("cover", "set_tilt_position"): "cover.set_cover_tilt_position",
    ("lock", "lock"): "lock.lock",
    ("lock", "unlock"): "lock.unlock",
    ("lock", "open"): "lock.open",
}
_TOGGLE_TYPES = frozenset({"turn_on", "turn_off", "toggle"})

# What a scene does to an entity it lists, by the state it asks for.
_SCENE_STATES = {
    "cover": {"open": "cover.open_cover", "closed": "cover.close_cover"},
    "valve": {"open": "valve.open_valve", "closed": "valve.close_valve"},
    "lock": {"locked": "lock.lock", "unlocked": "lock.unlock"},
}


def _explicit_only(
    target: Mapping[str, list[str]],
) -> tuple[Collection[str], Collection[str]] | None:
    """The default resolver: it knows entity ids, and nothing about areas."""
    if any(target.get(key) for key in _INDIRECT_KEYS):
        return None
    return target.get("entity_id", ()), ()


def _nothing(_ref: str) -> None:
    return None


@dataclass(frozen=True)
class Home:
    """What the reducer may ask about the home. Any lookup may answer "unknown".

    `entities` — the entity ids of this inventory; no other entity is named.
    `resolve_target` — {"entity_id": [...], "area_id": [...], …} → (entities
        named outright, entities reached through an area / device / floor /
        label), or None when it cannot tell.
    `script_sequence` — a script entity's sequence, or None.
    `scene_states` — a scene entity's {entity_id: state}, or None.
    `registry_entity_id` — a device action's entity reference → entity id.
    """

    entities: frozenset[str]
    resolve_target: Callable[
        [Mapping[str, list[str]]], tuple[Collection[str], Collection[str]] | None
    ] = _explicit_only
    script_sequence: Callable[[str], Any] = _nothing
    scene_states: Callable[[str], Mapping[str, Any] | None] = _nothing
    registry_entity_id: Callable[[str], str | None] = _nothing


# ── small readers ────────────────────────────────────────────────────────────
def _is_literal(value: Any) -> bool:
    """A plain string that is not a template."""
    return isinstance(value, str) and "{{" not in value and "{%" not in value and "{#" not in value


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _domain(entity_id: str) -> str:
    return entity_id.partition(".")[0]


def _ids(value: Any) -> tuple[list[str], bool]:
    """Ids out of a string ("a, b"), a list or nothing → (ids, all of it was read)."""
    ids: list[str] = []
    whole = True
    for item in _as_list(value):
        if not _is_literal(item):
            whole = False
            continue
        ids.extend(part.strip().lower() for part in item.split(",") if part.strip())
    return ids, whole


def _offset(value: Any) -> str | None:
    """A sun trigger's offset as "[-]HH:MM:SS"; None when there is none."""
    seconds: float
    if isinstance(value, timedelta):
        seconds = value.total_seconds()
    elif isinstance(value, bool):
        return None
    elif isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        match = _PERIOD.match(value.strip())
        if match is None:
            return None
        sign, hours, minutes, secs = match.groups()
        seconds = int(hours) * 3600 + int(minutes) * 60 + int(secs or 0)
        if sign == "-":
            seconds = -seconds
    elif isinstance(value, Mapping):
        try:
            seconds = timedelta(
                **{
                    key: float(value[key])
                    for key in ("days", "hours", "minutes", "seconds", "milliseconds")
                    if key in value
                }
            ).total_seconds()
        except (TypeError, ValueError):
            return None
    else:
        return None
    if not math.isfinite(seconds) or int(seconds) == 0:
        return None
    whole = abs(int(seconds))
    sign = "-" if seconds < 0 else ""
    return f"{sign}{whole // 3600:02d}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def _literal_time(value: Any) -> str | None:
    """ "07:30" / "07:30:00" / a `time` → "07:30:00"; an entity or a template → None."""
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    if not isinstance(value, str):
        return None
    match = _LITERAL_TIME.match(value.strip())
    if match is None:
        return None
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    if hours > 23 or minutes > 59 or seconds > 59:
        return None
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _states(value: Any) -> list[str] | None:
    """`to` / `from` as a sorted list of states; None when absent or unreadable."""
    states = {
        item for item in _as_list(value) if _is_literal(item) and len(item) <= MAX_TEXT_LENGTH
    }
    return sorted(states) or None


def _number(value: Any) -> int | float | None:
    """`above` / `below` when it is a number (an entity id or a template is not)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return int(value) if float(value).is_integer() else float(value)


# ── triggers ─────────────────────────────────────────────────────────────────
def _watched(trigger: Mapping[str, Any], entities: Collection[str]) -> list[str]:
    ids, _whole = _ids(trigger.get("entity_id"))
    return sorted({entity_id for entity_id in ids if entity_id in entities})


def _reduce_trigger(trigger: Mapping[str, Any], entities: Collection[str]) -> list[dict[str, Any]]:
    platform = trigger.get("platform", trigger.get("trigger"))
    if not _is_literal(platform):
        return []
    platform = platform.strip().lower()
    if not platform or len(platform) > MAX_PLATFORM_LENGTH:
        return []
    bare: dict[str, Any] = {"platform": platform}

    if platform == "sun":
        if trigger.get("event") in _SUN_EVENTS:
            bare["event"] = trigger["event"]
        if (offset := _offset(trigger.get("offset"))) is not None:
            bare["offset"] = offset
        return [bare]

    if platform == "time":
        times = _as_list(trigger.get("at"))
        reduced = []
        for at in times:
            literal = _literal_time(at)
            # An input_datetime or a sensor: the time lives in the home.
            reduced.append(bare if literal is None else {"platform": platform, "at": literal})
        return reduced or [bare]

    if platform in ("state", "numeric_state"):
        watched = _watched(trigger, entities)
        if not watched:
            # A person, a tracker, a helper: only that such a trigger exists.
            return [bare]
        bare["entity_id"] = watched
        # With `attribute` (or a value template) the values are not the
        # entity's states: saying them would say something else.
        if "attribute" in trigger or "value_template" in trigger:
            return [bare]
        if platform == "state":
            for key in ("to", "from"):
                if (states := _states(trigger.get(key))) is not None:
                    bare[key] = states
        else:
            for key in ("above", "below"):
                if (number := _number(trigger.get(key))) is not None:
                    bare[key] = number
        return [bare]

    return [bare]


def reduce_triggers(raw: Any, entities: Collection[str]) -> list[dict[str, Any]]:
    """An automation's triggers in the wire shape: sorted, deduplicated, capped."""
    reduced: dict[str, dict[str, Any]] = {}

    def read(items: Any, depth: int) -> None:
        for item in _as_list(items):
            if not isinstance(item, Mapping) or item.get("enabled") is False:
                continue
            if "platform" not in item and "trigger" not in item and "triggers" in item:
                if depth < _MAX_DEPTH:
                    read(item["triggers"], depth + 1)  # a list of triggers in the list
                continue
            for trigger in _reduce_trigger(item, entities):
                reduced[canonical_json(trigger)] = trigger

    read(raw, 0)
    ordered = sorted(reduced.items(), key=lambda item: (item[1]["platform"], item[0]))
    return [trigger for _key, trigger in ordered][:MAX_TRIGGERS]


# ── actions ──────────────────────────────────────────────────────────────────
@dataclass
class _Found:
    """The service calls found so far: service → the inventory entities it reaches."""

    entities: frozenset[str]
    calls: dict[str, set[str]] = field(default_factory=dict)
    partial: bool = False

    def add(self, service: str, entity_ids: Iterable[str]) -> None:
        named = {entity_id for entity_id in entity_ids if entity_id in self.entities}
        if named:
            self.calls.setdefault(service, set()).update(named)


def _target_of(step: Mapping[str, Any]) -> tuple[dict[str, list[str]], bool]:
    """Where a service call points → (ids by kind, all of it was read).

    Home Assistant takes the target from `target`, from the step's own
    `entity_id`, and from the same keys inside `data`.
    """
    target: dict[str, list[str]] = {key: [] for key in _TARGET_KEYS}
    whole = True
    sources: list[Mapping[str, Any]] = [step]
    for key in ("target", "data", "data_template"):
        source = step.get(key)
        if source is None:
            continue
        if isinstance(source, Mapping):
            sources.append(source)
        else:
            whole = False  # a template where the target or the data should be
    for source in sources:
        for key in _TARGET_KEYS:
            if source is step and key != "entity_id":
                continue  # a step's own `device_id` makes it a device action
            ids, read = _ids(source.get(key))
            target[key].extend(ids)
            whole = whole and read
    return target, whole


def _scene_call(domain: str, state: Any) -> str | None:
    """The service a scene calls to bring an entity of `domain` to `state`."""
    if isinstance(state, Mapping):
        state = state.get("state")
    if isinstance(state, bool):
        state = "on" if state else "off"
    if not isinstance(state, str):
        return None
    if domain in _SCENE_STATES:
        return _SCENE_STATES[domain].get(state)
    if state in ("on", "off"):
        return f"{domain}.turn_{state}"
    if domain == "climate" and state not in ("unavailable", "unknown"):
        return "climate.set_hvac_mode"
    return None


def _apply_states(states: Any, found: _Found) -> None:
    if not isinstance(states, Mapping):
        found.partial = True
        return
    for entity_id, state in states.items():
        if not isinstance(entity_id, str) or entity_id not in found.entities:
            continue
        service = _scene_call(_domain(entity_id), state)
        if service is None:
            found.partial = True
        else:
            found.add(service, [entity_id])


def _expand(
    kind: str, entity_ids: Iterable[str], home: Home, found: _Found, *, expanded: bool, depth: int
) -> None:
    """A called script or scene, one level deep."""
    for entity_id in entity_ids:
        if expanded:
            found.partial = True  # a script that calls a script: not followed
            continue
        if kind == "scene":
            states = home.scene_states(entity_id)
            if states is None:
                found.partial = True  # e.g. a scene kept on a bridge
            else:
                _apply_states(states, found)
            continue
        sequence = home.script_sequence(entity_id)
        if sequence is None:
            found.partial = True
        else:
            _walk(sequence, home, found, expanded=True, depth=depth + 1)


def _service_call(
    step: Mapping[str, Any], home: Home, found: _Found, *, expanded: bool, depth: int
) -> None:
    service = step.get("action", step.get("service"))
    if not _is_literal(service):
        found.partial = True  # `service_template`, or a templated name
        return
    service = service.strip().lower()
    domain, _, name = service.partition(".")
    if not domain or not name or len(service) > MAX_SERVICE_LENGTH:
        found.partial = True
        return
    target, whole = _target_of(step)
    if not whole:
        found.partial = True

    if domain in ("script", "scene"):
        if domain == "script" and name not in ("turn_on", "turn_off", "toggle", "reload"):
            called = [service]  # `script.morning` is the script itself
        elif name in ("turn_on", "toggle") and (domain == "script" or name == "turn_on"):
            called = [
                entity_id for entity_id in target["entity_id"] if _domain(entity_id) == domain
            ]
            if any(target[key] for key in _INDIRECT_KEYS) or "all" in target["entity_id"]:
                found.partial = True
        elif domain == "scene" and name == "apply":
            data = step.get("data")
            _apply_states(data.get("entities") if isinstance(data, Mapping) else None, found)
            return
        else:
            return  # stopping a script, reloading: nothing is done to the home
        _expand(domain, called, home, found, expanded=expanded, depth=depth)
        return

    named = set(target["entity_id"])
    if "all" in named:
        named.discard("all")
        if domain == "homeassistant":
            found.partial = True
        else:
            found.add(service, (e for e in found.entities if _domain(e) == domain))
    named.discard("none")
    target["entity_id"] = sorted(named)
    if not any(target.values()):
        return
    resolved = home.resolve_target(target)
    if resolved is None:
        found.partial = True
        found.add(service, named)
        return
    explicit, indirect = resolved
    found.add(service, explicit)
    if not indirect:
        return
    # An area holds everything in it; a service only reaches its own kind.
    if domain == "homeassistant":
        reached = {e for e in indirect if _domain(e) not in _READ_ONLY_DOMAINS}
    else:
        reached = {e for e in indirect if _domain(e) == domain}
        if (
            not reached
            and domain not in INVENTORY_DOMAINS
            and domain not in _OTHER_ENTITY_DOMAINS
            and any(e in found.entities for e in indirect)
        ):
            # An integration's own service on an area: which of its entities
            # it reaches is that integration's business.
            found.partial = True
    found.add(service, reached)


def _device_action(step: Mapping[str, Any], home: Home, found: _Found) -> None:
    reference = step.get("entity_id")
    if reference is None:
        return  # a command to the device as a whole (a phone's notification, …)
    domain, kind = step.get("domain"), step.get("type")
    if not (_is_literal(reference) and _is_literal(domain) and _is_literal(kind)):
        found.partial = True
        return
    service = _DEVICE_ACTIONS.get((domain, kind))
    if service is None and kind in _TOGGLE_TYPES:
        service = f"{domain}.{kind}"
    entity_id = reference if "." in reference else home.registry_entity_id(reference)
    if service is None or entity_id is None:
        found.partial = True
        return
    found.add(service, [entity_id])


def _walk_step(
    step: Mapping[str, Any], home: Home, found: _Found, *, expanded: bool, depth: int
) -> None:
    """One step. The order is Home Assistant's own when a step has several keys."""

    def walk(steps: Any) -> None:
        _walk(steps, home, found, expanded=expanded, depth=depth + 1)

    if any(key in step for key in _PASSIVE_STEPS):
        return
    if "device_id" in step:
        _device_action(step, home, found)
    elif "scene" in step:
        scene = step["scene"]
        if _is_literal(scene):
            _expand("scene", [scene.strip().lower()], home, found, expanded=expanded, depth=depth)
        else:
            found.partial = True
    elif "repeat" in step:
        repeat = step["repeat"]
        if isinstance(repeat, Mapping):
            walk(repeat.get("sequence"))
        else:
            found.partial = True
    elif "choose" in step:
        for option in _as_list(step["choose"]):
            if isinstance(option, Mapping):
                walk(option.get("sequence"))
            else:
                found.partial = True
        walk(step.get("default"))
    elif any(key in step for key in _PASSIVE_STEPS_LATE):
        return
    elif "if" in step:
        walk(step.get("then"))
        walk(step.get("else"))
    elif "action" in step or "service" in step or "service_template" in step:
        _service_call(step, home, found, expanded=expanded, depth=depth)
    elif "stop" in step:
        return
    elif "parallel" in step:
        walk(_as_list(step["parallel"]))
    elif "sequence" in step:
        walk(step["sequence"])
    elif "set_conversation_response" in step:
        return
    else:
        found.partial = True  # a kind of step this code does not know


def _walk(steps: Any, home: Home, found: _Found, *, expanded: bool, depth: int) -> None:
    if steps is None:
        return
    if depth > _MAX_DEPTH:
        found.partial = True
        return
    if isinstance(steps, Mapping):
        steps = [steps]
    if not isinstance(steps, (list, tuple)):
        found.partial = True  # a template where a sequence should be
        return
    for step in steps:
        if not isinstance(step, Mapping):
            found.partial = True
        elif step.get("enabled") is not False:
            _walk_step(step, home, found, expanded=expanded, depth=depth)


def find_actions(steps: Any, home: Home) -> tuple[list[dict[str, Any]], bool]:
    """Every service call in an action tree → (actions in the wire shape, partial)."""
    found = _Found(home.entities)
    _walk(steps, home, found, expanded=False, depth=0)
    actions = [
        {"service": service, "entity_ids": sorted(entity_ids)}
        for service, entity_ids in sorted(found.calls.items())
    ]
    return actions[:MAX_ACTIONS], found.partial


# ── automations ──────────────────────────────────────────────────────────────
def reduce_automation(config: Mapping[str, Any], home: Home) -> dict[str, Any] | None:
    """One automation in the wire shape; None when nothing it does can be named."""
    actions, partial = find_actions(config.get("actions", config.get("action")), home)
    if not actions:
        return None
    return {
        "triggers": reduce_triggers(config.get("triggers", config.get("trigger")), home.entities),
        "actions": actions,
        "partial": partial,
    }


def canonical_automations(
    automations: Iterable[dict[str, Any]], limit: int = MAX_AUTOMATIONS
) -> list[dict[str, Any]]:
    """Sorted, deduplicated, capped: the same home gives the same bytes."""
    unique = {canonical_json(automation): automation for automation in automations}
    return [unique[key] for key in sorted(unique)][:limit]
