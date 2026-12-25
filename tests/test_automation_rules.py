"""What the home already does by itself (HA-free) — LARIS_SITUATIONS_SPEC.md §17.3.

An automation's config → triggers + service calls on inventory entities:
what is named, what is left out, what makes it `partial`, and the canonical
order. `tests/test_inventory.py` covers reading real automations out of a Home
Assistant.
"""

from collections.abc import Mapping
from datetime import time, timedelta
from typing import Any

import pytest
from analysis.automations import (
    MAX_AUTOMATIONS,
    MAX_TRIGGERS,
    TRIGGER_KEYS,
    Home,
    canonical_automations,
    find_actions,
    reduce_automation,
    reduce_triggers,
)
from analysis.inventory import canonical_json

KITCHEN = "cover.mutfakpanjur_cover_1"
LIVING = "cover.salonpanjur_cover_1"
TERRACE = "cover.salonteraspanjur_cover_1"
ENTITIES = frozenset(
    {
        KITCHEN,
        LIVING,
        TERRACE,
        "light.salon",
        "light.mutfak",
        "switch.kombi",
        "climate.salon",
        "lock.kapi",
        "media_player.tv",
        "binary_sensor.kapi",
        "sensor.salon_sicaklik",
    }
)
# Where things are — including things the inventory does not name.
AREAS = {
    "salon": {
        LIVING,
        TERRACE,
        "light.salon",
        "climate.salon",
        "sensor.salon_sicaklik",
        "fan.gizli",
    },
    "mutfak": {KITCHEN, "light.mutfak", "input_boolean.misafir"},
}
DEVICES = {"kombi": {"switch.kombi", "sensor.kombi_guc"}}
LABELS = {"gece": {"light.salon", "lock.kapi"}}
FLOORS = {"zemin": {"salon", "mutfak"}}
GROUPS = {"group.isiklar": {"light.salon", "light.mutfak"}}
REGISTRY = {"0123456789abcdef0123456789abcdef": "light.salon"}


def _resolve(target: Mapping[str, list[str]]) -> tuple[set[str], set[str]]:
    explicit: set[str] = set()
    for entity_id in target["entity_id"]:
        explicit |= GROUPS.get(entity_id, {entity_id})
    areas = set(target["area_id"])
    for floor in target["floor_id"]:
        areas |= FLOORS.get(floor, set())
    indirect: set[str] = set()
    for area in areas:
        indirect |= AREAS.get(area, set())
    for device in target["device_id"]:
        indirect |= DEVICES.get(device, set())
    for label in target["label_id"]:
        indirect |= LABELS.get(label, set())
    return explicit, indirect


def _home(scripts: dict | None = None, scenes: dict | None = None) -> Home:
    return Home(
        entities=ENTITIES,
        resolve_target=_resolve,
        script_sequence=(scripts or {}).get,
        scene_states=(scenes or {}).get,
        registry_entity_id=REGISTRY.get,
    )


def _actions(steps: Any, **lookups: Any) -> tuple[dict[str, list[str]], bool]:
    """{service: entity ids} and `partial` of an action tree."""
    actions, partial = find_actions(steps, _home(**lookups))
    return {action["service"]: action["entity_ids"] for action in actions}, partial


def _call(service: str, *entity_ids: str, **more: Any) -> dict[str, Any]:
    return {"action": service, "target": {"entity_id": list(entity_ids)}, **more}


# ── the automation this was built for ────────────────────────────────────────
# As Home Assistant's editor wrote it in the owner's home.
SUNRISE = {
    "id": "1734250000000",
    "alias": "Güneş Doğunca Panjurları Aç",
    "description": "Sabah panjurlar açılsın",
    "triggers": [{"trigger": "sun", "event": "sunrise", "offset": "00:30:00"}],
    "conditions": [],
    "actions": [
        {
            "action": "cover.open_cover",
            "metadata": {},
            "data": {},
            "target": {"entity_id": [TERRACE, KITCHEN, LIVING]},
        }
    ],
    "mode": "single",
}
SUNRISE_ON_THE_WIRE = {
    "triggers": [{"platform": "sun", "event": "sunrise", "offset": "00:30:00"}],
    "actions": [{"service": "cover.open_cover", "entity_ids": [KITCHEN, LIVING, TERRACE]}],
    "partial": False,
}


