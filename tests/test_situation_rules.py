"""Situation rules (HA-free) — LARIS_SITUATIONS_SPEC.md §4 A2–A5 and §6.

The safe-action table, what version 1 allows in a trigger / condition, the
arming plan, the `fired` snapshot, the cloud's answer to it, when the edge
acts on its own or keeps a mode change, and what a notice is (§15).
`tests/test_situations.py` covers the same flow on a real Home Assistant.
"""

from datetime import UTC, datetime, timedelta

import pytest
from analysis.safe_actions import (
    CLASS_ASK_ONLY,
    CLASS_NEVER,
    CLASS_SAFE,
    SAFE_SERVICES,
    check_action,
    contains_template,
)
from analysis.situations import (
    ARMED,
    ASK_LIFETIME,
    INVALID,
    MAX_SNAPSHOT_ENTITIES,
    MIN_FIRE_SPACING,
    MODE_ACT,
    MODE_ASK,
    MODE_OFF,
    TYPE_NOTICE,
    TYPE_OFFER,
    Situation,
    armed,
    ask_expired,
    condition_error,
    fire_allowed,
    fire_mode,
    invalid,
    is_muted,
    is_revoked,
    notice_allowed,
    parse_fired_response,
    parse_situations,
    plan_arming,
    settled_mode_changes,
    shape_error,
    snapshot_entity_ids,
    standing_offer_allowed,
    trigger_error,
)

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
OCCUPANCY = "binary_sensor.laris_home_occupied"


def _call(service: str, entity_id: str | list[str], data: dict | None = None) -> dict:
    step: dict = {"service": service, "target": {"entity_id": entity_id}}
    if data is not None:
        step["data"] = data
    return step


def _action(*steps: dict) -> dict:
    return {"sequence": list(steps)}


def _entity_for(service: str) -> str:
    return f"{service.split('.')[0]}.salon"


# ── safe actions (§6) ────────────────────────────────────────────────────────
@pytest.mark.parametrize("service", sorted(set(SAFE_SERVICES) - {"climate.set_hvac_mode"}))
def test_every_safe_service_may_run_without_asking(service: str) -> None:
    check = check_action(_action(_call(service, _entity_for(service))))

    assert check.action_class == CLASS_SAFE
    assert check.allowed_in(MODE_ASK) and check.allowed_in(MODE_ACT)
    assert [call.name for call in check.calls] == [service]


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("light.turn_on", {"brightness_pct": 40}),
        ("switch.turn_on", None),
        ("fan.turn_on", {"percentage": 50}),
        ("climate.turn_on", None),
        ("climate.set_temperature", {"temperature": 22}),
        ("climate.set_hvac_mode", {"hvac_mode": "heat"}),
        ("cover.open_cover", None),
    ],
)
def test_switching_on_or_changing_a_setting_needs_a_yes(service: str, data: dict | None) -> None:
    check = check_action(_action(_call(service, _entity_for(service), data)))

    assert check.action_class == CLASS_ASK_ONLY
    assert check.allowed_in(MODE_ASK)
    assert not check.allowed_in(MODE_ACT)


def test_hvac_mode_off_is_safe_and_nothing_else_may_ride_along() -> None:
    off = check_action(
        _action(_call("climate.set_hvac_mode", "climate.salon", {"hvac_mode": "off"}))
    )
    assert off.action_class == CLASS_SAFE

    for data in ({}, {"hvac_mode": "off", "temperature": 30}, {"hvac_mode": ["off"]}):
        check = check_action(_action(_call("climate.set_hvac_mode", "climate.salon", data)))
        assert check.refused


