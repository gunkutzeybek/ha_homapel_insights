"""Laris Situations on a real HA — LARIS_SITUATIONS_SPEC.md §4 A2–A6, §6, §15.

Load → arm → report; a trigger fires → `fired` → the phone is asked → the answer
runs the action (through the safe-action check) and goes back to the cloud. With
a standing permission the action runs first and the phone is told; the
permission is given and taken back from notification buttons (A5). A notice
(§15) is only ever told, with one button that switches it off. The cloud is a
fake that keeps what it was sent. The HA-free rules are in
`tests/test_situation_rules.py`; what the HA helpers themselves do is pinned in
`tests/test_ha_trigger_helpers.py`.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from typing import Any

import pytest
from aiohttp import ClientError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.homapel_insights import situations as situations_module
from custom_components.homapel_insights.const import (
    CONF_API_KEY,
    CONF_CLOUD_BASE_URL,
    CONF_OPT_IN,
    CONF_UNIT_ID,
    CONF_VOICE_API_BASE,
    DOMAIN,
    EVENT_MOBILE_APP_NOTIFICATION_ACTION,
    OCCUPANCY_ENTITY_ID,
)
from custom_components.homapel_insights.executor import execute_situation_action

CLOUD = "https://insights.test"
SITUATIONS_URL = f"{CLOUD}/v1/insights/situations"
SID = "11111111-1111-1111-1111-111111111111"
EVENT_ID = "22222222-2222-2222-2222-222222222222"
TAG = f"{DOMAIN}_situation_{EVENT_ID}"
PERSON = "person.ayse"
TRACKED = {"device_trackers": ["device_tracker.phone"]}
CLIMATE_OFF = {
    "sequence": [{"service": "climate.turn_off", "target": {"entity_id": "climate.salon"}}]
}


def situation(**overrides: Any) -> dict[str, Any]:
    """The example of spec A2 — plus the occupancy state as a condition."""
    item: dict[str, Any] = {
        "situation_id": SID,
        "revision": 1,
        "key": "away_climate_on.climate.salon",
        "category": "energy",
        "title": "Ev boşken salon kliması açık",
        "description": "Evde kimse yokken salon kliması açık kalırsa haber veririm.",
        "mode": "ask",
        "can_act": True,
        "trigger": [
            {
                "platform": "state",
                "entity_id": OCCUPANCY_ENTITY_ID,
                "to": "off",
                "for": {"minutes": 10},
            }
        ],
        "condition": [
            {"condition": "state", "entity_id": OCCUPANCY_ENTITY_ID, "state": "off"},
            {
                "condition": "not",
                "conditions": [
                    {"condition": "state", "entity_id": "climate.salon", "state": "off"}
                ],
            },
        ],
        "action": CLIMATE_OFF,
        "watch_entities": ["climate.salon", OCCUPANCY_ENTITY_ID, PERSON],
        "ask_text": {
            "title": "Klima açık kaldı",
            "body": "Evde kimse yok ama salon kliması açık. Kapatmamı ister misin?",
        },
        "acted_text": {"title": "Klimayı kapattım", "body": "Kapattım."},
        "cooldown_minutes": 240,
        "night_specific": False,
    }
    item.update(overrides)
    return item


class FakeCloud:
    """The situations half of laris_insights, as far as the edge can tell."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        self._mocker = mocker
        self.situations: list[dict[str, Any]] = [situation()]
        self.etag = '"v1"'
        self.list_status = 200
        self.report_status = 200
        self.fired_status = 200
        self.fired_unreachable = False
        self.fired_answer: dict[str, Any] = self.notify()
        self.feedback_status = 200
        self.mode_status = 200
        self.mode_unreachable = False
        mocker.post(re.compile(rf"^{SITUATIONS_URL}/[^/]+/mode$"), side_effect=self._mode)
        mocker.post(
            f"{CLOUD}/v1/insights/inventory", json={"schema_version": 3, "status": "queued"}
        )
        mocker.post(f"{CLOUD}/v1/insights/observations", json={"pending_suggestions": []})
        mocker.get(SITUATIONS_URL, side_effect=self._list)
        mocker.post(f"{SITUATIONS_URL}/report", side_effect=self._report)
        mocker.post(re.compile(rf"^{SITUATIONS_URL}/[^/]+/fired$"), side_effect=self._fired)
        mocker.post(
            re.compile(rf"^{SITUATIONS_URL}/events/[^/]+/feedback$"), side_effect=self._feedback
        )

    @staticmethod
    def notify(**notification: Any) -> dict[str, Any]:
        return {
            "schema_version": 3,
            "event_id": EVENT_ID,
            "decision": "notify",
            "reason": "ok",
            "notification": {
                "kind": "ask",
                "title": "Klima açık kaldı",
                "body": "Kapatmamı ister misin?",
                "offer_standing": False,
                **notification,
            },
        }

    @classmethod
    def acted(cls) -> dict[str, Any]:
        return cls.notify(
            kind="acted", title="Klimayı kapattım", body="Evde kimse yoktu, klimayı kapattım."
        )

    @staticmethod
    def suppress(reason: str) -> dict[str, Any]:
        return {
            "schema_version": 3,
            "event_id": EVENT_ID,
            "decision": "suppress",
            "reason": reason,
            "notification": None,
        }

    def _answer(self, method: str, url: Any, status: int, json: Any = None, **kwargs: Any):
        return AiohttpClientMockResponse(method, url, status=status, json=json, **kwargs)

    async def _list(self, method: str, url: Any, data: Any):
        if self.list_status != 200:
            return self._answer(method, url, self.list_status, {})
        headers = self._mocker.mock_calls[-1][3] or {}
        if headers.get("If-None-Match") == self.etag:
            return self._answer(method, url, 304)
        return self._answer(
            method,
            url,
            200,
            {"schema_version": 3, "situations": self.situations},
            headers={"ETag": self.etag},
        )

    async def _report(self, method: str, url: Any, data: Any):
        return self._answer(method, url, self.report_status, {"schema_version": 3})

    async def _fired(self, method: str, url: Any, data: Any):
        if self.fired_unreachable:
            return AiohttpClientMockResponse(method, url, exc=ClientError("no route"))
        return self._answer(method, url, self.fired_status, self.fired_answer)

    async def _feedback(self, method: str, url: Any, data: Any):
        return self._answer(method, url, self.feedback_status, {"schema_version": 3})

    async def _mode(self, method: str, url: Any, data: Any):
        """A5 as the cloud does it: a mode change is a new revision and a new ETag."""
        if self.mode_unreachable:
            return AiohttpClientMockResponse(method, url, exc=ClientError("no route"))
        if self.mode_status != 200:
            error = {"error": {"code": "act_not_allowed", "message": "ask-only action"}}
            return self._answer(method, url, self.mode_status, error)
        situation_id = str(url).split("/")[-2]
        changed: dict[str, Any] = {}
        for index, item in enumerate(self.situations):
            if item["situation_id"] == situation_id:
                changed = {**item, "mode": data["mode"], "revision": item["revision"] + 1}
                self.situations[index] = changed
        self.etag = f'"mode-{len(self.modes)}"'
        return self._answer(method, url, 200, {"schema_version": 3, "situation": changed})

    @property
    def modes(self) -> list[tuple[str, dict]]:
        return [(url, body) for url, body, _headers in self.calls("post", "/mode")]

    def calls(self, method: str, suffix: str) -> list[tuple[str, Any, dict]]:
        """(url, body, headers) of every request whose path ends with `suffix`."""
        return [
            (str(url), data, headers or {})
            for called, url, data, headers in self._mocker.mock_calls
            if called.lower() == method and str(url).endswith(suffix)
        ]

    @property
    def lists(self) -> list[tuple[str, Any, dict]]:
        return self.calls("get", "/situations")

    @property
    def reports(self) -> list[dict]:
        return [body for _url, body, _headers in self.calls("post", "/report")]

    @property
    def fires(self) -> list[dict]:
        return [body for _url, body, _headers in self.calls("post", "/fired")]

    @property
    def feedback(self) -> list[dict]:
        return [body for _url, body, _headers in self.calls("post", "/feedback")]