def test_the_sunrise_automation_is_reduced_to_its_trigger_and_its_service_call() -> None:
    assert reduce_automation(SUNRISE, _home()) == SUNRISE_ON_THE_WIRE


def test_nothing_a_person_typed_travels() -> None:
    serialised = canonical_json(reduce_automation(SUNRISE, _home()))

    for typed in ("Güneş", "Panjurları", "Sabah", "1734250000000", "alias", "description"):
        assert typed not in serialised


def test_the_older_spelling_gives_the_same_bytes() -> None:
    older = {
        "alias": "sunrise",
        "trigger": {"platform": "sun", "event": "sunrise", "offset": "0:30"},
        "action": {"service": "cover.open_cover", "entity_id": f"{LIVING}, {KITCHEN},{TERRACE}"},
    }
    validated = {
        "triggers": [{"platform": "sun", "event": "sunrise", "offset": timedelta(minutes=30)}],
        "actions": [
            {"action": "cover.open_cover", "target": {"entity_id": [KITCHEN, LIVING, TERRACE]}}
        ],
    }

    assert canonical_json(reduce_automation(older, _home())) == canonical_json(SUNRISE_ON_THE_WIRE)
    assert reduce_automation(validated, _home()) == SUNRISE_ON_THE_WIRE


# ── triggers ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("trigger", "expected"),
    [
        # sun: the event and the offset
        ({"platform": "sun", "event": "sunset"}, [{"platform": "sun", "event": "sunset"}]),
        (
            {"platform": "sun", "event": "sunset", "offset": "-01:15:00"},
            [{"platform": "sun", "event": "sunset", "offset": "-01:15:00"}],
        ),
        (
            {"platform": "sun", "event": "sunrise", "offset": "+2:00"},
            [{"platform": "sun", "event": "sunrise", "offset": "02:00:00"}],
        ),
        (
            {"platform": "sun", "event": "sunrise", "offset": -90},
            [{"platform": "sun", "event": "sunrise", "offset": "-00:01:30"}],
        ),
        (
            {"platform": "sun", "event": "sunrise", "offset": {"hours": 1, "minutes": 5}},
            [{"platform": "sun", "event": "sunrise", "offset": "01:05:00"}],
        ),
        # no offset is no field — however it was written
        (
            {"platform": "sun", "event": "sunrise", "offset": 0},
            [{"platform": "sun", "event": "sunrise"}],
        ),
        (
            {"platform": "sun", "event": "sunrise", "offset": "{{ states('input_number.x') }}"},
            [{"platform": "sun", "event": "sunrise"}],
        ),
        # time: only a literal time
        ({"platform": "time", "at": "7:30"}, [{"platform": "time", "at": "07:30:00"}]),
        ({"platform": "time", "at": "22:15:10"}, [{"platform": "time", "at": "22:15:10"}]),
        ({"platform": "time", "at": time(6, 45)}, [{"platform": "time", "at": "06:45:00"}]),
        ({"platform": "time", "at": "input_datetime.alarm"}, [{"platform": "time"}]),
        ({"platform": "time", "at": "{{ now() }}"}, [{"platform": "time"}]),
        (
            {"platform": "time", "at": {"entity_id": "sensor.x", "offset": "-0:10"}},
            [{"platform": "time"}],
        ),
        ({"platform": "time", "at": "25:00"}, [{"platform": "time"}]),
        ({"platform": "time"}, [{"platform": "time"}]),
        # several times: one trigger each
        (
            {"platform": "time", "at": ["22:00", "07:00:00", "sensor.wake"]},
            [
                {"platform": "time", "at": "07:00:00"},
                {"platform": "time", "at": "22:00:00"},
                {"platform": "time"},
            ],
        ),
        # state: the entity, to, from — always lists
        (
            {"platform": "state", "entity_id": "binary_sensor.kapi", "to": "on", "from": "off"},
            [
                {
                    "platform": "state",
                    "entity_id": ["binary_sensor.kapi"],
                    "to": ["on"],
                    "from": ["off"],
                }
            ],
        ),
        (
            {"platform": "state", "entity_id": ["light.salon", KITCHEN], "to": ["open", "on"]},
            [{"platform": "state", "entity_id": [KITCHEN, "light.salon"], "to": ["on", "open"]}],
        ),
        (
            {"platform": "state", "entity_id": "light.salon", "to": None},
            [{"platform": "state", "entity_id": ["light.salon"]}],
        ),
        # an entity outside the inventory is not named; with none left, the platform alone
        (
            {"platform": "state", "entity_id": ["person.ayse", "light.salon"], "to": "on"},
            [{"platform": "state", "entity_id": ["light.salon"], "to": ["on"]}],
        ),
        ({"platform": "state", "entity_id": "person.ayse", "to": "home"}, [{"platform": "state"}]),
        (
            {"platform": "state", "entity_id": "input_boolean.misafir", "from": "off"},
            [{"platform": "state"}],
        ),
        # with `attribute`, `to` is not a state of the entity
        (
            {
                "platform": "state",
                "entity_id": "climate.salon",
                "attribute": "hvac_action",
                "to": "heating",
            },
            [{"platform": "state", "entity_id": ["climate.salon"]}],
        ),
        # numeric_state: numbers only
        (
            {
                "platform": "numeric_state",
                "entity_id": "sensor.salon_sicaklik",
                "above": 26,
                "below": "30.5",
            },
            [
                {
                    "platform": "numeric_state",
                    "entity_id": ["sensor.salon_sicaklik"],
                    "above": 26,
                    "below": 30.5,
                }
            ],
        ),
        (
            {
                "platform": "numeric_state",
                "entity_id": "sensor.salon_sicaklik",
                "above": "input_number.esik",
            },
            [{"platform": "numeric_state", "entity_id": ["sensor.salon_sicaklik"]}],
        ),
        (
            {
                "platform": "numeric_state",
                "entity_id": "sensor.salon_sicaklik",
                "value_template": "{{ state.attributes.x }}",
                "below": 3,
            },
            [{"platform": "numeric_state", "entity_id": ["sensor.salon_sicaklik"]}],
        ),
        (
            {"platform": "numeric_state", "entity_id": "sensor.telefon_pil", "below": 20},
            [{"platform": "numeric_state"}],
        ),
        # every other platform: that it exists
        (
            {"platform": "template", "value_template": "{{ is_state('person.ayse', 'home') }}"},
            [{"platform": "template"}],
        ),
        (
            {"platform": "zone", "entity_id": "person.ayse", "zone": "zone.home", "event": "enter"},
            [{"platform": "zone"}],
        ),
        ({"platform": "mqtt", "topic": "ev/kapi"}, [{"platform": "mqtt"}]),
        ({"platform": "webhook", "webhook_id": "gizli-kanca"}, [{"platform": "webhook"}]),
        ({"platform": "time_pattern", "minutes": "/5"}, [{"platform": "time_pattern"}]),
        (
            {
                "platform": "device",
                "device_id": "abc",
                "domain": "zha",
                "type": "remote_button_short_press",
            },
            [{"platform": "device"}],
        ),
        # today's spelling
        ({"trigger": "homeassistant", "event": "start"}, [{"platform": "homeassistant"}]),
        # switched off, or nothing this code can read
        ({"platform": "sun", "event": "sunset", "enabled": False}, []),
        ({"platform": "{{ x }}"}, []),
        ({"event": "sunset"}, []),
        ("sun", []),
    ],
)
def test_a_trigger_says_its_platform_and_little_else(trigger: Any, expected: list) -> None:
    assert reduce_triggers([trigger], ENTITIES) == expected