@pytest.mark.parametrize(
    "step",
    [
        _call("lock.unlock", "lock.door"),
        _call("lock.open", "lock.door"),
        _call("alarm_control_panel.alarm_disarm", "alarm_control_panel.home"),
        _call("homeassistant.turn_off", "light.salon"),
        _call("script.turn_on", "script.anything"),
        _call("light.toggle", "light.salon"),
        # the target has to be an explicit entity of the service's own domain
        {"service": "light.turn_off", "target": {"area_id": "salon"}},
        {"service": "light.turn_off", "target": {"device_id": "abc"}},
        {"service": "light.turn_off", "target": {"entity_id": "all"}},
        {"service": "light.turn_off", "target": {"entity_id": "light.a", "area_id": "salon"}},
        {"service": "light.turn_off", "target": {"entity_id": []}},
        {"service": "light.turn_off"},
        _call("light.turn_off", "switch.salon"),
        # data may not widen the target, nor carry anything a turn-off does not need
        _call("light.turn_off", "light.salon", {"entity_id": "all"}),
        _call("light.turn_on", "light.salon", {"area_id": "salon"}),
        _call("switch.turn_off", "switch.salon", {"anything": 1}),
        # no templates, no script steps
        _call("light.turn_on", "light.salon", {"brightness": "{{ 255 }}"}),
        {"service": "{{ 'lock.unlock' }}", "target": {"entity_id": "lock.door"}},
        {"delay": {"minutes": 5}},
        {"service": "light.turn_off", "target": {"entity_id": "light.a"}, "enabled": False},
        "light.turn_off",
    ],
)
def test_everything_else_is_refused(step: object) -> None:
    check = check_action(_action(step))  # type: ignore[arg-type]

    assert check.action_class == CLASS_NEVER
    assert check.reason
    assert check.calls == ()
    assert not check.allowed_in(MODE_ASK) and not check.allowed_in(MODE_ACT)


@pytest.mark.parametrize(
    "action",
    [None, [], {}, {"sequence": []}, {"sequence": "x"}, {"sequence": [], "mode": "parallel"}],
)
def test_an_action_must_be_a_non_empty_sequence(action: object) -> None:
    assert check_action(action).refused


@pytest.mark.parametrize("device_class", ["garage", "door", "gate"])
def test_a_door_garage_or_gate_is_never_opened(device_class: str) -> None:
    action = _action(_call("cover.open_cover", "cover.entrance"))

    assert check_action(action, lambda _entity_id: device_class).refused
    assert check_action(action, lambda _entity_id: "blind").action_class == CLASS_ASK_ONLY
    # closing it is fine
    closing = _action(_call("cover.close_cover", "cover.entrance"))
    assert check_action(closing, lambda _entity_id: device_class).action_class == CLASS_SAFE


def test_the_worst_call_decides_the_class_of_the_action() -> None:
    mixed = _action(
        _call("media_player.turn_off", "media_player.tv"), _call("light.turn_on", "light.salon")
    )
    assert check_action(mixed).action_class == CLASS_ASK_ONLY

    poisoned = _action(_call("light.turn_off", "light.salon"), _call("lock.unlock", "lock.door"))
    assert check_action(poisoned).refused


def test_the_vetted_calls_are_what_gets_run() -> None:
    check = check_action(
        _action(
            {
                "action": "light.turn_off",
                "target": {"entity_id": ["light.a", "light.b", "light.a"]},
                "data": {"transition": 2},
            }
        )
    )

    [call] = check.calls
    assert (call.domain, call.service) == ("light", "turn_off")
    assert call.entity_ids == ("light.a", "light.b")
    assert call.data == {"transition": 2}


def test_templates_are_found_wherever_they_hide() -> None:
    assert contains_template({"for": {"minutes": "{{ 5 }}"}})
    assert contains_template({"a": [1, {"b": "{% if x %}1{% endif %}"}]})
    assert contains_template({"{{ key }}": 1})
    assert not contains_template({"for": {"minutes": 10}, "to": "off", "above": 5})