@pytest.fixture(autouse=True)
def setup_harness(recorder_mock: Any, enable_custom_integrations: None) -> None:
    """Load custom_components/homapel_insights against a stub recorder."""


@pytest.fixture
def cloud(aioclient_mock: AiohttpClientMocker) -> FakeCloud:
    return FakeCloud(aioclient_mock)


@pytest.fixture
def phone(hass: HomeAssistant) -> list:
    """One Companion app; the list collects what it was sent."""
    return async_mock_service(hass, "notify", "mobile_app_phone")


@pytest.fixture
def climate_off(hass: HomeAssistant) -> list:
    return async_mock_service(hass, "climate", "turn_off")


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    """A home where Ayşe is in and the salon climate is cooling."""
    hass.states.async_set(PERSON, "home", TRACKED)
    hass.states.async_set("climate.salon", "cool")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-1234",
        data={
            CONF_API_KEY: "laris_key_1",
            CONF_CLOUD_BASE_URL: CLOUD,
            CONF_VOICE_API_BASE: "https://api.test",
            CONF_UNIT_ID: "unit-1234",
            CONF_OPT_IN: True,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _manager(hass: HomeAssistant, entry: MockConfigEntry):
    return hass.data[DOMAIN][entry.entry_id]["situations"]


async def _settle(hass: HomeAssistant) -> None:
    """Let a chain of state changes play out.

    person → occupancy entity → trigger: each link is delivered on a later turn
    of the event loop, and the frozen clock must not move in between.
    """
    for _ in range(4):
        await hass.async_block_till_done(wait_background_tasks=True)


async def _advance(hass: HomeAssistant, freezer: Any, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass, dt_util.utcnow())
    await _settle(hass)


async def _person(hass: HomeAssistant, state: str) -> None:
    hass.states.async_set(PERSON, state, TRACKED)
    await _settle(hass)


async def _everyone_leaves(hass: HomeAssistant, freezer: Any) -> None:
    """Ayşe leaves; eleven minutes later the `for: 10 min` trigger has fired."""
    await _person(hass, "not_home")
    await _advance(hass, freezer, timedelta(minutes=11))


async def _tap(hass: HomeAssistant, verb: str, event_id: str = EVENT_ID) -> None:
    hass.bus.async_fire(
        EVENT_MOBILE_APP_NOTIFICATION_ACTION, {"action": f"{DOMAIN}__{verb}::{event_id}"}
    )
    await _settle(hass)


def _asks(phone: list) -> list[dict]:
    return [call.data for call in phone if call.data.get("data", {}).get("actions")]


def _clears(phone: list) -> list[dict]:
    return [call.data for call in phone if call.data.get("message") == "clear_notification"]


def _with_button(phone: list, verb: str) -> list[dict]:
    """Notifications that carry a button of this verb."""
    return [
        call.data
        for call in phone
        if any(
            action["action"].startswith(f"{DOMAIN}__{verb}::")
            for action in call.data.get("data", {}).get("actions", [])
        )
    ]


def _store(hass: HomeAssistant, entry: MockConfigEntry):
    return hass.data[DOMAIN][entry.entry_id]["store"]


async def _leaves_again(hass: HomeAssistant, freezer: Any) -> None:
    await _person(hass, "home")
    await _everyone_leaves(hass, freezer)


def _notices(phone: list) -> list[dict]:
    return [
        call.data
        for call in phone
        if call.data.get("message") != "clear_notification"
        and not call.data.get("data", {}).get("actions")
    ]


# ── A2 / A2b: load, arm, report ──────────────────────────────────────────────
async def test_situations_are_armed_and_reported_on_setup(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    cloud.situations = [
        situation(),
        situation(
            situation_id="templated",
            trigger=[{"platform": "template", "value_template": "{{ true }}"}],
        ),
        situation(
            situation_id="unlocks",
            revision=7,
            action={"sequence": [{"service": "lock.unlock", "target": {"entity_id": "lock.door"}}]},
        ),
        situation(
            situation_id="ha-says-no",
            trigger=[{"platform": "numeric_state", "entity_id": "sensor.co2"}],
        ),
        situation(situation_id="switched-off", mode="off"),
    ]

    entry = await _setup(hass)

    assert _manager(hass, entry).armed_ids == {SID}
    [report] = cloud.reports
    assert report["schema_version"] == 3
    results = {r["situation_id"]: r for r in report["results"]}
    assert results[SID] == {"situation_id": SID, "revision": 1, "status": "armed"}
    assert results["templated"]["status"] == "invalid"
    assert "not allowed" in results["templated"]["error"]
    assert results["unlocks"]["status"] == "invalid" and results["unlocks"]["revision"] == 7
    assert "lock.unlock" in results["unlocks"]["error"]
    assert results["ha-says-no"]["status"] == "invalid"
    assert "switched-off" not in results  # not watched, and nothing wrong with it

    # Watching is not an automation: no entity, no file.
    assert hass.states.async_entity_ids("automation") == []
    assert not os.path.exists(hass.config.path("automations.yaml"))


async def test_the_list_is_asked_for_with_its_etag(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    entry = await _setup(hass)
    assert "If-None-Match" not in cloud.lists[0][2]

    await _advance(hass, freezer, timedelta(hours=1, minutes=1))

    assert cloud.lists[1][2]["If-None-Match"] == '"v1"'  # the cloud answered 304
    assert cloud.lists[1][2]["Authorization"] == "Bearer laris_key_1"
    assert len(cloud.reports) == 1  # nothing new to report
    assert _manager(hass, entry).armed_ids == {SID}


async def test_a_new_list_drops_re_arms_and_reports(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _setup(hass)
    cloud.situations = [
        situation(
            revision=2,
            trigger=[
                {
                    "platform": "state",
                    "entity_id": OCCUPANCY_ENTITY_ID,
                    "to": "off",
                    "for": {"minutes": 30},
                }
            ],
        ),
        situation(situation_id="other", mode="off"),
    ]
    cloud.etag = '"v2"'

    await _advance(hass, freezer, timedelta(hours=1, minutes=1))

    assert _manager(hass, entry).armed_ids == {SID}
    assert cloud.reports[-1]["results"] == [{"situation_id": SID, "revision": 2, "status": "armed"}]

    # The new revision is what is armed: 30 minutes, not 10.
    await _person(hass, "not_home")
    await _advance(hass, freezer, timedelta(minutes=11))
    assert cloud.fires == []
    await _advance(hass, freezer, timedelta(minutes=20))
    assert [fire["revision"] for fire in cloud.fires] == [2]

    # Switched off on the dashboard: the watcher goes.
    cloud.situations = [situation(revision=2, mode="off")]
    cloud.etag = '"v3"'
    await _advance(hass, freezer, timedelta(hours=1))
    assert _manager(hass, entry).armed_ids == set()


async def test_a_report_the_cloud_missed_is_sent_again(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    cloud.report_status = 503
    await _setup(hass)
    assert len(cloud.reports) == 1

    cloud.report_status = 200
    await _advance(hass, freezer, timedelta(hours=1, minutes=1))

    assert len(cloud.reports) == 2
    assert cloud.reports[1] == cloud.reports[0]
    await _advance(hass, freezer, timedelta(hours=1))
    assert len(cloud.reports) == 2


async def test_a_home_without_situations_is_inert(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    cloud.situations = []

    entry = await _setup(hass)
    await _everyone_leaves(hass, freezer)
    await _advance(hass, freezer, timedelta(hours=1))

    assert _manager(hass, entry).armed_ids == set()
    assert cloud.reports == [] and cloud.fires == [] and phone == []
    # The habit lane still runs, on its own wire version.
    [(_url, observations, _headers)] = cloud.calls("post", "/observations")
    assert observations["schema_version"] == 2


async def test_the_stored_list_is_armed_when_the_cloud_is_away_at_start(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    cloud.list_status = 503
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _manager(hass, entry).armed_ids == {SID}
    await _everyone_leaves(hass, freezer)
    assert len(cloud.fires) == 1


async def test_unload_stops_watching(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _setup(hass)
    await _person(hass, "not_home")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(OCCUPANCY_ENTITY_ID, "on")
    hass.states.async_set(OCCUPANCY_ENTITY_ID, "off")
    await _advance(hass, freezer, timedelta(hours=2))

    assert cloud.fires == [] and phone == []


# ── A3: fired → the ask ──────────────────────────────────────────────────────
@pytest.mark.parametrize(("language", "labels"), [("tr", ["Evet", "Hayır"]), ("en", ["Yes", "No"])])
async def test_a_fire_asks_the_cloud_and_then_the_phone(
    hass: HomeAssistant,
    cloud: FakeCloud,
    phone: list,
    freezer: Any,
    language: str,
    labels: list[str],
) -> None:
    hass.config.language = language
    await _setup(hass)

    await _person(hass, "not_home")
    await _advance(hass, freezer, timedelta(minutes=9))
    assert cloud.fires == []  # ten minutes are not over

    await _advance(hass, freezer, timedelta(minutes=2))

    [(url, fire, headers)] = cloud.calls("post", "/fired")
    assert url == f"{SITUATIONS_URL}/{SID}/fired"
    assert headers["Authorization"] == "Bearer laris_key_1"
    assert fire["schema_version"] == 3
    assert (fire["revision"], fire["mode"], fire["acted"], fire["action_ok"]) == (
        1,
        "ask",
        False,
        None,
    )
    assert dt_util.parse_datetime(fire["fired_at"]) is not None
    # The snapshot says what the devices are doing — never who is where.
    assert [(s["entity_id"], s["state"]) for s in fire["snapshot"]] == [
        ("climate.salon", "cool"),
        (OCCUPANCY_ENTITY_ID, "off"),
    ]
    assert all(dt_util.parse_datetime(s["last_changed"]) for s in fire["snapshot"])

    [ask] = _asks(phone)
    assert ask["title"] == "Klima açık kaldı"
    assert ask["message"] == "Kapatmamı ister misin?"
    assert ask["data"]["tag"] == TAG
    assert [a["title"] for a in ask["data"]["actions"]] == labels
    assert [a["action"] for a in ask["data"]["actions"]] == [
        f"{DOMAIN}__sit_yes::{EVENT_ID}",
        f"{DOMAIN}__sit_no::{EVENT_ID}",
    ]


@pytest.mark.parametrize("reason", ["cooldown", "daily_cap", "quiet_hours", "something_new"])
async def test_a_suppressed_fire_stays_quiet(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any, reason: str
) -> None:
    cloud.fired_answer = cloud.suppress(reason)
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    assert len(cloud.fires) == 1
    assert phone == [] and cloud.feedback == []


@pytest.mark.parametrize("failure", ["unreachable", 500, 404])
async def test_no_answer_from_the_cloud_means_no_ask(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any, failure: Any
) -> None:
    if failure == "unreachable":
        cloud.fired_unreachable = True
    else:
        cloud.fired_status = failure
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    assert len(cloud.fires) == 1
    assert phone == []


async def test_nothing_fires_while_a_condition_is_false(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    await _setup(hass)
    hass.states.async_set("climate.salon", "off")

    await _everyone_leaves(hass, freezer)

    assert cloud.fires == [] and phone == []


async def test_without_a_phone_the_cloud_is_not_even_asked(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    assert cloud.fires == []


async def test_a_flapping_trigger_does_not_become_a_request_each_time(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    cloud.situations = [
        situation(
            trigger=[{"platform": "state", "entity_id": "binary_sensor.motion", "to": "on"}],
            condition=[],
        )
    ]
    cloud.fired_answer = cloud.suppress("cooldown")
    await _setup(hass)

    for _ in range(5):
        hass.states.async_set("binary_sensor.motion", "on")
        hass.states.async_set("binary_sensor.motion", "off")
        await _settle(hass)
    assert len(cloud.fires) == 1

    await _advance(hass, freezer, timedelta(minutes=6))
    hass.states.async_set("binary_sensor.motion", "on")
    await _settle(hass)
    assert len(cloud.fires) == 2


async def test_a_stale_revision_makes_the_edge_fetch_the_list(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    cloud.fired_answer = cloud.suppress("stale_revision")
    await _setup(hass)
    assert len(cloud.lists) == 1

    await _everyone_leaves(hass, freezer)

    assert len(cloud.lists) == 2 and phone == []


# ── the answer (A4) ──────────────────────────────────────────────────────────
async def test_yes_runs_the_action_and_tells_the_cloud(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    entry = await _setup(hass)
    await _everyone_leaves(hass, freezer)

    await _tap(hass, "sit_yes")

    [call] = climate_off
    assert call.data["entity_id"] == ["climate.salon"]
    [(url, body, _headers)] = cloud.calls("post", "/feedback")
    assert url == f"{SITUATIONS_URL}/events/{EVENT_ID}/feedback"
    assert body == {"schema_version": 3, "action": "accepted", "executed": True}
    assert _notices(phone) == []  # nothing more to say
    # ...and the ask comes down from every other phone
    assert _clears(phone) == [{"message": "clear_notification", "data": {"tag": TAG}}]
    assert hass.data[DOMAIN][entry.entry_id]["store"].open_asks == {}

    await _tap(hass, "sit_yes")  # a second phone answers the same ask
    assert len(climate_off) == 1 and len(cloud.feedback) == 1


async def test_no_does_nothing_and_tells_the_cloud(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    await _setup(hass)
    await _everyone_leaves(hass, freezer)

    await _tap(hass, "sit_no")

    assert climate_off == []
    assert cloud.feedback == [{"schema_version": 3, "action": "rejected", "executed": False}]


async def test_the_ask_is_cleared_when_the_situation_passes(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    await _setup(hass)
    await _everyone_leaves(hass, freezer)
    assert len(_asks(phone)) == 1

    await _person(hass, "home")  # somebody came home

    assert _clears(phone) == [{"message": "clear_notification", "data": {"tag": TAG}}]
    assert cloud.feedback == [{"schema_version": 3, "action": "expired", "executed": False}]

    await _tap(hass, "sit_yes")  # a tap on a phone that had not caught up
    assert climate_off == [] and len(cloud.feedback) == 1


async def test_yes_on_a_situation_that_has_passed_does_nothing_and_says_so(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    """A `time` window closes without any state change to notice it by."""
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to("2026-12-24 22:00:00+00:00")
    lights_off = async_mock_service(hass, "light", "turn_off")
    hass.states.async_set("light.salon", "on")
    cloud.situations = [
        situation(
            trigger=[{"platform": "time", "at": "22:10:00"}],
            condition=[{"condition": "time", "after": "22:00:00", "before": "22:12:00"}],
            action={
                "sequence": [{"service": "light.turn_off", "target": {"entity_id": "light.salon"}}]
            },
            watch_entities=["light.salon"],
        )
    ]
    hass.config.language = "en"
    await _setup(hass)
    await _advance(hass, freezer, timedelta(minutes=10, seconds=30))
    assert len(_asks(phone)) == 1

    await _advance(hass, freezer, timedelta(minutes=3))  # 22:13 — the window is over
    await _tap(hass, "sit_yes")

    assert lights_off == []
    [notice] = _notices(phone)
    assert notice["title"] == "Klima açık kaldı"
    assert notice["message"] == "Things have changed since I asked, so I did nothing."
    assert notice["data"] == {"tag": TAG}
    assert cloud.feedback == [{"schema_version": 3, "action": "accepted", "executed": False}]


async def test_an_ask_nobody_answers_expires_after_twelve_hours(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    await _setup(hass)
    await _everyone_leaves(hass, freezer)

    await _advance(hass, freezer, timedelta(hours=11))
    assert _clears(phone) == [] and cloud.feedback == []

    await _advance(hass, freezer, timedelta(hours=1, minutes=5))
    assert len(_clears(phone)) == 1
    assert cloud.feedback == [{"schema_version": 3, "action": "expired", "executed": False}]


async def test_an_ask_survives_a_restart(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    entry = await _setup(hass)
    await _everyone_leaves(hass, freezer)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _tap(hass, "sit_yes")

    assert len(climate_off) == 1
    assert cloud.feedback == [{"schema_version": 3, "action": "accepted", "executed": True}]


async def test_an_ask_ends_when_its_situation_is_switched_off(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    await _setup(hass)
    await _everyone_leaves(hass, freezer)

    cloud.situations = [situation(mode="off")]
    cloud.etag = '"v2"'
    await _advance(hass, freezer, timedelta(hours=1))

    assert len(_clears(phone)) == 1
    assert cloud.feedback == [{"schema_version": 3, "action": "expired", "executed": False}]


async def test_an_answer_the_cloud_missed_is_sent_by_the_next_poll(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    await _setup(hass)
    await _everyone_leaves(hass, freezer)
    cloud.feedback_status = 503

    await _tap(hass, "sit_no")
    assert len(cloud.feedback) == 1

    cloud.feedback_status = 200
    await _advance(hass, freezer, timedelta(hours=1))
    assert cloud.feedback == [{"schema_version": 3, "action": "rejected", "executed": False}] * 2
    await _advance(hass, freezer, timedelta(hours=1))
    assert len(cloud.feedback) == 2


async def test_a_failed_action_is_said_and_reported(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    async def _refuse(call: Any) -> None:
        raise HomeAssistantError("the unit does not answer")

    hass.services.async_register("climate", "turn_off", _refuse)
    hass.config.language = "tr"
    await _setup(hass)
    await _everyone_leaves(hass, freezer)

    await _tap(hass, "sit_yes")

    assert [notice["message"] for notice in _notices(phone)] == ["Bunu yapamadım."]
    assert cloud.feedback == [{"schema_version": 3, "action": "accepted", "executed": False}]


async def test_suggestion_buttons_still_go_to_the_habit_lane(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _setup(hass)
    store = hass.data[DOMAIN][entry.entry_id]["store"]

    await _tap(hass, "reject", "0f1c0d2e-0000-0000-0000-000000000001")

    assert store.drain_feedback() == [
        {"suggestion_id": "0f1c0d2e-0000-0000-0000-000000000001", "action": "rejected"}
    ]
    assert cloud.feedback == []


async def test_the_snapshot_only_carries_what_the_inventory_names(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    """Whatever the cloud lists in `watch_entities`: a phone's sensor stays home."""
    battery = er.async_get(hass).async_get_or_create(
        "sensor",
        "mobile_app",
        "ayse-phone-battery",
        suggested_object_id="ayse_phone_battery",
        original_device_class="battery",
    )
    hass.states.async_set(battery.entity_id, "81", {"device_class": "battery"})
    hass.states.async_set("sensor.salon_temperature", "27", {"device_class": "temperature"})
    cloud.situations = [
        situation(
            watch_entities=[
                "climate.salon",
                battery.entity_id,
                PERSON,
                "device_tracker.phone",
                "sensor.salon_temperature",
                "light.does_not_exist",
            ]
        )
    ]
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    [fire] = cloud.fires
    sent = [item["entity_id"] for item in fire["snapshot"]]
    assert sent == ["climate.salon", "sensor.salon_temperature"]


async def test_yes_cannot_reach_an_entity_outside_the_inventory(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    """A hidden entity is not in the inventory, so it is never a target."""
    switched_off = async_mock_service(hass, "switch", "turn_off")
    hidden = er.async_get(hass).async_get_or_create(
        "switch",
        "demo",
        "hidden-switch",
        suggested_object_id="server_rack",
        hidden_by=er.RegistryEntryHider.USER,
    )
    hass.states.async_set(hidden.entity_id, "on")
    cloud.situations = [
        situation(
            action={
                "sequence": [
                    {"service": "switch.turn_off", "target": {"entity_id": hidden.entity_id}}
                ]
            }
        )
    ]
    hass.config.language = "en"
    await _setup(hass)
    await _everyone_leaves(hass, freezer)

    await _tap(hass, "sit_yes")

    assert switched_off == []
    assert [notice["message"] for notice in _notices(phone)] == ["I could not do that."]
    assert cloud.feedback == [{"schema_version": 3, "action": "accepted", "executed": False}]


# ── mode `act`: do it, then tell (A3) ─────────────────────────────────────────
STOP_ACTION = f"{DOMAIN}__sit_stop::{SID}"
STANDING_TAG = f"{DOMAIN}_situation_standing_{SID}"
MODE_URL = f"{SITUATIONS_URL}/{SID}/mode"


async def test_a_standing_permission_acts_first_and_then_tells(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    calls: list[Any] = []

    async def _turn_off(call: Any) -> None:
        calls.append(call)
        hass.states.async_set("climate.salon", "off")

    hass.services.async_register("climate", "turn_off", _turn_off)
    cloud.situations = [situation(mode="act")]
    cloud.fired_answer = cloud.acted()
    hass.config.language = "tr"
    entry = await _setup(hass)

    await _everyone_leaves(hass, freezer)

    [call] = calls
    assert call.data["entity_id"] == ["climate.salon"]
    [fire] = cloud.fires
    assert (fire["mode"], fire["acted"], fire["action_ok"]) == ("act", True, True)
    # the snapshot is the home as it was when the situation fired
    states = {item["entity_id"]: item["state"] for item in fire["snapshot"]}
    assert states["climate.salon"] == "cool"
    [told] = [call.data for call in phone]
    assert told == {
        "title": "Klimayı kapattım",
        "message": "Evde kimse yoktu, klimayı kapattım.",
        "data": {"tag": TAG, "actions": [{"action": STOP_ACTION, "title": "Bir daha yapma"}]},
    }
    # nothing was asked, so there is nothing to answer
    assert _store(hass, entry).open_asks == {} and cloud.feedback == []


async def test_the_home_keeps_acting_and_telling_while_the_cloud_is_away(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    cloud.situations = [situation(mode="act")]
    cloud.fired_unreachable = True
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    assert len(climate_off) == 1
    [told] = [call.data for call in phone]
    assert (told["title"], told["message"]) == ("Klimayı kapattım", "Kapattım.")
    assert told["data"]["actions"] == [{"action": STOP_ACTION, "title": "Don't do this again"}]


@pytest.mark.parametrize("reason", ["stale_revision", "mode_off", "device_access", "cooldown"])
async def test_what_was_done_is_said_whatever_the_cloud_answers(
    hass: HomeAssistant,
    cloud: FakeCloud,
    phone: list,
    climate_off: list,
    freezer: Any,
    reason: str,
) -> None:
    """The home was changed: a suppress does not make that go unsaid."""
    cloud.situations = [situation(mode="act")]
    cloud.fired_answer = cloud.suppress(reason)
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    assert len(climate_off) == 1
    assert [call.data["message"] for call in phone] == ["Kapattım."]
    # ...and a list that turned out to be stale is fetched again
    assert len(cloud.lists) == (2 if reason in ("stale_revision", "mode_off") else 1)


async def test_an_action_that_failed_is_reported_and_not_announced(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    async def _refuse(call: Any) -> None:
        raise HomeAssistantError("the unit does not answer")

    hass.services.async_register("climate", "turn_off", _refuse)
    cloud.situations = [situation(mode="act")]
    cloud.fired_answer = cloud.suppress("action_failed")
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    [fire] = cloud.fires
    assert (fire["mode"], fire["acted"], fire["action_ok"]) == ("act", True, False)
    assert phone == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"can_act": False},
        {"acted_text": None},
        {
            "action": {
                "sequence": [
                    {"service": "climate.turn_on", "target": {"entity_id": "climate.salon"}}
                ]
            }
        },
    ],
    ids=["the cloud says it may not", "nothing to tell afterwards", "an ask-only action"],
)
async def test_act_is_only_a_word_unless_the_edge_agrees(
    hass: HomeAssistant,
    cloud: FakeCloud,
    phone: list,
    climate_off: list,
    freezer: Any,
    overrides: dict[str, Any],
) -> None:
    """Mode `act` on the list is not enough: such a situation is asked about."""
    turned_on = async_mock_service(hass, "climate", "turn_on")
    cloud.situations = [situation(mode="act", **overrides)]
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    [fire] = cloud.fires
    assert (fire["mode"], fire["acted"], fire["action_ok"]) == ("ask", False, None)
    assert climate_off == [] and turned_on == []
    assert len(_with_button(phone, "sit_yes")) == 1


async def test_nothing_is_done_unasked_in_a_home_that_cannot_be_told(
    hass: HomeAssistant, cloud: FakeCloud, climate_off: list, freezer: Any
) -> None:
    cloud.situations = [situation(mode="act")]
    await _setup(hass)

    await _everyone_leaves(hass, freezer)

    assert climate_off == [] and cloud.fires == []


# ── "Don't do this again" (A5) ────────────────────────────────────────────────
async def test_dont_do_this_again_goes_back_to_asking(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    cloud.situations = [situation(mode="act")]
    cloud.fired_answer = cloud.acted()
    hass.config.language = "tr"
    entry = await _setup(hass)
    await _everyone_leaves(hass, freezer)
    phone.clear()

    await _tap(hass, "sit_stop", SID)

    assert cloud.modes == [
        (MODE_URL, {"schema_version": 3, "mode": "ask", "source": "notification"})
    ]
    [notice] = _notices(phone)
    assert notice == {
        "title": "Klimayı kapattım",
        "message": "Tamam, bundan sonra önce soracağım.",
        "data": {"tag": STANDING_TAG},
    }
    # the cloud's new list (mode ask, a new revision) is fetched and armed at once
    assert len(cloud.lists) == 2
    assert cloud.reports[-1]["results"] == [{"situation_id": SID, "revision": 2, "status": "armed"}]
    assert _store(hass, entry).mode_changes == {}

    cloud.fired_answer = cloud.notify()
    await _leaves_again(hass, freezer)

    assert len(climate_off) == 1  # only the first time, before the revoke
    assert cloud.fires[-1]["mode"] == "ask"
    assert len(_with_button(phone, "sit_yes")) == 1


async def test_a_revoke_counts_from_the_tap_even_when_the_cloud_cannot_hear_it(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    cloud.situations = [situation(mode="act")]
    cloud.fired_answer = cloud.acted()
    entry = await _setup(hass)
    await _everyone_leaves(hass, freezer)
    cloud.mode_unreachable = True
    phone.clear()

    await _tap(hass, "sit_stop", SID)

    assert [notice["message"] for notice in _notices(phone)] == [
        "OK, from now on I will ask first."
    ]
    assert _store(hass, entry).mode_changes == {SID: {"mode": "ask", "revision": 1, "send": True}}

    # The list still says `act`; the home asks all the same.
    cloud.fired_answer = cloud.notify()
    await _leaves_again(hass, freezer)
    assert len(climate_off) == 1 and cloud.fires[-1]["mode"] == "ask"

    # The next poll tells the cloud, and its new list settles it.
    cloud.mode_unreachable = False
    await _advance(hass, freezer, timedelta(hours=1))
    assert [body["mode"] for _url, body in cloud.modes] == ["ask", "ask"]
    assert _store(hass, entry).mode_changes == {}
    await _advance(hass, freezer, timedelta(hours=1))
    assert len(cloud.modes) == 2


async def test_a_revoke_the_cloud_has_not_heard_survives_a_restart(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    cloud.situations = [situation(mode="act")]
    cloud.fired_answer = cloud.acted()
    entry = await _setup(hass)
    await _everyone_leaves(hass, freezer)
    cloud.mode_unreachable = True
    await _tap(hass, "sit_stop", SID)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    cloud.fired_answer = cloud.notify()
    await _leaves_again(hass, freezer)

    assert len(climate_off) == 1 and cloud.fires[-1]["mode"] == "ask"


async def test_a_revoke_the_cloud_took_holds_until_the_list_says_so(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    """The A5 went through but the list could not be fetched: still no acting."""
    cloud.situations = [situation(mode="act")]
    cloud.fired_answer = cloud.acted()
    entry = await _setup(hass)
    await _everyone_leaves(hass, freezer)
    cloud.list_status = 503

    await _tap(hass, "sit_stop", SID)

    assert _store(hass, entry).mode_changes == {SID: {"mode": "ask", "revision": 1, "send": False}}
    cloud.fired_answer = cloud.notify()
    await _leaves_again(hass, freezer)
    assert len(climate_off) == 1 and cloud.fires[-1]["mode"] == "ask"

    cloud.list_status = 200
    await _advance(hass, freezer, timedelta(hours=1))
    assert _store(hass, entry).mode_changes == {} and len(cloud.modes) == 1


async def test_the_stop_button_of_a_situation_that_already_asks_changes_nothing(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    await _setup(hass)

    await _tap(hass, "sit_stop", SID)

    assert cloud.modes == []
    assert [notice["message"] for notice in _notices(phone)] == [
        "OK, from now on I will ask first."
    ]


@pytest.mark.parametrize("verb", ["sit_stop", "sit_always", "sit_keep"])
async def test_a_mode_button_for_a_situation_the_home_does_not_have_is_ignored(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, verb: str
) -> None:
    await _setup(hass)

    await _tap(hass, verb, "99999999-9999-9999-9999-999999999999")
    await _tap(hass, verb, "../../feedback")

    assert cloud.modes == [] and phone == []


# ── "without asking from now on?" (A3 `offer_standing`, A5) ──────────────────
async def _asked_and_said_yes(hass: HomeAssistant, cloud: FakeCloud, freezer: Any) -> Any:
    cloud.fired_answer = cloud.notify(offer_standing=True)
    entry = await _setup(hass)
    await _everyone_leaves(hass, freezer)
    await _tap(hass, "sit_yes")
    return entry


async def test_after_a_yes_the_edge_offers_a_standing_permission(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    hass.config.language = "tr"
    await _asked_and_said_yes(hass, cloud, freezer)

    assert len(climate_off) == 1
    [offer] = _with_button(phone, "sit_always")
    assert offer == {
        "title": "Klima açık kaldı",
        "message": "Bundan sonra bunu sormadan yapayım mı?",
        "data": {
            "tag": STANDING_TAG,
            "actions": [
                {"action": f"{DOMAIN}__sit_always::{SID}", "title": "Evet"},
                {"action": f"{DOMAIN}__sit_keep::{SID}", "title": "Hayır"},
            ],
        },
    }
    assert cloud.modes == []  # nothing changes before the answer


async def test_yes_to_the_offer_makes_the_situation_act_from_then_on(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    entry = await _asked_and_said_yes(hass, cloud, freezer)
    phone.clear()

    await _tap(hass, "sit_always", SID)

    assert cloud.modes == [
        (MODE_URL, {"schema_version": 3, "mode": "act", "source": "notification"})
    ]
    assert _clears(phone) == [{"message": "clear_notification", "data": {"tag": STANDING_TAG}}]
    [notice] = _notices(phone)
    assert notice["message"] == "OK, from now on I will do this without asking."
    assert notice["data"] == {"tag": STANDING_TAG}
    assert _store(hass, entry).mode_changes == {}

    cloud.fired_answer = cloud.acted()
    await _leaves_again(hass, freezer)

    assert len(climate_off) == 2
    assert (cloud.fires[-1]["mode"], cloud.fires[-1]["acted"]) == ("act", True)
    assert len(_with_button(phone, "sit_stop")) == 1


async def test_no_to_the_offer_leaves_everything_as_it_was(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    await _asked_and_said_yes(hass, cloud, freezer)
    phone.clear()

    await _tap(hass, "sit_keep", SID)

    assert cloud.modes == []
    assert [call.data for call in phone] == [
        {"message": "clear_notification", "data": {"tag": STANDING_TAG}}
    ]


async def test_the_cloud_may_refuse_a_standing_permission(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    entry = await _asked_and_said_yes(hass, cloud, freezer)
    cloud.mode_status = 409
    phone.clear()

    await _tap(hass, "sit_always", SID)

    assert len(cloud.modes) == 1
    assert [notice["message"] for notice in _notices(phone)] == [
        "I am not allowed to do this without asking, so I will keep asking."
    ]
    assert _store(hass, entry).mode_changes == {}
    cloud.fired_answer = cloud.notify()
    await _leaves_again(hass, freezer)
    assert len(climate_off) == 1 and cloud.fires[-1]["mode"] == "ask"


async def test_a_grant_the_cloud_missed_is_sent_by_the_next_poll_and_promises_nothing_before(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    entry = await _asked_and_said_yes(hass, cloud, freezer)
    cloud.mode_unreachable = True
    phone.clear()

    await _tap(hass, "sit_always", SID)

    assert _notices(phone) == []
    assert _store(hass, entry).mode_changes == {SID: {"mode": "act", "revision": 1, "send": True}}
    # Until the cloud has it, the home keeps asking.
    cloud.fired_answer = cloud.notify()
    await _leaves_again(hass, freezer)
    assert len(climate_off) == 1 and cloud.fires[-1]["mode"] == "ask"

    cloud.mode_unreachable = False
    await _advance(hass, freezer, timedelta(hours=1))
    assert [body["mode"] for _url, body in cloud.modes] == ["act", "act"]
    assert _store(hass, entry).mode_changes == {}


@pytest.mark.parametrize(
    "overrides",
    [{"can_act": False}, {"acted_text": None}],
    ids=["the cloud says it may not act", "nothing to tell afterwards"],
)
async def test_no_offer_for_a_situation_that_could_not_act_anyway(
    hass: HomeAssistant,
    cloud: FakeCloud,
    phone: list,
    climate_off: list,
    freezer: Any,
    overrides: dict[str, Any],
) -> None:
    cloud.situations = [situation(**overrides)]
    await _asked_and_said_yes(hass, cloud, freezer)

    assert len(climate_off) == 1 and _with_button(phone, "sit_always") == []
    # ...and a forged Yes to an offer that was never made goes nowhere
    await _tap(hass, "sit_always", SID)
    assert cloud.modes == []


async def test_no_offer_after_a_yes_that_did_nothing(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    cloud.fired_answer = cloud.notify(offer_standing=True)
    await _setup(hass)
    await _everyone_leaves(hass, freezer)
    hass.states.async_set("climate.salon", "off")  # somebody switched it off meanwhile
    await _settle(hass)

    await _tap(hass, "sit_yes")

    assert climate_off == [] and _with_button(phone, "sit_always") == []


# ── `homapel_insights.sync_situations` (A6) ───────────────────────────────────
async def test_sync_situations_fetches_the_list_now(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, climate_off: list, freezer: Any
) -> None:
    """The voice service's poke: no target, no data."""
    entry = await _setup(hass)
    cloud.situations = [situation(mode="act", revision=2)]
    cloud.etag = '"v2"'
    cloud.fired_answer = cloud.acted()

    await hass.services.async_call(DOMAIN, "sync_situations", blocking=True)

    assert len(cloud.lists) == 2
    assert cloud.reports[-1]["results"] == [{"situation_id": SID, "revision": 2, "status": "armed"}]
    await _everyone_leaves(hass, freezer)
    assert len(climate_off) == 1  # the change took effect without waiting for the poll

    await hass.services.async_call(DOMAIN, "sync_situations", blocking=True)
    assert cloud.lists[-1][2]["If-None-Match"] == '"v2"'

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not hass.services.has_service(DOMAIN, "sync_situations")


# ── the safe-action check before every execution (§6) ────────────────────────
def _calls(service: str, entity_id: str, **extra: Any) -> dict[str, Any]:
    return {"sequence": [{"service": service, "target": {"entity_id": entity_id}, **extra}]}


async def test_the_executor_refuses_what_the_table_does_not_list(hass: HomeAssistant) -> None:
    unlocked = async_mock_service(hass, "lock", "unlock")
    turned_off = async_mock_service(hass, "light", "turn_off")
    hass.states.async_set("lock.door", "locked")
    hass.states.async_set("light.salon", "on")

    assert not await execute_situation_action(
        hass, SID, _calls("lock.unlock", "lock.door"), mode="ask"
    )
    assert not await execute_situation_action(
        hass,
        SID,
        {"sequence": [{"service": "light.turn_off", "target": {"area_id": "salon"}}]},
        mode="ask",
    )
    assert not await execute_situation_action(
        hass, SID, _calls("light.turn_off", "light.salon", data={"entity_id": "all"}), mode="ask"
    )
    # one bad step refuses the whole action — nothing of it runs
    assert not await execute_situation_action(
        hass,
        SID,
        {
            "sequence": [
                {"service": "light.turn_off", "target": {"entity_id": "light.salon"}},
                {"service": "lock.unlock", "target": {"entity_id": "lock.door"}},
            ]
        },
        mode="ask",
    )

    assert unlocked == [] and turned_off == []


async def test_switching_on_runs_on_a_yes_but_never_unasked(hass: HomeAssistant) -> None:
    turned_on = async_mock_service(hass, "light", "turn_on")
    hass.states.async_set("light.salon", "off")
    action = _calls("light.turn_on", "light.salon", data={"brightness_pct": 40})

    assert not await execute_situation_action(hass, SID, action, mode="act")
    assert turned_on == []

    assert await execute_situation_action(hass, SID, action, mode="ask")
    [call] = turned_on
    assert call.data == {"brightness_pct": 40, "entity_id": ["light.salon"]}


async def test_a_safe_action_may_run_in_either_mode(hass: HomeAssistant) -> None:
    closed = async_mock_service(hass, "cover", "close_cover")
    hass.states.async_set("cover.garage", "open", {"device_class": "garage"})

    assert await execute_situation_action(
        hass, SID, _calls("cover.close_cover", "cover.garage"), mode="act"
    )
    assert await execute_situation_action(
        hass, SID, _calls("cover.close_cover", "cover.garage"), mode="ask"
    )
    assert len(closed) == 2


async def test_a_garage_door_is_never_opened(hass: HomeAssistant) -> None:
    opened = async_mock_service(hass, "cover", "open_cover")
    hass.states.async_set("cover.garage", "closed", {"device_class": "garage"})
    hass.states.async_set("cover.blind", "closed", {"device_class": "blind"})

    assert not await execute_situation_action(
        hass, SID, _calls("cover.open_cover", "cover.garage"), mode="ask"
    )
    assert opened == []
    assert await execute_situation_action(
        hass, SID, _calls("cover.open_cover", "cover.blind"), mode="ask"
    )
    assert len(opened) == 1


async def test_a_target_that_does_not_exist_is_refused(hass: HomeAssistant) -> None:
    turned_off = async_mock_service(hass, "light", "turn_off")

    assert not await execute_situation_action(
        hass, SID, _calls("light.turn_off", "light.gone"), mode="ask"
    )
    assert turned_off == []


async def test_a_target_outside_the_known_entities_is_refused(hass: HomeAssistant) -> None:
    turned_off = async_mock_service(hass, "light", "turn_off")
    hass.states.async_set("light.salon", "on")
    hass.states.async_set("light.other", "on")
    action = {
        "sequence": [
            {"service": "light.turn_off", "target": {"entity_id": ["light.salon", "light.other"]}}
        ]
    }

    assert not await execute_situation_action(
        hass, SID, action, mode="ask", known_entities={"light.salon"}
    )
    assert turned_off == []
    assert await execute_situation_action(
        hass, SID, action, mode="ask", known_entities={"light.salon", "light.other"}
    )
    assert len(turned_off) == 1


# ── notices: something Laris can only tell about (§15) ───────────────────────
NID = "33333333-3333-3333-3333-333333333333"
NOTICE_TAG = f"{DOMAIN}_situation_notice_{NID}"
NOTICE_MODE_URL = f"{SITUATIONS_URL}/{NID}/mode"
MUTE_ACTION = f"{DOMAIN}__sit_mute::{NID}"
WINDOW = "binary_sensor.salon_penceresi"
DOOR = "binary_sensor.dis_kapi"
OPENINGS = [WINDOW, DOOR]
TOLD_TITLE = "Ev boşken açık kalan var"
TOLD = "Evde kimse yok; salon penceresi açık."


def notice(**overrides: Any) -> dict[str, Any]:
    """ "Nobody is home and a window or the door is open": nothing can close them."""
    item: dict[str, Any] = {
        "situation_id": NID,
        "revision": 1,
        "key": "away_opening_open",
        "category": "security",
        "type": "notice",
        "title": "Ev boşken açık pencere ya da kapı",
        "description": "Evde kimse yokken bir pencere ya da kapı açıksa haber veririm.",
        "mode": "ask",
        "can_act": False,
        "cannot_act_reason": "no_action",
        "trigger": [
            {
                "platform": "state",
                "entity_id": OCCUPANCY_ENTITY_ID,
                "to": "off",
                "for": {"minutes": 10},
            },
            {"platform": "state", "entity_id": OPENINGS, "to": "on"},
        ],
        "condition": [
            {"condition": "state", "entity_id": OCCUPANCY_ENTITY_ID, "state": "off"},
            {"condition": "state", "entity_id": OPENINGS, "state": "on", "match": "any"},
        ],
        "action": None,
        "watch_entities": [*OPENINGS, OCCUPANCY_ENTITY_ID],
        "ask_text": {
            "title": TOLD_TITLE,
            "body": "Evde kimse yok ama bir pencere ya da kapı açık.",
        },
        "acted_text": None,
        "cooldown_minutes": 240,
        "night_specific": False,
    }
    item.update(overrides)
    return item


def _told(**notification: Any) -> dict[str, Any]:
    """The cloud's answer to a notice that fired: it names what is open."""
    return FakeCloud.notify(**{"kind": "notice", "title": TOLD_TITLE, "body": TOLD, **notification})


def _opening(hass: HomeAssistant, entity_id: str, state: str) -> None:
    device_class = "window" if entity_id == WINDOW else "door"
    hass.states.async_set(entity_id, state, {"device_class": device_class})


async def _notice_home(hass: HomeAssistant, cloud: FakeCloud, *items: dict) -> MockConfigEntry:
    """A home whose salon window is open, and a cloud that has a notice for it."""
    _opening(hass, WINDOW, "on")
    _opening(hass, DOOR, "off")
    cloud.situations = list(items) or [notice()]
    cloud.fired_answer = _told()
    return await _setup(hass)


def _tells(phone: list) -> list[dict]:
    return _with_button(phone, "sit_mute")


@pytest.fixture
def action_path(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every way from a situation to running something. A notice must reach none."""
    reached: list[str] = []

    def _spy(name: str) -> None:
        real = getattr(situations_module, name)

        def _reached(*args: Any, **kwargs: Any) -> Any:
            reached.append(name)
            return real(*args, **kwargs)

        monkeypatch.setattr(situations_module, name, _reached)

    for name in ("check_situation_action", "execute_situation_action", "deliver_standing_offer"):
        _spy(name)
    return reached


async def test_a_notice_is_armed_and_reported_like_any_situation(
    hass: HomeAssistant, cloud: FakeCloud
) -> None:
    entry = await _notice_home(
        hass,
        cloud,
        situation(),
        notice(),
        notice(situation_id="from-the-future", revision=4, type="reminder"),
        notice(situation_id="with-an-action", action=CLIMATE_OFF),
        notice(situation_id="switched-off", mode="off"),
    )

    assert _manager(hass, entry).armed_ids == {SID, NID}
    [report] = cloud.reports
    results = {r["situation_id"]: r for r in report["results"]}
    assert results[SID]["status"] == "armed"
    assert results[NID] == {"situation_id": NID, "revision": 1, "status": "armed"}
    assert results["from-the-future"]["status"] == "invalid"
    assert results["from-the-future"]["revision"] == 4
    assert "unknown situation type" in results["from-the-future"]["error"]
    assert results["with-an-action"]["status"] == "invalid"
    assert "switched-off" not in results


@pytest.mark.parametrize(
    ("language", "label"), [("tr", "Bir daha bildirme"), ("en", "Don't tell me again")]
)
async def test_a_notice_that_fires_is_told_with_the_clouds_words_and_one_button(
    hass: HomeAssistant,
    cloud: FakeCloud,
    phone: list,
    freezer: Any,
    action_path: list,
    language: str,
    label: str,
) -> None:
    hass.config.language = language
    entry = await _notice_home(hass, cloud)

    await _everyone_leaves(hass, freezer)

    [(url, fire, _headers)] = cloud.calls("post", "/fired")
    assert url == f"{SITUATIONS_URL}/{NID}/fired"
    assert fire["schema_version"] == 3
    assert (fire["revision"], fire["mode"], fire["acted"], fire["action_ok"]) == (
        1,
        "ask",
        False,
        None,
    )
    # What the cloud names the open ones from.
    assert [(s["entity_id"], s["state"]) for s in fire["snapshot"]] == [
        (WINDOW, "on"),
        (DOOR, "off"),
        (OCCUPANCY_ENTITY_ID, "off"),
    ]
    # The cloud's sentence, not the list's — and nothing to say Yes or No to.
    assert [call.data for call in phone] == [
        {
            "title": TOLD_TITLE,
            "message": TOLD,
            "data": {"tag": NOTICE_TAG, "actions": [{"action": MUTE_ACTION, "title": label}]},
        }
    ]
    assert _store(hass, entry).open_notices[NID]["event_id"] == EVENT_ID
    assert cloud.feedback == [] and cloud.modes == []
    assert action_path == []


@pytest.mark.parametrize("answer", ["unreachable", 500, "suppressed", "an ask"])
async def test_a_notice_stays_quiet_unless_the_cloud_says_tell(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any, answer: Any
) -> None:
    entry = await _notice_home(hass, cloud)
    if answer == "unreachable":
        cloud.fired_unreachable = True
    elif answer == 500:
        cloud.fired_status = 500
    elif answer == "suppressed":
        cloud.fired_answer = cloud.suppress("daily_cap")
    else:
        cloud.fired_answer = cloud.notify()  # a Yes / No question about nothing

    await _everyone_leaves(hass, freezer)

    assert len(cloud.fires) == 1
    assert phone == [] and cloud.feedback == []
    assert _store(hass, entry).open_notices == {}


async def test_a_notice_is_not_told_in_a_home_without_a_phone(
    hass: HomeAssistant, cloud: FakeCloud, freezer: Any
) -> None:
    await _notice_home(hass, cloud)

    await _everyone_leaves(hass, freezer)

    assert cloud.fires == []


@pytest.mark.parametrize("how", ["the window is closed", "somebody comes home"])
async def test_a_notice_is_taken_down_when_it_stops_being_true(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any, how: str
) -> None:
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)
    phone.clear()

    if how == "the window is closed":
        _opening(hass, WINDOW, "off")
        await _settle(hass)
    else:
        await _person(hass, "home")

    assert [call.data for call in phone] == [
        {"message": "clear_notification", "data": {"tag": NOTICE_TAG}}
    ]
    assert _store(hass, entry).open_notices == {}
    assert cloud.feedback == []  # there is no A4 for a notice


async def test_a_notice_stays_up_for_as_long_as_it_is_true(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    """An ask is over after twelve hours; an open window is still an open window."""
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)

    await _advance(hass, freezer, timedelta(hours=13))
    assert _clears(phone) == [] and NID in _store(hass, entry).open_notices

    _opening(hass, WINDOW, "off")
    await _settle(hass)
    assert len(_clears(phone)) == 1 and cloud.feedback == []


async def test_a_newer_notice_replaces_the_older_one(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)

    _opening(hass, DOOR, "on")  # right away: too soon to call the cloud again
    await _settle(hass)
    assert len(cloud.fires) == 1

    _opening(hass, DOOR, "off")
    await _advance(hass, freezer, timedelta(minutes=6))
    newer = "55555555-5555-5555-5555-555555555555"
    cloud.fired_answer = {**_told(body="Evde kimse yok; salon penceresi ve dış kapı açık.")}
    cloud.fired_answer["event_id"] = newer
    _opening(hass, DOOR, "on")
    await _settle(hass)

    assert len(cloud.fires) == 2
    assert [s["state"] for s in cloud.fires[-1]["snapshot"]] == ["on", "on", "off"]
    first, second = _tells(phone)
    assert first["data"]["tag"] == second["data"]["tag"] == NOTICE_TAG  # same place on the phone
    assert second["message"] == "Evde kimse yok; salon penceresi ve dış kapı açık."
    assert _clears(phone) == []
    assert _store(hass, entry).open_notices[NID]["event_id"] == newer


async def test_a_notice_that_is_up_survives_a_restart(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _clears(phone) == []

    _opening(hass, WINDOW, "off")
    await _settle(hass)

    assert _clears(phone) == [{"message": "clear_notification", "data": {"tag": NOTICE_TAG}}]


async def test_a_notice_ends_when_it_is_switched_off_elsewhere(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)

    cloud.situations = [notice(mode="off", revision=2)]  # on the dashboard, or by voice
    cloud.etag = '"v2"'
    await _advance(hass, freezer, timedelta(hours=1))

    assert _clears(phone) == [{"message": "clear_notification", "data": {"tag": NOTICE_TAG}}]
    assert _manager(hass, entry).armed_ids == set() and cloud.feedback == []


@pytest.mark.parametrize(
    ("language", "said"),
    [
        ("tr", "Tamam, bunu bir daha bildirmeyeceğim."),
        ("en", "OK, I won't tell you about this again."),
    ],
)
async def test_dont_tell_me_again_switches_the_notice_off(
    hass: HomeAssistant,
    cloud: FakeCloud,
    phone: list,
    freezer: Any,
    action_path: list,
    language: str,
    said: str,
) -> None:
    hass.config.language = language
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)
    phone.clear()

    await _tap(hass, "sit_mute", NID)

    assert cloud.modes == [
        (NOTICE_MODE_URL, {"schema_version": 3, "mode": "off", "source": "notification"})
    ]
    # In the notice's place, on every phone.
    assert [call.data for call in phone] == [
        {"title": TOLD_TITLE, "message": said, "data": {"tag": NOTICE_TAG}}
    ]
    store = _store(hass, entry)
    assert store.mode_changes == {} and store.open_notices == {}  # the new list says `off`
    assert _manager(hass, entry).armed_ids == set()

    await _leaves_again(hass, freezer)

    assert len(cloud.fires) == 1 and len(phone) == 1
    assert cloud.feedback == [] and action_path == []


async def test_dont_tell_me_again_counts_from_the_tap_even_when_the_cloud_cannot_hear_it(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)
    cloud.mode_unreachable = True
    phone.clear()

    await _tap(hass, "sit_mute", NID)

    assert [call.data["message"] for call in phone] == ["OK, I won't tell you about this again."]
    assert _store(hass, entry).mode_changes == {NID: {"mode": "off", "revision": 1, "send": True}}

    # The list still says "tell"; the home keeps quiet all the same.
    await _leaves_again(hass, freezer)
    assert len(cloud.fires) == 1 and _tells(phone) == []

    # The next poll tells the cloud, and its new list settles it.
    cloud.mode_unreachable = False
    await _advance(hass, freezer, timedelta(hours=1))
    assert [body["mode"] for _url, body in cloud.modes] == ["off", "off"]
    assert _store(hass, entry).mode_changes == {}
    assert _manager(hass, entry).armed_ids == set()
    await _advance(hass, freezer, timedelta(hours=1))
    assert len(cloud.modes) == 2


async def test_a_mute_the_cloud_has_not_heard_survives_a_restart(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)
    cloud.mode_unreachable = True
    await _tap(hass, "sit_mute", NID)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _leaves_again(hass, freezer)

    assert len(cloud.fires) == 1 and len(_tells(phone)) == 1


async def test_a_mute_the_cloud_took_holds_until_the_list_says_so(
    hass: HomeAssistant, cloud: FakeCloud, phone: list, freezer: Any
) -> None:
    """The A5 went through but the list could not be fetched: still not told."""
    entry = await _notice_home(hass, cloud)
    await _everyone_leaves(hass, freezer)
    cloud.list_status = 503

    await _tap(hass, "sit_mute", NID)

    assert _store(hass, entry).mode_changes == {NID: {"mode": "off", "revision": 1, "send": False}}
    await _leaves_again(hass, freezer)
    assert len(cloud.fires) == 1

    cloud.list_status = 200
    await _advance(hass, freezer, timedelta(hours=1))
    assert _store(hass, entry).mode_changes == {} and len(cloud.modes) == 1


async def test_the_mute_button_of_a_notice_that_is_already_off_changes_nothing(
    hass: HomeAssistant, cloud: FakeCloud, phone: list
) -> None:
    await _notice_home(hass, cloud, notice(mode="off"))

    await _tap(hass, "sit_mute", NID)  # a phone that had not caught up

    assert cloud.modes == []
    assert [call.data["message"] for call in phone] == ["OK, I won't tell you about this again."]


@pytest.mark.parametrize(
    ("verb", "target"),
    [
        ("sit_stop", NID),
        ("sit_always", NID),
        ("sit_keep", NID),
        ("sit_yes", EVENT_ID),
        ("sit_no", EVENT_ID),
        ("sit_yes", NID),
        ("sit_mute", SID),  # an offer is not switched off from a notification
        ("sit_mute", "99999999-9999-9999-9999-999999999999"),
        ("sit_mute", "../../feedback"),
    ],
)
async def test_a_button_that_does_not_belong_is_ignored(
    hass: HomeAssistant,
    cloud: FakeCloud,
    phone: list,
    climate_off: list,
    freezer: Any,
    verb: str,
    target: str,
) -> None:
    """A notice has one button, and no other situation has that one.

    The offer next to it fires too and the cloud (wrongly) answers it with a
    notice: an offer is never told as one.
    """
    entry = await _notice_home(hass, cloud, situation(), notice())
    await _everyone_leaves(hass, freezer)
    assert len(cloud.fires) == 2 and len(phone) == 1 and len(_tells(phone)) == 1
    phone.clear()

    await _tap(hass, verb, target)

    assert cloud.modes == [] and cloud.feedback == []
    assert phone == [] and climate_off == []
    assert NID in _store(hass, entry).open_notices


async def test_a_notice_is_only_ever_told_whatever_the_list_and_the_cloud_say(
    hass: HomeAssistant,
    cloud: FakeCloud,
    phone: list,
    climate_off: list,
    freezer: Any,
    action_path: list,
) -> None:
    """A list that calls a notice `act`, and an answer that offers a standing permission."""
    await _notice_home(
        hass,
        cloud,
        notice(mode="act", can_act=True, acted_text={"title": "x", "body": "Kapattım."}),
    )
    cloud.fired_answer = _told(offer_standing=True)

    await _everyone_leaves(hass, freezer)
    for verb, target in (("sit_yes", EVENT_ID), ("sit_always", NID), ("sit_stop", NID)):
        await _tap(hass, verb, target)

    [fire] = cloud.fires
    assert (fire["mode"], fire["acted"], fire["action_ok"]) == ("ask", False, None)
    assert len(phone) == 1 and len(_tells(phone)) == 1
    assert cloud.modes == [] and cloud.feedback == []
    assert climate_off == [] and action_path == []