def test_triggers_are_sorted_and_deduplicated_after_they_were_reduced() -> None:
    triggers = [
        {"platform": "state", "entity_id": "person.ayse", "to": "home"},
        {"platform": "time", "at": "07:00"},
        {"platform": "state", "entity_id": "person.mehmet", "to": "home"},
        {
            "triggers": [
                {"trigger": "sun", "event": "sunset"},
                {"trigger": "time", "at": "07:00:00"},
            ]
        },
    ]

    reduced = reduce_triggers(triggers, ENTITIES)

    assert reduced == [
        {"platform": "state"},
        {"platform": "sun", "event": "sunset"},
        {"platform": "time", "at": "07:00:00"},
    ]
    assert reduce_triggers(list(reversed(triggers)), ENTITIES) == reduced
    assert reduce_triggers({"platform": "sun", "event": "sunset"}, ENTITIES) == [reduced[1]]
    assert reduce_triggers(None, ENTITIES) == []


def test_a_trigger_carries_only_keys_of_the_contract() -> None:
    noisy = {
        "platform": "state",
        "id": "kapı açıldı",
        "alias": "Kapı",
        "entity_id": "binary_sensor.kapi",
        "to": "on",
        "not_from": ["unavailable"],
        "for": {"minutes": 5},
        "variables": {"kim": "Ayşe"},
    }

    [reduced] = reduce_triggers([noisy], ENTITIES)

    assert set(reduced) <= TRIGGER_KEYS
    assert reduced == {"platform": "state", "entity_id": ["binary_sensor.kapi"], "to": ["on"]}
    many = [
        {"platform": "time", "at": f"{hour:02d}:{minute:02d}"}
        for hour in range(24)
        for minute in range(6)
    ]
    assert len(reduce_triggers(many, ENTITIES)) == MAX_TRIGGERS