# ── trigger / condition shape (A2, version 1) ────────────────────────────────
@pytest.mark.parametrize(
    "config",
    [
        {"platform": "state", "entity_id": OCCUPANCY, "to": "off", "for": {"minutes": 10}},
        {"trigger": "state", "entity_id": [OCCUPANCY, "media_player.tv"], "to": "on"},
        {"platform": "numeric_state", "entity_id": "sensor.co2", "above": 1200},
        {"platform": "time", "at": "23:30:00"},
        {"platform": "sun", "event": "sunset", "offset": "-00:30:00"},
    ],
)
def test_version_1_triggers_pass(config: dict) -> None:
    assert trigger_error(config) is None


@pytest.mark.parametrize(
    "config",
    [
        {"platform": "template", "value_template": "{{ true }}"},
        {"platform": "event", "event_type": "anything"},
        {"platform": "device", "device_id": "abc", "domain": "light", "type": "turned_on"},
        {"platform": "zone", "entity_id": "person.a", "zone": "zone.home", "event": "leave"},
        {"platform": "time_pattern", "minutes": "/5"},
        {"platform": "homeassistant", "event": "start"},
        {"platform": "state", "to": "off"},
        {"platform": "state", "entity_id": "all", "to": "off"},
        {"platform": "state", "entity_id": OCCUPANCY, "to": "off", "for": "{{ 600 }}"},
        {
            "platform": "numeric_state",
            "entity_id": "sensor.x",
            "value_template": "{{ 1 }}",
            "above": 1,
        },
        {"platform": "state", "entity_id": OCCUPANCY, "variables": {"x": 1}},
        {"entity_id": OCCUPANCY},
        "state",
    ],
)
def test_anything_else_is_not_a_version_1_trigger(config: object) -> None:
    assert trigger_error(config)


def test_version_1_conditions_pass_nested() -> None:
    config = {
        "condition": "and",
        "conditions": [
            {"condition": "state", "entity_id": "media_player.tv", "state": ["playing", "on"]},
            {
                "condition": "or",
                "conditions": [
                    {"condition": "time", "after": "23:00:00", "before": "06:00:00"},
                    {"condition": "sun", "after": "sunset"},
                    {
                        "condition": "not",
                        "conditions": [
                            {"condition": "numeric_state", "entity_id": "sensor.t", "below": 20}
                        ],
                    },
                ],
            },
        ],
    }
    assert condition_error(config) is None


@pytest.mark.parametrize(
    "config",
    [
        {"condition": "template", "value_template": "{{ true }}"},
        {"condition": "device", "device_id": "abc", "domain": "light", "type": "is_on"},
        {"condition": "zone", "entity_id": "person.a", "zone": "zone.home"},
        {"condition": "trigger", "id": "x"},
        {"condition": "state", "state": "on"},
        {"condition": "state", "entity_id": "light.a", "state": "{{ 'on' }}"},
        {"condition": "and", "conditions": []},
        {"condition": "not", "conditions": [{"condition": "template", "value_template": "x"}]},
        # the shorthand forms are not accepted: one explicit way to say it
        {"and": [{"condition": "state", "entity_id": "light.a", "state": "on"}]},
        "{{ true }}",
    ],
)
def test_anything_else_is_not_a_version_1_condition(config: object) -> None:
    assert condition_error(config)


def test_conditions_cannot_nest_without_end() -> None:
    config: dict = {"condition": "state", "entity_id": "light.a", "state": "on"}
    for _ in range(10):
        config = {"condition": "not", "conditions": [config]}

    assert condition_error(config)


def test_a_situation_needs_a_trigger_and_may_have_no_condition() -> None:
    trigger = [{"platform": "time", "at": "08:00:00"}]

    assert shape_error(trigger, []) is None
    assert shape_error([], []) is not None
    assert shape_error(None, []) is not None
    assert shape_error(trigger, None) is not None
    assert shape_error(trigger * 11, []) is not None


