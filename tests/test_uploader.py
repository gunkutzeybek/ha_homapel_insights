"""Upload/feedback auth failures are surfaced, not logged.

401 hands the customer a reauth flow (HA renders it as a repair); 403 raises the
`unit_not_active` repair issue. Both go away on the next successful call.
"""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import ClientError
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.homapel_insights.const import (
    CONF_API_KEY,
    CONF_CLOUD_BASE_URL,
    CONF_OPT_IN,
    CONF_UNIT_ID,
    CONF_VOICE_API_BASE,
    DOMAIN,
    FEEDBACK_ACCEPTED,
    ISSUE_UNIT_NOT_ACTIVE,
    SCHEMA_VERSION,
)
from custom_components.homapel_insights.uploader import InsightsUploader

API_KEY = "laris_key_1"
CLOUD_BASE_URL = "https://insights.test"
OBSERVATIONS_URL = f"{CLOUD_BASE_URL}/v1/insights/observations"
FEEDBACK_URL = f"{CLOUD_BASE_URL}/v1/insights/feedback"
INVENTORY_URL = f"{CLOUD_BASE_URL}/v1/insights/inventory"
SITUATIONS_URL = f"{CLOUD_BASE_URL}/v1/insights/situations"
SITUATION_ID = "11111111-1111-1111-1111-111111111111"
EVENT_ID = "22222222-2222-2222-2222-222222222222"
FIRED_URL = f"{SITUATIONS_URL}/{SITUATION_ID}/fired"
EVENT_FEEDBACK_URL = f"{SITUATIONS_URL}/events/{EVENT_ID}/feedback"
SUGGESTION_ID = "0f1c0d2e-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def setup_harness(recorder_mock: Any, enable_custom_integrations: None) -> None:
    """Load custom_components/homapel_insights against a stub recorder."""


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="unit-1234",
        data={
            CONF_API_KEY: API_KEY,
            CONF_CLOUD_BASE_URL: CLOUD_BASE_URL,
            CONF_VOICE_API_BASE: "https://api.test",
            CONF_UNIT_ID: "unit-1234",
            CONF_OPT_IN: True,
        },
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    return entry


@pytest.fixture
def uploader(hass: HomeAssistant, entry: MockConfigEntry) -> InsightsUploader:
    return InsightsUploader(
        hass=hass,
        session=async_get_clientsession(hass),
        base_url=CLOUD_BASE_URL,
        api_key=API_KEY,
        entry=entry,
    )


def not_active_issue(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"{ISSUE_UNIT_NOT_ACTIVE}_{entry.entry_id}"
    )


def error(code: str) -> dict[str, Any]:
    return {"detail": {"error": {"code": code, "message": code}}}


async def test_upload_returns_pending_suggestions(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, uploader: InsightsUploader
) -> None:
    aioclient_mock.post(OBSERVATIONS_URL, json={"pending_suggestions": [{"a": 1}]})

    assert await uploader.upload({"observations": []}) == [{"a": 1}]
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == f"Bearer {API_KEY}"


async def test_feedback_posts_the_current_schema_version(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, uploader: InsightsUploader
) -> None:
    aioclient_mock.post(FEEDBACK_URL, json={})

    await uploader.send_feedback(SUGGESTION_ID, FEEDBACK_ACCEPTED)

    assert aioclient_mock.mock_calls[0][2] == {
        "schema_version": SCHEMA_VERSION,
        "suggestion_id": SUGGESTION_ID,
        "action": FEEDBACK_ACCEPTED,
    }


async def test_401_starts_a_reauth_flow(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    entry: MockConfigEntry,
) -> None:
    aioclient_mock.post(OBSERVATIONS_URL, status=401, json=error("invalid_api_key"))

    assert await uploader.upload({"observations": []}) == []
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(
        DOMAIN, match_context={"source": SOURCE_REAUTH}
    )
    assert len(flows) == 1
    assert not_active_issue(hass, entry) is None


async def test_403_raises_the_subscription_issue(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    entry: MockConfigEntry,
) -> None:
    aioclient_mock.post(OBSERVATIONS_URL, status=403, json=error("unit_not_active"))

    assert await uploader.upload({"observations": []}) == []

    issue = not_active_issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == ISSUE_UNIT_NOT_ACTIVE
    assert issue.severity is ir.IssueSeverity.ERROR