# ── actions: walking the tree ────────────────────────────────────────────────
def test_every_service_call_in_the_tree_is_found() -> None:
    """choose, if / then / else, repeat, parallel, sequence — at any depth."""
    steps = [
        {"delay": "00:00:05"},
        {
            "choose": [
                {
                    "conditions": [
                        {"condition": "state", "entity_id": "person.ayse", "state": "home"}
                    ],
                    "sequence": [_call("light.turn_on", "light.salon")],
                },
                {
                    "conditions": "{{ gizli }}",
                    "sequence": _call("climate.turn_off", "climate.salon"),
                },
            ],
            "default": [_call("light.turn_off", "light.mutfak")],
        },
        {
            "if": [{"condition": "sun", "after": "sunset"}],
            "then": [
                {
                    "parallel": [
                        _call("cover.close_cover", KITCHEN),
                        {"sequence": [_call("lock.lock", "lock.kapi")]},
                    ]
                }
            ],
            "else": [
                {"repeat": {"count": 2, "sequence": [_call("switch.toggle", "switch.kombi")]}}
            ],
        },
        {"wait_for_trigger": [{"platform": "state", "entity_id": "person.ayse"}]},
        {"condition": "state", "entity_id": "light.salon", "state": "on"},
        {"variables": {"x": "{{ 1 }}"}},
        {"event": "ozel_olay", "event_data": {"kim": "Ayşe"}},
        {"stop": "bitti"},
    ]

    found, partial = _actions(steps)

    assert found == {
        "climate.turn_off": ["climate.salon"],
        "cover.close_cover": [KITCHEN],
        "light.turn_off": ["light.mutfak"],
        "light.turn_on": ["light.salon"],
        "lock.lock": ["lock.kapi"],
        "switch.toggle": ["switch.kombi"],
    }
    assert partial is False  # conditions and waits are not actions


def test_the_same_service_in_two_branches_is_one_action() -> None:
    steps = {
        "if": [{"condition": "sun", "after": "sunset"}],
        "then": [_call("cover.close_cover", LIVING), _call("cover.close_cover", LIVING)],
        "else": [_call("cover.close_cover", KITCHEN)],
    }

    actions, partial = find_actions(steps, _home())

    assert actions == [{"service": "cover.close_cover", "entity_ids": [KITCHEN, LIVING]}]
    assert partial is False