# ── reading the A2 list ──────────────────────────────────────────────────────
def _item(**overrides: object) -> dict:
    item: dict = {
        "situation_id": "11111111-1111-1111-1111-111111111111",
        "revision": 1,
        "key": "away_climate_on.climate.salon",
        "category": "energy",
        "title": "Ev boşken salon kliması açık",
        "description": "…",
        "mode": "ask",
        "can_act": True,
        "trigger": [
            {"platform": "state", "entity_id": OCCUPANCY, "to": "off", "for": {"minutes": 10}}
        ],
        "condition": [
            {
                "condition": "not",
                "conditions": [
                    {"condition": "state", "entity_id": "climate.salon", "state": "off"}
                ],
            }
        ],
        "action": _action(_call("climate.turn_off", "climate.salon")),
        "watch_entities": ["climate.salon", OCCUPANCY],
        "ask_text": {"title": "Klima açık kaldı", "body": "Kapatmamı ister misin?"},
        "acted_text": {"title": "Klimayı kapattım", "body": "Kapattım."},
        "cooldown_minutes": 240,
        "night_specific": False,
    }
    item.update(overrides)
    return item


def test_the_spec_example_is_read() -> None:
    parsed = parse_situations({"schema_version": 3, "situations": [_item()]})

    [situation] = parsed.situations
    assert parsed.rejected == []
    assert situation.situation_id == "11111111-1111-1111-1111-111111111111"
    assert (situation.revision, situation.mode, situation.can_act) == (1, MODE_ASK, True)
    assert situation.watched
    assert situation.watch_entities == ("climate.salon", OCCUPANCY)
    assert (situation.ask_title, situation.ask_body) == (
        "Klima açık kaldı",
        "Kapatmamı ister misin?",
    )


def test_a_field_the_edge_does_not_know_is_ignored() -> None:
    parsed = parse_situations({"situations": [_item(something_new={"a": 1})], "more": True})

    assert len(parsed.situations) == 1


def test_a_config_outside_version_1_is_reported_invalid() -> None:
    bad_trigger = _item(
        situation_id="a", trigger=[{"platform": "template", "value_template": "{{ true }}"}]
    )
    bad_condition = _item(
        situation_id="b", revision=4, condition=[{"condition": "template", "value_template": "x"}]
    )
    no_text = _item(situation_id="c", ask_text={"title": "x", "body": ""})

    parsed = parse_situations({"situations": [bad_trigger, bad_condition, no_text, _item()]})

    assert [s.situation_id for s in parsed.situations] == ["11111111-1111-1111-1111-111111111111"]
    assert [(r.situation_id, r.revision, r.status) for r in parsed.rejected] == [
        ("a", 1, INVALID),
        ("b", 4, INVALID),
        ("c", 1, INVALID),
    ]
    assert all(r.error for r in parsed.rejected)


def test_off_and_unknown_modes_are_listed_but_not_watched_nor_reported() -> None:
    parsed = parse_situations(
        {
            "situations": [
                _item(situation_id="off", mode="off", trigger=[{"platform": "template"}]),
                _item(situation_id="new", mode="whisper"),
                _item(situation_id="odd", mode=["ask"]),
            ]
        }
    )

    assert [(s.situation_id, s.mode, s.watched) for s in parsed.situations] == [
        ("off", MODE_OFF, False),
        ("new", MODE_OFF, False),
        ("odd", MODE_OFF, False),
    ]
    assert parsed.rejected == []


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"situations": None},
        {"situations": ["x", 3]},
        {"situations": [{"revision": 1}]},
        {"situations": [{"situation_id": "a", "revision": "1"}]},
        {"situations": [{"situation_id": "a", "revision": True}]},
    ],
)
def test_a_broken_list_reads_as_empty(body: object) -> None:
    parsed = parse_situations(body)

    assert parsed.situations == [] and parsed.rejected == []


def test_a_repeated_id_is_read_once() -> None:
    parsed = parse_situations({"situations": [_item(), _item(revision=2)]})

    assert [s.revision for s in parsed.situations] == [1]


def test_an_arming_error_is_cut_to_what_the_cloud_stores() -> None:
    wire = invalid("a", 3, "x" * 5000).to_wire()

    assert wire["status"] == INVALID and len(wire["error"]) == 500