async def test_a_successful_upload_clears_the_issue(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    entry: MockConfigEntry,
) -> None:
    aioclient_mock.post(OBSERVATIONS_URL, status=403, json=error("unit_not_active"))
    await uploader.upload({"observations": []})
    assert not_active_issue(hass, entry) is not None

    aioclient_mock.clear_requests()
    aioclient_mock.post(OBSERVATIONS_URL, json={"pending_suggestions": []})
    await uploader.upload({"observations": []})

    assert not_active_issue(hass, entry) is None


async def test_a_foreign_suggestion_is_not_a_subscription_problem(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    entry: MockConfigEntry,
) -> None:
    """/feedback 403s a suggestion owned by another unit — that says nothing
    about this unit's subscription."""
    aioclient_mock.post(FEEDBACK_URL, status=403, json=error("not_your_suggestion"))

    await uploader.send_feedback(SUGGESTION_ID, FEEDBACK_ACCEPTED)

    assert not_active_issue(hass, entry) is None


# --- inventory (LARIS_SITUATIONS_SPEC.md §4 A1) -------------------------------


async def test_inventory_upload_returns_the_cloud_status(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, uploader: InsightsUploader
) -> None:
    aioclient_mock.post(INVENTORY_URL, json={"schema_version": 3, "status": "unchanged"})
    body = {"schema_version": 3, "inventory_hash": "abc", "entities": []}

    assert await uploader.upload_inventory(body) == "unchanged"

    assert aioclient_mock.mock_calls[0][2] == body
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == f"Bearer {API_KEY}"


@pytest.mark.parametrize("status", [404, 500])
async def test_a_failed_inventory_upload_reports_nothing_sent(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    entry: MockConfigEntry,
    status: int,
) -> None:
    aioclient_mock.post(INVENTORY_URL, status=status, json={})

    assert await uploader.upload_inventory({"schema_version": 3}) is None
    # Neither a missing route nor a server error is a subscription problem.
    assert not_active_issue(hass, entry) is None


async def test_inventory_403_raises_the_subscription_issue(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    entry: MockConfigEntry,
) -> None:
    aioclient_mock.post(INVENTORY_URL, status=403, json=error("unit_not_active"))

    assert await uploader.upload_inventory({"schema_version": 3}) is None
    assert not_active_issue(hass, entry) is not None


# --- situations (LARIS_SITUATIONS_SPEC.md §4 A2–A4) ---------------------------


async def test_situations_are_fetched_with_the_etag_they_came_with(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, uploader: InsightsUploader
) -> None:
    body = {"schema_version": 3, "situations": []}
    aioclient_mock.get(SITUATIONS_URL, json=body, headers={"ETag": '"v7"'})

    fetch = await uploader.fetch_situations(None)

    assert (fetch.ok, fetch.not_modified, fetch.body, fetch.etag) == (True, False, body, '"v7"')
    assert "If-None-Match" not in aioclient_mock.mock_calls[0][3]

    aioclient_mock.clear_requests()
    aioclient_mock.get(SITUATIONS_URL, status=304)
    fetch = await uploader.fetch_situations('"v7"')

    assert (fetch.ok, fetch.not_modified) == (True, True)
    assert aioclient_mock.mock_calls[0][3]["If-None-Match"] == '"v7"'
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == f"Bearer {API_KEY}"


@pytest.mark.parametrize("failure", [404, 500, "unreachable", "not json"])
async def test_a_failed_situations_fetch_keeps_what_the_edge_has(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    entry: MockConfigEntry,
    failure: Any,
) -> None:
    if failure == "unreachable":
        aioclient_mock.get(SITUATIONS_URL, exc=ClientError("no route"))
    elif failure == "not json":
        aioclient_mock.get(SITUATIONS_URL, json=["a list"])
    else:
        aioclient_mock.get(SITUATIONS_URL, status=failure, json={})

    fetch = await uploader.fetch_situations(None)

    assert not fetch.ok and not fetch.not_modified
    assert not_active_issue(hass, entry) is None