def test_a_step_that_is_switched_off_does_nothing() -> None:
    steps = [
        {**_call("light.turn_on", "light.salon"), "enabled": False},
        _call("light.turn_on", "light.mutfak"),
    ]

    assert _actions(steps) == ({"light.turn_on": ["light.mutfak"]}, False)


# ── actions: where a call points ─────────────────────────────────────────────
@pytest.mark.parametrize(
    ("step", "expected"),
    [
        # the three places Home Assistant reads an entity id from
        (
            {"service": "light.turn_on", "entity_id": "light.salon"},
            {"light.turn_on": ["light.salon"]},
        ),
        (
            {"service": "light.turn_on", "data": {"entity_id": ["light.salon"], "brightness": 10}},
            {"light.turn_on": ["light.salon"]},
        ),
        (
            {"action": "light.turn_on", "target": {"entity_id": "light.salon"}},
            {"light.turn_on": ["light.salon"]},
        ),
        # an area holds everything in it; a service reaches its own kind
        (
            {"action": "light.turn_off", "target": {"area_id": ["salon", "mutfak"]}},
            {"light.turn_off": ["light.mutfak", "light.salon"]},
        ),
        (
            {"action": "cover.close_cover", "target": {"area_id": "salon"}},
            {"cover.close_cover": [LIVING, TERRACE]},
        ),
        (
            {"action": "cover.close_cover", "target": {"floor_id": "zemin"}},
            {"cover.close_cover": [KITCHEN, LIVING, TERRACE]},
        ),
        (
            {"action": "switch.turn_off", "target": {"device_id": "kombi"}},
            {"switch.turn_off": ["switch.kombi"]},
        ),
        ({"action": "lock.lock", "target": {"label_id": "gece"}}, {"lock.lock": ["lock.kapi"]}),
        (
            {"action": "light.turn_on", "data": {"area_id": "mutfak"}},
            {"light.turn_on": ["light.mutfak"]},
        ),
        # homeassistant.turn_off reaches every kind that can be switched — not a sensor
        (
            {"action": "homeassistant.turn_off", "target": {"area_id": "salon"}},
            {"homeassistant.turn_off": ["climate.salon", LIVING, TERRACE, "light.salon"]},
        ),
        # a group is the entities in it
        (
            {"action": "light.turn_on", "target": {"entity_id": "group.isiklar"}},
            {"light.turn_on": ["light.mutfak", "light.salon"]},
        ),
        # all of a domain
        (
            {"service": "light.turn_off", "entity_id": "all"},
            {"light.turn_off": ["light.mutfak", "light.salon"]},
        ),
        ({"service": "light.turn_off", "entity_id": "none"}, {}),
        # outside the inventory: the target is dropped, and the action with its last target
        (
            {
                "action": "light.turn_on",
                "target": {"entity_id": ["light.salon", "light.bahce_komsu"]},
            },
            {"light.turn_on": ["light.salon"]},
        ),
        ({"action": "input_boolean.turn_on", "target": {"entity_id": "input_boolean.misafir"}}, {}),
        ({"action": "notify.mobile_app_ayse_iphone", "data": {"message": "Kapı açık"}}, {}),
        ({"action": "fan.turn_on", "target": {"area_id": "salon"}}, {}),
        ({"action": "input_boolean.turn_off", "target": {"area_id": "salon"}}, {}),
        # a phone's notification as a device action: nothing of the inventory
        ({"device_id": "tel", "domain": "mobile_app", "type": "notify", "message": "Selam"}, {}),
    ],
)
def test_an_action_names_the_inventory_entities_it_reaches(step: dict, expected: dict) -> None:
    assert _actions([step]) == (expected, False)


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        # a template instead of a service, an entity, a target, the data
        (
            {
                "action": "light.turn_{{ 'on' if x else 'off' }}",
                "target": {"entity_id": "light.salon"},
            },
            {},
        ),
        ({"service_template": "{{ servis }}", "entity_id": "light.salon"}, {}),
        ({"action": "light.turn_on", "target": {"entity_id": "{{ trigger.entity_id }}"}}, {}),
        ({"action": "light.turn_on", "target": "{{ hedef }}"}, {}),
        ({"action": "light.turn_on", "data": "{{ veri }}"}, {}),
        # what could be read is still said
        (
            {"action": "light.turn_on", "target": {"entity_id": ["light.salon", "{{ diger }}"]}},
            {"light.turn_on": ["light.salon"]},
        ),
        ({"action": "homeassistant.turn_off", "target": {"entity_id": "all"}}, {}),
        # an integration's own service on an area: its business which entities
        ({"action": "sonos.snapshot", "target": {"area_id": "salon"}}, {}),
        # steps that are not what this code knows
        ({"yeni_bir_adim": {"x": 1}}, {}),
        ("{{ adimlar }}", {}),
        ({"repeat": "{{ x }}"}, {}),
        ({"choose": ["{{ x }}"]}, {}),
        ({"scene": "{{ sahne }}"}, {}),
    ],
)
def test_what_cannot_be_resolved_is_left_out_and_makes_it_partial(
    step: Any, expected: dict
) -> None:
    assert _actions([step]) == (expected, True)