# ── arming plan ──────────────────────────────────────────────────────────────
def _situation(situation_id: str, revision: int = 1, mode: str = MODE_ASK) -> Situation:
    return Situation(situation_id, revision, mode, [], [], {})


def test_plan_arms_new_keeps_same_and_drops_what_is_gone() -> None:
    plan = plan_arming(
        {"same": 1, "changed": 1, "gone": 1, "switched_off": 2},
        [
            _situation("same"),
            _situation("changed", revision=2),
            _situation("new"),
            _situation("switched_off", revision=2, mode=MODE_OFF),
            _situation("never_on", mode=MODE_OFF),
        ],
    )

    assert [s.situation_id for s in plan.keep] == ["same"]
    assert [s.situation_id for s in plan.arm] == ["changed", "new"]
    assert sorted(plan.drop) == ["changed", "gone", "switched_off"]


def test_an_empty_list_drops_every_watcher() -> None:
    plan = plan_arming({"a": 1, "b": 3}, [])

    assert plan.arm == [] and plan.keep == []
    assert sorted(plan.drop) == ["a", "b"]


def test_a_mode_change_alone_does_not_re_arm() -> None:
    plan = plan_arming({"a": 1}, [_situation("a", mode=MODE_ACT)])

    assert [s.mode for s in plan.keep] == [MODE_ACT]
    assert plan.arm == [] and plan.drop == []


# ── fired ────────────────────────────────────────────────────────────────────
def test_the_snapshot_never_carries_a_person_or_a_tracker() -> None:
    watch = [
        "climate.salon",
        "person.ayse",
        "device_tracker.phone",
        OCCUPANCY,
        "climate.salon",
        "zone.home",
        "not an entity",
        "sensor.salon_temperature",
    ]

    assert snapshot_entity_ids(watch) == ["climate.salon", OCCUPANCY, "sensor.salon_temperature"]


def test_the_snapshot_is_capped() -> None:
    watch = [f"light.l{i}" for i in range(MAX_SNAPSHOT_ENTITIES + 20)]

    assert len(snapshot_entity_ids(watch)) == MAX_SNAPSHOT_ENTITIES


def test_a_situation_does_not_call_the_cloud_twice_in_a_row() -> None:
    assert fire_allowed(None, NOW)
    assert not fire_allowed(NOW - MIN_FIRE_SPACING + timedelta(seconds=1), NOW)
    assert fire_allowed(NOW - MIN_FIRE_SPACING, NOW)


def test_a_notify_answer_is_read() -> None:
    decision = parse_fired_response(
        {
            "schema_version": 3,
            "event_id": "ev-1",
            "decision": "notify",
            "reason": "ok",
            "notification": {
                "kind": "ask",
                "title": "Klima açık kaldı",
                "body": "Kapatayım mı?",
                "offer_standing": True,
            },
        }
    )

    assert decision.notify and decision.event_id == "ev-1"
    assert (decision.kind, decision.title, decision.body) == (
        "ask",
        "Klima açık kaldı",
        "Kapatayım mı?",
    )
    assert decision.offer_standing
    assert not decision.list_is_stale


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"event_id": "ev-1", "decision": "suppress", "reason": "cooldown", "notification": None},
        {"event_id": "ev-1", "decision": "suppress", "reason": "a reason from the future"},
        # a decision the edge does not know, or a notify it cannot show, is a suppress
        {"event_id": "ev-1", "decision": "escalate", "notification": {"kind": "ask", "body": "x"}},
        {"event_id": "ev-1", "decision": "notify", "notification": None},
        {"event_id": "ev-1", "decision": "notify", "notification": {"kind": "ask", "body": ""}},
        {"event_id": "ev-1", "decision": "notify", "notification": {"kind": "sing", "body": "x"}},
        {"decision": "notify", "notification": {"kind": "ask", "body": "x"}},
    ],
)
def test_everything_but_a_complete_notify_is_a_suppress(body: object) -> None:
    assert not parse_fired_response(body).notify