async def test_situations_auth_failures_are_surfaced_like_the_others(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    entry: MockConfigEntry,
) -> None:
    aioclient_mock.get(SITUATIONS_URL, status=403, json=error("unit_not_active"))
    assert not (await uploader.fetch_situations(None)).ok
    assert not_active_issue(hass, entry) is not None

    aioclient_mock.clear_requests()
    aioclient_mock.get(SITUATIONS_URL, status=401, json=error("invalid_api_key"))
    assert not (await uploader.fetch_situations(None)).ok
    await hass.async_block_till_done()
    assert any(
        flow["context"]["source"] == SOURCE_REAUTH
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    )


async def test_fired_and_report_and_feedback_are_version_3(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, uploader: InsightsUploader
) -> None:
    answer = {"schema_version": 3, "event_id": EVENT_ID, "decision": "suppress"}
    aioclient_mock.post(FIRED_URL, json=answer)
    aioclient_mock.post(f"{SITUATIONS_URL}/report", json={"schema_version": 3})
    aioclient_mock.post(EVENT_FEEDBACK_URL, json={"schema_version": 3})

    assert await uploader.situation_fired(SITUATION_ID, {"revision": 1}) == answer
    assert await uploader.report_situations([{"situation_id": SITUATION_ID}])
    assert await uploader.situation_feedback(EVENT_ID, "accepted", True)

    assert [call[2] for call in aioclient_mock.mock_calls] == [
        {"schema_version": 3, "revision": 1},
        {"schema_version": 3, "results": [{"situation_id": SITUATION_ID}]},
        {"schema_version": 3, "action": "accepted", "executed": True},
    ]
    assert SCHEMA_VERSION == 2  # the habit lane is untouched


@pytest.mark.parametrize("failure", [404, 409, 500, "unreachable"])
async def test_a_fire_without_a_usable_answer_is_none(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    failure: Any,
) -> None:
    if failure == "unreachable":
        aioclient_mock.post(FIRED_URL, exc=ClientError("no route"))
    else:
        aioclient_mock.post(FIRED_URL, status=failure, json=error("situation_not_found"))

    assert await uploader.situation_fired(SITUATION_ID, {"revision": 1}) is None


@pytest.mark.parametrize(
    ("failure", "delivered"),
    [
        (200, True),
        # the cloud does not know the event: saying it again cannot help
        (404, True),
        (422, True),
        # these say nothing about the answer itself: keep it for the next poll
        (500, False),
        (503, False),
        (401, False),
        (403, False),
        (429, False),
        ("unreachable", False),
    ],
)
async def test_which_answers_are_worth_sending_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    failure: Any,
    delivered: bool,
) -> None:
    if failure == "unreachable":
        aioclient_mock.post(EVENT_FEEDBACK_URL, exc=ClientError("no route"))
    else:
        aioclient_mock.post(EVENT_FEEDBACK_URL, status=failure, json={})

    assert await uploader.situation_feedback(EVENT_ID, "rejected", False) is delivered


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        (200, "done"),
        (409, "refused"),
        (404, "dropped"),
        (422, "dropped"),
        (500, "retry"),
        (503, "retry"),
        (401, "retry"),
        (403, "retry"),
        (429, "retry"),
        ("unreachable", "retry"),
    ],
)
async def test_how_the_cloud_took_a_mode_change(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    uploader: InsightsUploader,
    answer: Any,
    outcome: str,
) -> None:
    """Spec A5. `act_not_allowed` is a 409; only what may still work is retried."""
    url = f"{SITUATIONS_URL}/{SITUATION_ID}/mode"
    if answer == "unreachable":
        aioclient_mock.post(url, exc=ClientError("no route"))
    elif answer == 200:
        aioclient_mock.post(url, json={"schema_version": 3, "situation": {"mode": "ask"}})
    else:
        aioclient_mock.post(url, status=answer, json=error("act_not_allowed"))

    assert await uploader.set_situation_mode(SITUATION_ID, "ask") == outcome

    assert aioclient_mock.mock_calls[0][2] == {
        "schema_version": 3,
        "mode": "ask",
        "source": "notification",
    }
