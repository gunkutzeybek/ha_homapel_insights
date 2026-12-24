"""Laris Situations on the edge: load, arm, fire, ask, answer (HA-coupled).

LARIS_SITUATIONS_SPEC.md §4 A2–A4. The cloud authors what to watch for in this
home; this module watches for it with Home Assistant's own trigger and
condition helpers — there is no automation entity and nothing is written to
`automations.yaml`. A situation is data, not code:

    load (A2, ETag) → arm → report what was armed (A2b)
    trigger fires + conditions hold → `fired` (A3) → the cloud says notify or not
    notify → a phone notification with Yes / No
    Yes → conditions re-checked → the action, through the safe-action check
    the answer → A4;  the situation passes first → the notification is cleared

The cloud never listens to the home: it hears from the edge only when something
fires. Every rule that needs no Home Assistant is in `analysis/situations.py`
and `analysis/safe_actions.py`.

This phase asks; it never acts on its own. A situation in mode `act` is asked
about like any other until local execution lands (spec §11, phase 3).
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition as condition_helper
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import trigger as trigger_helper
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .analysis.situations import (
    ARMED,
    FEEDBACK_ACCEPTED,
    FEEDBACK_EXPIRED,
    FEEDBACK_REJECTED,
    KIND_ASK,
    MODE_ASK,
    ArmingResult,
    ParsedList,
    Situation,
    armed,
    ask_expired,
    fire_allowed,
    invalid,
    parse_fired_response,
    parse_situations,
    plan_arming,
    snapshot_entity_ids,
)
from .const import (
    BTN_SITUATION_YES,
    DOMAIN,
    SITUATION_FAILED_FALLBACK,
    SITUATION_FAILED_TRANSLATION_KEY,
    SITUATION_PASSED_FALLBACK,
    SITUATION_PASSED_TRANSLATION_KEY,
)
from .delivery import (
    async_common_text,
    clear_situation_notification,
    deliver_situation_ask,
    deliver_situation_notice,
    has_mobile_app,
)
from .executor import check_situation_action, execute_situation_action
from .inventory import inventory_entity_ids
from .storage import InsightsStore
from .uploader import InsightsUploader

_LOGGER = logging.getLogger(__name__)

# How often open asks are looked at again without a state change: a `time` or
# `sun` condition stops holding on its own, and an ask expires after 12 hours.
SWEEP_INTERVAL = timedelta(minutes=5)
# A3 `snapshot.state` is a short string on the cloud side.
_MAX_STATE_CHARS = 255


@dataclass
class _Watcher:
    """One armed situation."""

    situation: Situation
    remove: CALLBACK_TYPE
    check: Callable[[Any], bool]
    # Everything whose change can make the situation pass.
    entities: frozenset[str]
    last_call_at: datetime | None = None
    busy: bool = False


class SituationManager:
    """Keeps the cloud's situations armed and walks a fire through to its answer."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        uploader: InsightsUploader,
        store: InsightsStore,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._uploader = uploader
        self._store = store
        self._watchers: dict[str, _Watcher] = {}
        self._ask_trackers: dict[str, CALLBACK_TYPE] = {}
        self._cancel_start: CALLBACK_TYPE | None = None
        self._cancel_sweep: CALLBACK_TYPE | None = None
        self._lock = asyncio.Lock()
        # An A2b report the cloud has not received yet.
        self._unreported: list[ArmingResult] = []
        # False until what is armed is known to match the stored list.
        self._in_sync = False
        self._started = False
        self._stopped = False

    # --- lifecycle ----------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Arm once Home Assistant is running (entities exist by then)."""
        self._cancel_start = async_at_started(self._hass, self._async_on_started)

    async def _async_on_started(self, _hass: HomeAssistant) -> None:
        # The list the cloud last sent is armed first, so a home that starts
        # without the cloud keeps watching what it watched before.
        if (body := self._store.situations_body) is not None:
            async with self._lock:
                results = await self._async_apply(parse_situations(body))
            self._in_sync = all(result.status == ARMED for result in results)
        self._started = True
        for event_id in list(self._store.open_asks):
            self._track_ask(event_id)
        await self.async_refresh()

    @callback
    def async_stop(self) -> None:
        self._stopped = True
        if self._cancel_start:
            self._cancel_start()
            self._cancel_start = None
        if self._cancel_sweep:
            self._cancel_sweep()
            self._cancel_sweep = None
        for untrack in self._ask_trackers.values():
            untrack()
        self._ask_trackers.clear()
        for watcher in self._watchers.values():
            watcher.remove()
        self._watchers.clear()

    @property
    def armed_ids(self) -> set[str]:
        return set(self._watchers)

    # --- A2 / A2b: load, arm, report ----------------------------------------

    async def async_poll(self) -> None:
        """Hourly: answers the cloud missed, the current list, asks that are over."""
        if not self._started or self._stopped:
            return
        for queued in self._store.drain_situation_feedback():
            await self._async_send_feedback(
                queued["event_id"], queued["action"], bool(queued.get("executed"))
            )
        await self.async_refresh()
        await self._async_sweep()
        await self._store.save()

    async def async_refresh(self) -> None:
        """Fetch the situations (A2) and bring the watchers in line with them."""
        if self._stopped:
            return
        async with self._lock:
            etag = self._store.situations_etag if self._in_sync else None
            fetch = await self._uploader.fetch_situations(etag)
            if self._stopped or not fetch.ok:
                return
            if not fetch.not_modified:
                results = await self._async_apply(parse_situations(fetch.body))
                self._store.set_situations(fetch.body, fetch.etag)
                await self._store.save()
                self._in_sync = True
                self._unreported = results
            if self._unreported and await self._uploader.report_situations(
                [result.to_wire() for result in self._unreported]
            ):
                self._unreported = []

    async def _async_apply(self, parsed: ParsedList) -> list[ArmingResult]:
        """Arm, keep or drop watchers so they match `parsed`. Returns the A2b lines."""
        plan = plan_arming(
            {sid: watcher.situation.revision for sid, watcher in self._watchers.items()},
            parsed.situations,
        )
        results = list(parsed.rejected)
        for situation_id in plan.drop:
            self._watchers.pop(situation_id).remove()
        for situation in plan.keep:
            self._watchers[situation.situation_id].situation = situation
            results.append(armed(situation.situation_id, situation.revision))
        for situation in plan.arm:
            error = await self._async_arm(situation)
            if error is None:
                results.append(armed(situation.situation_id, situation.revision))
            else:
                _LOGGER.warning(
                    "situation %s (%s) cannot be armed: %s",
                    situation.situation_id,
                    situation.key,
                    error,
                )
                results.append(invalid(situation.situation_id, situation.revision, error))
        # An ask whose situation is gone or has changed is over.
        await self._async_sweep(conditions=False)
        return results

    async def _async_arm(self, situation: Situation) -> str | None:
        """Arm one situation. Returns why it could not be, or None."""
        check = check_situation_action(self._hass, situation.action)
        if check.refused:
            return f"action refused: {check.reason}"

        name = f"situation {situation.key or situation.situation_id}"
        try:
            # HA's validators change what they are given: work on copies.
            triggers = await trigger_helper.async_validate_trigger_config(
                self._hass, cv.TRIGGER_SCHEMA(copy.deepcopy(situation.trigger))
            )
            conditions = await condition_helper.async_validate_conditions_config(
                self._hass, cv.CONDITIONS_SCHEMA(copy.deepcopy(situation.condition))
            )
            checker = await condition_helper.async_conditions_from_config(
                self._hass, conditions, _LOGGER, name
            )
        except (vol.Invalid, HomeAssistantError) as err:
            return f"Home Assistant rejected the config: {err}"

        situation_id = situation.situation_id

        # HA looks at the callable itself: this has to be a plain coroutine function.
        async def _on_trigger(
            run_variables: dict[str, Any], context: Context | None = None
        ) -> None:
            await self._async_fired(situation_id, run_variables)

        attach_errors: list[str] = []

        def _log(level: int, msg: str, **kwargs: Any) -> None:
            if level >= logging.ERROR:
                attach_errors.append(msg)
            _LOGGER.log(level, "%s %s", msg, name, **kwargs)

        try:
            remove = await trigger_helper.async_initialize_triggers(
                self._hass, triggers, _on_trigger, DOMAIN, name, _log
            )
        except (vol.Invalid, HomeAssistantError) as err:
            return f"Home Assistant could not attach the trigger: {err}"
        if remove is None or attach_errors:
            if remove is not None:
                remove()
            return "Home Assistant could not attach every trigger"

        entities = set(situation.watch_entities)
        for config in conditions:
            entities |= condition_helper.async_extract_entities(config)
        self._watchers[situation_id] = _Watcher(situation, remove, checker, frozenset(entities))
        return None

    # --- A3: fired ----------------------------------------------------------

    def _snapshot(self, situation: Situation) -> list[dict[str, Any]]:
        """States of the watched entities — only of those the inventory already names."""
        known = inventory_entity_ids(self._hass, self._entry)
        snapshot = []
        for entity_id in snapshot_entity_ids(situation.watch_entities):
            if entity_id not in known or (state := self._hass.states.get(entity_id)) is None:
                continue
            snapshot.append(
                {
                    "entity_id": entity_id,
                    "state": state.state[:_MAX_STATE_CHARS],
                    "last_changed": dt_util.as_local(state.last_changed).isoformat(),
                }
            )
        return snapshot

    def _has_open_ask(self, situation_id: str) -> bool:
        return any(
            ask.get("situation_id") == situation_id for ask in self._store.open_asks.values()
        )

    async def _async_fired(self, situation_id: str, run_variables: dict[str, Any]) -> None:
        """A trigger fired: if the conditions hold, ask the cloud what to do."""
        watcher = self._watchers.get(situation_id)
        if watcher is None or watcher.busy or self._stopped:
            return
        if not watcher.check(run_variables):
            return
        if self._has_open_ask(situation_id):
            return  # already asked, still waiting for the answer
        now = dt_util.utcnow()
        if not fire_allowed(watcher.last_call_at, now):
            return
        if not has_mobile_app(self._hass):
            _LOGGER.debug("situation %s fired, but there is no phone to ask", situation_id)
            return

        situation = watcher.situation
        watcher.busy = True
        watcher.last_call_at = now
        try:
            answer = await self._uploader.situation_fired(
                situation_id,
                {
                    "revision": situation.revision,
                    "fired_at": dt_util.now().isoformat(),
                    "mode": MODE_ASK,
                    "acted": False,
                    "action_ok": None,
                    "snapshot": self._snapshot(situation),
                },
            )
            if answer is None:
                return  # the cloud is unreachable: stay quiet
            decision = parse_fired_response(answer)
            if decision.list_is_stale:
                self._hass.async_create_task(self.async_refresh())
            if not decision.notify or decision.event_id is None:
                _LOGGER.debug("situation %s suppressed (%s)", situation_id, decision.reason)
                return
            if decision.kind != KIND_ASK:
                _LOGGER.debug("situation %s: unexpected %s reply", situation_id, decision.kind)
                return

            # The cloud took a moment: has the situation passed meanwhile?
            if self._watchers.get(situation_id) is not watcher or not watcher.check(None):
                await self._async_send_feedback(decision.event_id, FEEDBACK_EXPIRED, False)
                await self._store.save()
                return
            title = decision.title or situation.ask_title
            if not await deliver_situation_ask(self._hass, decision.event_id, title, decision.body):
                await self._async_send_feedback(decision.event_id, FEEDBACK_EXPIRED, False)
                await self._store.save()
                return
            self._store.add_open_ask(
                decision.event_id,
                {
                    "situation_id": situation_id,
                    "revision": situation.revision,
                    "sent_at": now.isoformat(),
                    "title": title,
                    "offer_standing": decision.offer_standing,
                },
            )
            self._track_ask(decision.event_id)
            await self._store.save()
        finally:
            watcher.busy = False

    # --- open asks ----------------------------------------------------------

    def _still_true(self, ask: dict[str, Any]) -> bool:
        """Is the situation an ask is about still armed, unchanged and true?"""
        watcher = self._watchers.get(ask.get("situation_id", ""))
        return (
            watcher is not None
            and watcher.situation.revision == ask.get("revision")
            and watcher.check(None)
        )

    @callback
    def _track_ask(self, event_id: str) -> None:
        """Watch an open ask's entities so it is cleared when the situation passes."""
        ask = self._store.open_asks.get(event_id)
        if ask is None or event_id in self._ask_trackers or self._stopped:
            return
        watcher = self._watchers.get(ask.get("situation_id", ""))
        entities = sorted(watcher.entities) if watcher else []

        @callback
        def _on_change(_event: Event) -> None:
            self._hass.async_create_task(self._async_recheck(event_id))

        self._ask_trackers[event_id] = (
            async_track_state_change_event(self._hass, entities, _on_change)
            if entities
            else (lambda: None)
        )
        if self._cancel_sweep is None:
            self._cancel_sweep = async_track_time_interval(
                self._hass, self._async_on_sweep, SWEEP_INTERVAL
            )

    @callback
    def _untrack_ask(self, event_id: str) -> None:
        if untrack := self._ask_trackers.pop(event_id, None):
            untrack()
        if not self._ask_trackers and self._cancel_sweep:
            self._cancel_sweep()
            self._cancel_sweep = None

    async def _async_recheck(self, event_id: str) -> None:
        ask = self._store.open_asks.get(event_id)
        if ask is None or self._stopped or self._still_true(ask):
            return
        await self._async_expire(event_id)
        await self._store.save()

    async def _async_on_sweep(self, _now: datetime) -> None:
        await self._async_sweep()
        await self._store.save()

    async def _async_sweep(self, *, conditions: bool = True) -> None:
        """Close the asks that are over.

        `conditions=False` only closes what is structurally over (the situation
        is gone, changed or switched off) — used right after (re)arming, when
        the entities a condition reads may not be up yet.
        """
        if self._stopped:
            return
        now = dt_util.utcnow()
        for event_id, ask in list(self._store.open_asks.items()):
            watcher = self._watchers.get(ask.get("situation_id", ""))
            gone = watcher is None or watcher.situation.revision != ask.get("revision")
            sent_at = dt_util.parse_datetime(str(ask.get("sent_at", "")))
            too_old = sent_at is None or ask_expired(sent_at, now)
            if gone or too_old or (conditions and not self._still_true(ask)):
                await self._async_expire(event_id)

    async def _async_expire(self, event_id: str) -> None:
        """The situation passed (or 12 h went by) before anybody answered."""
        if self._store.pop_open_ask(event_id) is None:
            return
        self._untrack_ask(event_id)
        await clear_situation_notification(self._hass, event_id)
        await self._async_send_feedback(event_id, FEEDBACK_EXPIRED, False)

    # --- A4: the answer -----------------------------------------------------

    async def async_handle_answer(self, verb: str, event_id: str) -> None:
        """Somebody tapped Yes or No on an ask."""
        ask = self._store.pop_open_ask(event_id)
        if ask is None:
            _LOGGER.debug("answer to an ask that is no longer open: %s", event_id)
            return
        self._untrack_ask(event_id)
        # One answer is the answer: take the ask down from the other phones.
        await clear_situation_notification(self._hass, event_id)

        if verb != BTN_SITUATION_YES:
            await self._async_send_feedback(event_id, FEEDBACK_REJECTED, False)
        elif not self._still_true(ask):
            # Yes, but it is no longer the case: do nothing, and say so.
            await self._async_notice(
                event_id, ask, SITUATION_PASSED_TRANSLATION_KEY, SITUATION_PASSED_FALLBACK
            )
            await self._async_send_feedback(event_id, FEEDBACK_ACCEPTED, False)
        else:
            situation = self._watchers[ask["situation_id"]].situation
            executed = await execute_situation_action(
                self._hass,
                situation.situation_id,
                situation.action,
                mode=MODE_ASK,
                known_entities=inventory_entity_ids(self._hass, self._entry),
            )
            if not executed:
                await self._async_notice(
                    event_id, ask, SITUATION_FAILED_TRANSLATION_KEY, SITUATION_FAILED_FALLBACK
                )
            await self._async_send_feedback(event_id, FEEDBACK_ACCEPTED, executed)
        await self._store.save()

    async def _async_notice(
        self, event_id: str, ask: dict[str, Any], translation_key: str, fallback: str
    ) -> None:
        message = await async_common_text(self._hass, translation_key, fallback)
        await deliver_situation_notice(self._hass, event_id, str(ask.get("title") or ""), message)

    async def _async_send_feedback(self, event_id: str, action: str, executed: bool) -> None:
        """Tell the cloud the answer; keep it for the next poll if it cannot hear."""
        if not await self._uploader.situation_feedback(event_id, action, executed):
            self._store.queue_situation_feedback(event_id, action, executed)