@pytest.mark.parametrize(
    ("reason", "stale"),
    [
        ("stale_revision", True),
        ("mode_off", True),
        ("cooldown", False),
        ("daily_cap", False),
        ("quiet_hours", False),
        (None, False),
    ],
)
def test_a_stale_list_is_noticed_from_the_reason(reason: str | None, stale: bool) -> None:
    decision = parse_fired_response({"event_id": "e", "decision": "suppress", "reason": reason})

    assert decision.list_is_stale is stale


# ── open asks ────────────────────────────────────────────────────────────────
def test_an_ask_is_over_after_twelve_hours() -> None:
    assert not ask_expired(NOW - ASK_LIFETIME + timedelta(minutes=1), NOW)
    assert ask_expired(NOW - ASK_LIFETIME, NOW)
    assert timedelta(hours=12) == ASK_LIFETIME


def test_an_armed_line_carries_no_error() -> None:
    assert armed("a", 2).to_wire() == {"situation_id": "a", "revision": 2, "status": ARMED}


# ── ask or act ───────────────────────────────────────────────────────────────
def _standing(mode: str = MODE_ACT, **overrides: object) -> Situation:
    fields: dict = {"can_act": True, "acted_body": "Kapattım.", **overrides}
    return Situation("a", 1, mode, [], [], {}, **fields)


def test_a_standing_permission_acts_when_everything_agrees() -> None:
    assert fire_mode(_standing(), action_safe=True, revoked=False) == MODE_ACT


@pytest.mark.parametrize(
    ("situation", "action_safe", "revoked"),
    [
        (_standing(MODE_ASK), True, False),
        (_standing(can_act=False), True, False),
        (_standing(acted_body=""), True, False),
        (_standing(), False, False),
        (_standing(), True, True),
    ],
    ids=[
        "mode ask",
        "the cloud says it may not act",
        "nothing to tell afterwards",
        "the action is not in the Safe class",
        "the household took it back",
    ],
)
def test_anything_less_is_asked_about(
    situation: Situation, action_safe: bool, revoked: bool
) -> None:
    assert fire_mode(situation, action_safe=action_safe, revoked=revoked) == MODE_ASK


def test_a_standing_permission_is_offered_only_where_it_could_be_used() -> None:
    asking = _standing(MODE_ASK)

    assert standing_offer_allowed(asking, offered=True, action_safe=True)
    assert not standing_offer_allowed(asking, offered=False, action_safe=True)
    assert not standing_offer_allowed(asking, offered=True, action_safe=False)
    for unfit in (
        _standing(MODE_ASK, can_act=False),
        _standing(MODE_ASK, acted_body=""),
        _standing(MODE_ACT),  # it already has one
        _standing(MODE_OFF),
    ):
        assert not standing_offer_allowed(unfit, offered=True, action_safe=True)


def test_only_a_kept_change_to_ask_is_a_revoke() -> None:
    assert is_revoked({"mode": MODE_ASK, "revision": 1, "send": True})
    assert is_revoked({"mode": MODE_ASK, "revision": 1, "send": False})
    assert not is_revoked({"mode": MODE_ACT, "revision": 1, "send": True})
    assert not is_revoked(None)


@pytest.mark.parametrize(
    ("change", "listed", "settled"),
    [
        # a revoke: over once the list no longer lets the situation act
        ({"mode": MODE_ASK, "revision": 1, "send": False}, _situation("a", 2, MODE_ASK), True),
        ({"mode": MODE_ASK, "revision": 1, "send": True}, _situation("a", 1, MODE_OFF), True),
        # ...held while the list still says `act` and nothing else has happened
        ({"mode": MODE_ASK, "revision": 1, "send": False}, _situation("a", 1, MODE_ACT), False),
        # ...and while the cloud has not heard it, whatever the revision
        ({"mode": MODE_ASK, "revision": 1, "send": True}, _situation("a", 3, MODE_ACT), False),
        # the cloud heard it and the situation was set to `act` again afterwards
        ({"mode": MODE_ASK, "revision": 1, "send": False}, _situation("a", 3, MODE_ACT), True),
        # a grant waiting to be sent
        ({"mode": MODE_ACT, "revision": 1, "send": True}, _situation("a", 1, MODE_ASK), False),
        ({"mode": MODE_ACT, "revision": 1, "send": True}, _situation("a", 2, MODE_ACT), True),
        # the situation is gone
        ({"mode": MODE_ASK, "revision": 1, "send": True}, _situation("b", 1, MODE_ACT), True),
    ],
)
def test_when_a_kept_mode_change_is_settled(change: dict, listed: Situation, settled: bool) -> None:
    assert settled_mode_changes({"a": change}, [listed]) == (["a"] if settled else [])