def test_a_template_where_the_actions_should_be_is_partial() -> None:
    assert _actions("{{ adimlar }}") == ({}, True)
    assert _actions(None) == ({}, False)


def test_without_a_way_to_resolve_areas_the_named_entities_are_still_said() -> None:
    step = {"action": "light.turn_on", "target": {"entity_id": "light.salon", "area_id": "mutfak"}}

    actions, partial = find_actions([step], Home(entities=ENTITIES))

    assert actions == [{"service": "light.turn_on", "entity_ids": ["light.salon"]}]
    assert partial is True


def test_endless_nesting_ends() -> None:
    steps: Any = [_call("light.turn_on", "light.salon")]
    for _ in range(60):
        steps = [{"sequence": steps}]

    assert _actions(steps) == ({}, True)


# ── actions: device steps ────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("step", "expected", "partial"),
    [
        (
            {
                "device_id": "d1",
                "domain": "light",
                "type": "turn_on",
                "entity_id": "0123456789abcdef0123456789abcdef",
            },
            {"light.turn_on": ["light.salon"]},
            False,
        ),
        (
            {"device_id": "d1", "domain": "switch", "type": "toggle", "entity_id": "switch.kombi"},
            {"switch.toggle": ["switch.kombi"]},
            False,
        ),
        (
            {"device_id": "d2", "domain": "cover", "type": "open", "entity_id": KITCHEN},
            {"cover.open_cover": [KITCHEN]},
            False,
        ),
        (
            {
                "device_id": "d2",
                "domain": "cover",
                "type": "set_position",
                "entity_id": KITCHEN,
                "position": 40,
            },
            {"cover.set_cover_position": [KITCHEN]},
            False,
        ),
        (
            {"device_id": "d3", "domain": "lock", "type": "unlock", "entity_id": "lock.kapi"},
            {"lock.unlock": ["lock.kapi"]},
            False,
        ),
        # a kind of device step with no single service behind it, an entity nobody knows
        (
            {
                "device_id": "d4",
                "domain": "climate",
                "type": "set_hvac_mode",
                "entity_id": "climate.salon",
            },
            {},
            True,
        ),
        (
            {
                "device_id": "d1",
                "domain": "light",
                "type": "turn_on",
                "entity_id": "ffffffffffffffffffffffffffffffff",
            },
            {},
            True,
        ),
    ],
)
def test_a_device_step_is_the_service_it_calls(step: dict, expected: dict, partial: bool) -> None:
    assert _actions([step]) == (expected, partial)


# ── actions: a called script or scene, one level ─────────────────────────────
SCRIPTS = {
    "script.aksam": [
        _call("cover.close_cover", KITCHEN, LIVING),
        {
            "if": [{"condition": "sun", "after": "sunset"}],
            "then": [_call("light.turn_on", "light.salon")],
        },
    ],
    "script.zincir": [_call("script.turn_on", "script.aksam"), _call("lock.lock", "lock.kapi")],
    "script.sahneli": [{"scene": "scene.film"}, _call("light.turn_off", "light.mutfak")],
    "script.sablonlu": [{"action": "light.turn_on", "target": {"entity_id": "{{ isik }}"}}],
}
SCENES = {
    "scene.film": {
        "light.salon": "off",
        "media_player.tv": "on",
        LIVING: "closed",
        "lock.kapi": "locked",
        "light.bahce_komsu": "on",
    },
    "scene.sicak": {"climate.salon": "heat", "light.salon": "on"},
    "scene.tuhaf": {"media_player.tv": "playing", "light.salon": {"state": "on", "brightness": 80}},
}


