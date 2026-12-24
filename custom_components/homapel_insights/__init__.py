"""Laris Insights — edge integration.

Periodic loop: read recorder history → roll up into per-entity EntityWindows →
privacy minimization → upload aggregated observations → deliver any returned
suggestions as notifications. The edge is the senses, not the brain: it ships
aggregated observations, never raw telemetry and never edge-side verdicts. The
cloud LLM does all the deciding.

Laris Situations (LARIS_SITUATIONS_SPEC.md) adds the "what is happening now"
lane on top: the `binary_sensor.laris_home_occupied` entity (household occupancy
from `person` entities), the inventory upload (what the home has, sent when it
changes), and the situations the cloud authors from it — watched here with HA's
own trigger machinery, asked about on the phone, acted on after a Yes — or, where
the household gave a standing permission, without asking and then told
(`situations.py`). A home whose cloud returns no situations runs none of that.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .analysis.privacy import apply_privacy
from .collector import collect_windows
from .const import (
    ACTION_PREFIX,
    ACTION_SEPARATOR,
    BTN_ACCEPT,
    BTN_REJECT,
    CONF_API_KEY,
    CONF_CLOUD_BASE_URL,
    CONF_OPT_IN,
    CONF_UNIT_ID,
    CONF_VOICE_API_BASE,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_VOICE_API_BASE,
    DOMAIN,
    EVENT_MOBILE_APP_NOTIFICATION_ACTION,
    FEEDBACK_ACCEPTED,
    FEEDBACK_REJECTED,
    ISSUE_UNIT_NOT_ACTIVE,
    SERVICE_SYNC_SITUATIONS,
    SERVICE_UPLOAD_TEST_SIGNAL,
    SIGNAL_OPTIONS_UPDATED,
    SITUATION_MODE_VERBS,
    SITUATION_VERBS,
)
from .contracts import build_observation_upload_request, build_observation_window
from .delivery import deliver_suggestions
from .executor import execute_accepted_action
from .household import excluded_persons
from .inventory import InventoryReporter
from .situations import SituationManager
from .storage import InsightsStore
from .uploader import InsightsUploader
from .voice_api import VoiceApiError, VoiceAuthError, async_get_unit_status

_LOGGER = logging.getLogger(__name__)

# How far back each tick reads history. Wider than the poll interval so a missed
# tick doesn't lose coverage; the cloud upserts one row per entity, so the
# overlapping re-uploads self-dedupe.
_HISTORY_LOOKBACK = timedelta(days=14)

PLATFORMS = [Platform.BINARY_SENSOR]


async def _async_ensure_unit_id(
    hass: HomeAssistant, entry: ConfigEntry, session: ClientSession
) -> None:
    """Backfill `unit_id` on entries created before the config flow stored it.

    Those entries are keyed on the api_key itself, so rotating the key looked
    like a brand-new unit (CLAUDE.md §6). One `/v1/units/status` call fixes both
    the stored data and the unique_id; a key the cloud rejects hands the
    customer the reauth flow instead of failing silently on the next poll.
    """
    if entry.data.get(CONF_UNIT_ID):
        return

    api_base = entry.data.get(CONF_VOICE_API_BASE, DEFAULT_VOICE_API_BASE)
    try:
        status = await async_get_unit_status(session, api_base, entry.data[CONF_API_KEY])
    except VoiceAuthError as err:
        raise ConfigEntryAuthFailed("the stored Laris API key was rejected") from err
    except VoiceApiError as err:
        raise ConfigEntryNotReady(f"cannot verify the Laris API key: {err}") from err

    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_UNIT_ID: status.unit_id,
            CONF_VOICE_API_BASE: api_base,
        },
        unique_id=status.unit_id,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not entry.data.get(CONF_OPT_IN, False):
        _LOGGER.info("homapel_insights not opted in; skipping setup")
        return False

    session = async_get_clientsession(hass)
    await _async_ensure_unit_id(hass, entry, session)
    uploader = InsightsUploader(
        hass=hass,
        session=session,
        base_url=entry.data[CONF_CLOUD_BASE_URL],
        api_key=entry.data[CONF_API_KEY],
        entry=entry,
    )
    store = InsightsStore(hass, entry.entry_id)
    await store.load()
    integration = await async_get_integration(hass, DOMAIN)
    inventory = InventoryReporter(hass, entry, uploader, store, str(integration.version))
    situations = SituationManager(hass, entry, uploader, store)

    def _to_observations(result) -> list[dict]:  # noqa: ANN001 — CollectionResult
        observations = [build_observation_window(w) for w in result.windows]
        return apply_privacy(observations)

    async def _poll(_now=None) -> None:
        # 1. Flush any queued feedback first (pull model — same channel).
        for fb in store.drain_feedback():
            await uploader.send_feedback(fb["suggestion_id"], fb["action"])

        # 2. Collect → roll up → minimize → upload aggregated observations.
        try:
            result = await collect_windows(hass, _HISTORY_LOOKBACK, excluded_persons(entry))
            request = build_observation_upload_request(
                window_start=result.window_start,
                window_end=result.window_end,
                had_presence_data=result.had_presence_data,
                observations=_to_observations(result),
            )
        except Exception:  # never let collection errors kill the poll loop
            _LOGGER.exception("insights collection failed")
            # Still POST an empty request so the pull half keeps delivering.
            now = dt_util.utcnow()
            request = build_observation_upload_request(
                window_start=now,
                window_end=now,
                had_presence_data=False,
                observations=[],
            )

        suggestions = await uploader.upload(request)
        if suggestions:
            await deliver_suggestions(hass, store, suggestions)

        store.last_run = dt_util.utcnow().isoformat()
        await store.save()

        # 3. Keep the cloud's inventory current (retry / catch-up / daily copy).
        await inventory.async_poll()

        # 4. Situations: answers the cloud missed, then the current list (A2).
        await situations.async_poll()

    async def _on_notification_action(event: Event) -> None:
        # A Companion-app Accept/Reject button was tapped. Decode it, run the
        # accepted action locally, and queue feedback for the next upload poll.
        action = event.data.get("action", "")
        if not action.startswith(ACTION_PREFIX):
            return  # not one of ours
        verb, _, suggestion_id = action[len(ACTION_PREFIX) :].partition(ACTION_SEPARATOR)
        if verb in SITUATION_VERBS and suggestion_id:
            # Yes / No on a Laris Situations ask; the id is the cloud's event id.
            await situations.async_handle_answer(verb, suggestion_id)
            return
        if verb in SITUATION_MODE_VERBS and suggestion_id:
            # "Don't do this again" / "without asking from now on?"; the id is
            # the situation's.
            await situations.async_handle_mode_button(verb, suggestion_id)
            return
        if verb not in (BTN_ACCEPT, BTN_REJECT) or not suggestion_id:
            _LOGGER.warning("ignoring malformed insight action: %s", action)
            return

        stashed = store.pop_action(suggestion_id)
        if verb == BTN_ACCEPT and stashed:
            # Execute the side effect the cloud shipped (install automation /
            # run once). The cloud never touches the home — this is the edge's job.
            await execute_accepted_action(
                hass, suggestion_id, stashed["kind"], stashed.get("draft")
            )

        feedback = FEEDBACK_ACCEPTED if verb == BTN_ACCEPT else FEEDBACK_REJECTED
        store.queue_feedback(suggestion_id, feedback)
        await store.save()
        _LOGGER.debug("recorded '%s' feedback for suggestion %s", feedback, suggestion_id)

    async def _upload_test_signal(call: ServiceCall) -> None:
        # Inject one synthetic ObservationWindow (a climate entity left on while
        # away, with energy) to exercise the round-trip by hand.
        now = dt_util.utcnow()
        entity_id = call.data.get("entity_id", "climate.test")
        duration_s = float(call.data.get("duration_s", 8 * 3600))
        observation = {
            "entity_id": entity_id,
            "domain": entity_id.split(".", 1)[0],
            "area_id": call.data.get("area_id"),
            "energy_kwh": call.data.get("energy_kwh", 3.2),
            "on_events": [
                {
                    "start": (now - timedelta(seconds=duration_s)).isoformat(),
                    "duration_s": duration_s,
                    "manual": True,
                    "away": True,
                }
            ],
        }
        request = build_observation_upload_request(
            window_start=now - _HISTORY_LOOKBACK,
            window_end=now,
            had_presence_data=True,
            observations=apply_privacy([observation]),
        )
        suggestions = await uploader.upload(request)
        await deliver_suggestions(hass, store, suggestions)
        await store.save()

    async def _sync_situations(_call: ServiceCall) -> None:
        # Spec A6: the voice service pokes the home after a voice or dashboard
        # change so it takes effect now, not at the next hourly poll. No
        # arguments, no target.
        for data in list(hass.data.get(DOMAIN, {}).values()):
            await data["situations"].async_sync()

    async def _on_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
        # The excluded-person option changed: the occupancy entity recomputes
        # now, and the inventory's `occupancy_available` may have flipped. No
        # reload — reauth/reconfigure reload the entry themselves.
        async_dispatcher_send(hass, SIGNAL_OPTIONS_UPDATED.format(entry_id=entry.entry_id))
        inventory.async_schedule_change()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_on_options_updated))
    inventory.async_start()
    situations.async_start()

    cancel = async_track_time_interval(hass, _poll, DEFAULT_POLL_INTERVAL)
    cancel_action = hass.bus.async_listen(
        EVENT_MOBILE_APP_NOTIFICATION_ACTION, _on_notification_action
    )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "uploader": uploader,
        "store": store,
        "inventory": inventory,
        "situations": situations,
        "cancel_poll": cancel,
        "cancel_action": cancel_action,
    }
    hass.services.async_register(DOMAIN, SERVICE_UPLOAD_TEST_SIGNAL, _upload_test_signal)
    hass.services.async_register(DOMAIN, SERVICE_SYNC_SITUATIONS, _sync_situations)
    _LOGGER.info("homapel_insights set up for entry %s", entry.entry_id)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the subscription repair issue with the entry that raised it."""
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_UNIT_NOT_ACTIVE}_{entry.entry_id}")


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    data = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if data and (cancel := data.get("cancel_poll")):
        cancel()
    if data and (cancel_action := data.get("cancel_action")):
        cancel_action()
    if data and (inventory := data.get("inventory")):
        inventory.async_stop()
    if data and (situations := data.get("situations")):
        situations.async_stop()
    if not hass.data.get(DOMAIN):
        hass.services.async_remove(DOMAIN, SERVICE_UPLOAD_TEST_SIGNAL)
        hass.services.async_remove(DOMAIN, SERVICE_SYNC_SITUATIONS)
    return True