# ── notices (spec §15) ───────────────────────────────────────────────────────
WINDOW = "binary_sensor.salon_penceresi"


def _notice_item(**overrides: object) -> dict:
    """ "Nobody is home and a window is open": nothing in the home can close it."""
    return _item(
        **{
            "situation_id": "33333333-3333-3333-3333-333333333333",
            "key": "away_opening_open",
            "category": "security",
            "type": "notice",
            "can_act": False,
            "cannot_act_reason": "no_action",
            "trigger": [{"platform": "state", "entity_id": OCCUPANCY, "to": "off"}],
            "condition": [
                {"condition": "state", "entity_id": OCCUPANCY, "state": "off"},
                {"condition": "state", "entity_id": [WINDOW], "state": "on", "match": "any"},
            ],
            "action": None,
            "watch_entities": [WINDOW, OCCUPANCY],
            "ask_text": {"title": "Pencere açık", "body": "Evde kimse yok ama bir pencere açık."},
            "acted_text": None,
            **overrides,
        }
    )


def test_a_notice_is_read_without_an_action() -> None:
    parsed = parse_situations({"schema_version": 3, "situations": [_notice_item()]})

    [situation] = parsed.situations
    assert parsed.rejected == []
    assert situation.type == TYPE_NOTICE and situation.is_notice and situation.watched
    assert situation.action == {} and not situation.can_act
    assert (situation.acted_title, situation.acted_body) == ("", "")
    assert situation.ask_body == "Evde kimse yok ama bir pencere açık."


@pytest.mark.parametrize("item", [_item(), _item(type=None), _item(type="offer")])
def test_an_item_without_a_type_is_an_offer(item: dict) -> None:
    [situation] = parse_situations({"situations": [item]}).situations

    assert situation.type == TYPE_OFFER and not situation.is_notice
    assert situation.action and situation.can_act


@pytest.mark.parametrize("unknown", ["reminder", "", 7, ["notice"], {"kind": "notice"}])
def test_a_type_the_edge_does_not_know_is_reported_and_never_listed(unknown: object) -> None:
    parsed = parse_situations(
        {
            "situations": [
                _item(situation_id="new", revision=3, type=unknown),
                _item(situation_id="new-but-off", mode="off", type=unknown),
            ]
        }
    )

    assert parsed.situations == []
    [rejected] = parsed.rejected  # the switched-off one is nobody's problem
    assert (rejected.situation_id, rejected.revision, rejected.status) == ("new", 3, INVALID)
    assert "unknown situation type" in rejected.error


def test_a_notice_that_carries_an_action_is_refused() -> None:
    action = _action(_call("climate.turn_off", "climate.salon"))
    parsed = parse_situations(
        {
            "situations": [
                _notice_item(situation_id="armed-to-act", action=action),
                _notice_item(situation_id="empty-is-none", action={}),
            ]
        }
    )

    assert [s.situation_id for s in parsed.situations] == ["empty-is-none"]
    assert [(r.situation_id, r.error) for r in parsed.rejected] == [
        ("armed-to-act", "a notice cannot have an action")
    ]