@pytest.mark.parametrize(
    "step",
    [
        _call("script.turn_on", "script.aksam"),
        {"action": "script.aksam"},
        {"service": "script.aksam", "data": {"alan": "değer"}},
        {"service": "script.toggle", "entity_id": "script.aksam"},
    ],
)
def test_a_called_script_is_expanded(step: dict) -> None:
    assert _actions([step], scripts=SCRIPTS) == (
        {"cover.close_cover": [KITCHEN, LIVING], "light.turn_on": ["light.salon"]},
        False,
    )


def test_a_script_is_followed_one_level_only() -> None:
    # A script that calls a script, a script that activates a scene.
    assert _actions([{"action": "script.zincir"}], scripts=SCRIPTS) == (
        {"lock.lock": ["lock.kapi"]},
        True,
    )
    assert _actions([{"action": "script.sahneli"}], scripts=SCRIPTS, scenes=SCENES) == (
        {"light.turn_off": ["light.mutfak"]},
        True,
    )
    # What the script itself cannot say, an unknown script, a script named by an area.
    assert _actions([{"action": "script.sablonlu"}], scripts=SCRIPTS) == ({}, True)
    assert _actions([{"action": "script.silinmis"}], scripts=SCRIPTS) == ({}, True)
    assert _actions(
        [{"action": "script.turn_on", "target": {"area_id": "salon"}}], scripts=SCRIPTS
    ) == ({}, True)
    # Stopping a script does nothing to the home.
    assert _actions([_call("script.turn_off", "script.aksam")], scripts=SCRIPTS) == ({}, False)


@pytest.mark.parametrize(
    "step",
    [{"scene": "scene.film"}, _call("scene.turn_on", "scene.film")],
)
def test_a_scene_is_what_it_does_to_each_entity(step: dict) -> None:
    assert _actions([step], scenes=SCENES) == (
        {
            "cover.close_cover": [LIVING],
            "light.turn_off": ["light.salon"],
            "lock.lock": ["lock.kapi"],
            "media_player.turn_on": ["media_player.tv"],
        },
        False,
    )


def test_a_scene_that_is_not_simple_is_partial() -> None:
    assert _actions([{"scene": "scene.sicak"}], scenes=SCENES) == (
        {"climate.set_hvac_mode": ["climate.salon"], "light.turn_on": ["light.salon"]},
        False,
    )
    # A state with no single service behind it; a scene Home Assistant does not hold.
    assert _actions([{"scene": "scene.tuhaf"}], scenes=SCENES) == (
        {"light.turn_on": ["light.salon"]},
        True,
    )
    assert _actions([{"scene": "scene.hue_koprusunde"}], scenes=SCENES) == ({}, True)
    assert _actions([_call("scene.turn_on", "scene.film")]) == ({}, True)
    # scene.apply carries its states with it.
    apply = {"action": "scene.apply", "data": {"entities": {"light.mutfak": True, KITCHEN: "open"}}}
    assert _actions([apply]) == (
        {"cover.open_cover": [KITCHEN], "light.turn_on": ["light.mutfak"]},
        False,
    )
    assert _actions([{"action": "scene.apply", "data": {"entities": "{{ x }}"}}]) == ({}, True)