def test_what_a_notice_may_not_have_is_never_read() -> None:
    """Whatever the item claims: no `can_act`, no text to say after acting."""
    item = _notice_item(mode="act", can_act=True, acted_text={"title": "x", "body": "Kapattım."})

    [situation] = parse_situations({"situations": [item]}).situations

    assert situation.watched and not situation.can_act and situation.acted_body == ""
    assert fire_mode(situation, action_safe=True, revoked=False) == MODE_ASK


def test_a_notice_still_needs_a_trigger_and_a_text() -> None:
    parsed = parse_situations(
        {
            "situations": [
                _notice_item(situation_id="a", trigger=[]),
                _notice_item(situation_id="b", ask_text=None),
                _notice_item(situation_id="c", trigger=[{"platform": "template"}]),
            ]
        }
    )

    assert parsed.situations == []
    assert [r.situation_id for r in parsed.rejected] == ["a", "b", "c"]


def _notice(mode: str = MODE_ASK, **overrides: object) -> Situation:
    return Situation("n", 1, mode, [], [], {}, type=TYPE_NOTICE, **overrides)


def test_a_notice_is_never_acted_on_nor_offered_a_standing_permission() -> None:
    """Even if a `Situation` were built with everything an acting one has."""
    loaded = _notice(MODE_ACT, can_act=True, acted_body="Kapattım.")

    assert fire_mode(loaded, action_safe=True, revoked=False) == MODE_ASK
    assert not standing_offer_allowed(
        _notice(can_act=True, acted_body="Kapattım."), offered=True, action_safe=True
    )


def test_a_notice_is_told_until_somebody_says_dont_tell_me_again() -> None:
    assert notice_allowed(_notice(), muted=False)
    assert not notice_allowed(_notice(), muted=True)
    assert not notice_allowed(_notice(MODE_OFF), muted=False)
    assert not notice_allowed(_standing(MODE_ASK), muted=False)  # an offer is asked, not told


def test_only_a_kept_change_to_off_is_a_mute() -> None:
    assert is_muted({"mode": MODE_OFF, "revision": 1, "send": True})
    assert is_muted({"mode": MODE_OFF, "revision": 1, "send": False})
    assert not is_muted({"mode": MODE_ASK, "revision": 1, "send": True})
    assert not is_muted(None)
    assert not is_revoked({"mode": MODE_OFF, "revision": 1, "send": True})


@pytest.mark.parametrize(
    ("change", "listed", "settled"),
    [
        # over once the list has switched it off
        ({"mode": MODE_OFF, "revision": 1, "send": False}, _situation("a", 2, MODE_OFF), True),
        ({"mode": MODE_OFF, "revision": 1, "send": True}, _situation("a", 1, MODE_OFF), True),
        # ...held while the list still tells, heard by the cloud or not
        ({"mode": MODE_OFF, "revision": 1, "send": False}, _situation("a", 1, MODE_ASK), False),
        ({"mode": MODE_OFF, "revision": 1, "send": True}, _situation("a", 4, MODE_ASK), False),
        # the cloud heard it and somebody switched it on again afterwards
        ({"mode": MODE_OFF, "revision": 1, "send": False}, _situation("a", 3, MODE_ASK), True),
        # the situation is gone
        ({"mode": MODE_OFF, "revision": 1, "send": True}, _situation("b", 1, MODE_ASK), True),
    ],
)
def test_when_a_kept_mute_is_settled(change: dict, listed: Situation, settled: bool) -> None:
    assert settled_mode_changes({"a": change}, [listed]) == (["a"] if settled else [])


def test_a_notice_answer_is_read() -> None:
    decision = parse_fired_response(
        {
            "schema_version": 3,
            "event_id": "ev-9",
            "decision": "notify",
            "reason": "ok",
            "notification": {
                "kind": "notice",
                "title": "Pencere açık",
                "body": "Evde kimse yok; salon penceresi açık.",
                "offer_standing": False,
            },
        }
    )

    assert decision.notify and decision.kind == "notice"
    assert decision.body == "Evde kimse yok; salon penceresi açık."
    assert not decision.offer_standing