# ── automations ──────────────────────────────────────────────────────────────
def test_an_automation_with_choose_if_area_targets_and_a_template() -> None:
    automation = {
        "alias": "Akşam",
        "triggers": [
            {"trigger": "sun", "event": "sunset", "offset": "-00:20:00"},
            {"trigger": "state", "entity_id": ["person.ayse"], "to": "home"},
            {"trigger": "template", "value_template": "{{ states('sensor.x') | int > 3 }}"},
        ],
        "conditions": [{"condition": "state", "entity_id": "person.ayse", "state": "home"}],
        "actions": [
            {
                "choose": [
                    {
                        "conditions": [
                            {
                                "condition": "numeric_state",
                                "entity_id": "sensor.salon_sicaklik",
                                "below": 19,
                            }
                        ],
                        "sequence": [{"action": "climate.turn_on", "target": {"area_id": "salon"}}],
                    }
                ],
                "default": [
                    {"action": "cover.close_cover", "target": {"area_id": ["salon", "mutfak"]}}
                ],
            },
            {
                "if": [{"condition": "state", "entity_id": "binary_sensor.kapi", "state": "on"}],
                "then": [
                    {
                        "action": "notify.mobile_app_ayse_iphone",
                        "data": {"message": "Kapı açık kaldı"},
                    }
                ],
                "else": [{"action": "lock.lock", "target": {"entity_id": "lock.kapi"}}],
            },
            {
                "action": "light.turn_on",
                "target": {"entity_id": "{{ states.light | map(attribute='entity_id') | list }}"},
            },
        ],
    }

    reduced = reduce_automation(automation, _home())

    assert reduced == {
        "triggers": [
            {"platform": "state"},
            {"platform": "sun", "event": "sunset", "offset": "-00:20:00"},
            {"platform": "template"},
        ],
        "actions": [
            {"service": "climate.turn_on", "entity_ids": ["climate.salon"]},
            {"service": "cover.close_cover", "entity_ids": [KITCHEN, LIVING, TERRACE]},
            {"service": "lock.lock", "entity_ids": ["lock.kapi"]},
        ],
        "partial": True,
    }
    serialised = canonical_json(reduced)
    for kept_home in ("person", "ayse", "Akşam", "Kapı", "states", "{{", "notify"):
        assert kept_home not in serialised


def test_an_automation_with_nothing_to_name_is_dropped() -> None:
    notify_only = {
        "triggers": [{"trigger": "state", "entity_id": "binary_sensor.kapi", "to": "on"}],
        "actions": [{"action": "notify.mobile_app_ayse_iphone", "data": {"message": "Kapı"}}],
    }
    template_only = {
        "triggers": [{"trigger": "time", "at": "07:00"}],
        "actions": [{"action": "{{ servis }}"}],
    }

    assert reduce_automation(notify_only, _home()) is None
    assert reduce_automation(template_only, _home()) is None
    assert reduce_automation({"triggers": [], "actions": []}, _home()) is None
    assert reduce_automation({}, _home()) is None


def test_an_automation_nothing_starts_is_still_said() -> None:
    manual = {"actions": [_call("light.turn_on", "light.salon")]}

    assert reduce_automation(manual, _home()) == {
        "triggers": [],
        "actions": [{"service": "light.turn_on", "entity_ids": ["light.salon"]}],
        "partial": False,
    }


def test_the_list_is_sorted_deduplicated_and_capped() -> None:
    one = reduce_automation(SUNRISE, _home())
    twin = reduce_automation({**SUNRISE, "alias": "Aynısı, başka adla", "id": "2"}, _home())
    other = reduce_automation(
        {
            "triggers": [{"trigger": "time", "at": "23:00"}],
            "actions": [_call("light.turn_off", "light.salon")],
        },
        _home(),
    )

    canonical = canonical_automations([other, twin, one])

    assert len(canonical) == 2
    assert canonical == canonical_automations([one, other, twin])
    assert canonical_json(canonical) == canonical_json(canonical_automations([twin, one, other]))

    many = [
        {
            "triggers": [{"platform": "time", "at": f"{n // 60:02d}:{n % 60:02d}:00"}],
            "actions": one["actions"],
            "partial": False,
        }
        for n in range(MAX_AUTOMATIONS + 50)
    ]
    capped = canonical_automations(reversed(many))
    assert len(capped) == MAX_AUTOMATIONS == 200
    assert capped == canonical_automations(many)
