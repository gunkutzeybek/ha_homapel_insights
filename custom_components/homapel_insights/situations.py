"""Laris Situations on the edge: load, arm, fire, ask or act, answer (HA-coupled).

LARIS_SITUATIONS_SPEC.md §4 A2–A6. The cloud authors what to watch for in this
home; this module watches for it with Home Assistant's own trigger and
condition helpers — there is no automation entity and nothing is written to
`automations.yaml`. A situation is data, not code:

    load (A2, ETag) → arm → report what was armed (A2b)
    trigger fires + conditions hold → `fired` (A3) → the cloud says notify or not
    notify → a phone notification with Yes / No
    Yes → conditions re-checked → the action, through the safe-action check
    the answer → A4;  the situation passes first → the notification is cleared

A situation the household gave a standing permission for (mode `act`) skips the
question: the action runs here first, then the cloud is told (A3, `acted`) and
the phone says what was done, with one button, "Don't do this again" (A5). The
home keeps doing that while the cloud is away, with the text the list carries.
A revoke counts from the tap on, whether or not the cloud can hear it.

A notice (spec §15) is a situation with nothing to run — an open window while
nobody is home. It is armed and reported like any other, but a fire only ever
tells: A3, then the cloud's text with one button, "Don't tell me again" (A5
`off`). No Yes / No, no A4, and no path from a notice to the safe-action check,
the executor or the standing-permission offer.

The cloud never listens to the home: it hears from the edge only when something
fires. Every rule that needs no Home Assistant is in `analysis/situations.py`
and `analysis/safe_actions.py`.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import uuid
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
    KIND_ACTED,
    KIND_ASK,
    KIND_NOTICE,
    MODE_ACT,
    MODE_ASK,
    MODE_DONE,
    MODE_OFF,
    MODE_REFUSED,
    MODE_RETRY,
    ArmingResult,
    ParsedList,
    Situation,
    armed,
    ask_expired,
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
    snapshot_entity_ids,
    standing_offer_allowed,
)
from .const import (
    BTN_SITUATION_KEEP,
    BTN_SITUATION_MUTE,
    BTN_SITUATION_STOP,
    BTN_SITUATION_YES,
    DOMAIN,
    SITUATION_FAILED_FALLBACK,
    SITUATION_FAILED_TRANSLATION_KEY,
    SITUATION_NOTICE_OFF,
    SITUATION_PASSED_FALLBACK,
    SITUATION_PASSED_TRANSLATION_KEY,
    SITUATION_STANDING_OFF,
    SITUATION_STANDING_ON,
    SITUATION_STANDING_QUESTION,
    SITUATION_STANDING_REFUSED,
)
from .delivery import (
    async_common_text,
    clear_notice,
    clear_situation_notification,
    clear_standing_offer,
    deliver_notice,
    deliver_notice_followup,
    deliver_situation_acted,
    deliver_situation_ask,
    deliver_situation_followup,
    deliver_standing_notice,
    deliver_standing_offer,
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
        # Everything the cloud lists for this home, watched or not.
        self._listed: dict[str, Situation] = {}
        self._ask_trackers: dict[str, CALLBACK_TYPE] = {}
        # Notices that are up on a phone, by situation id.
        self._notice_trackers: dict[str, CALLBACK_TYPE] = {}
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
        for situation_id in list(self._store.open_notices):
            self._track_notice(situation_id)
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
        for untrack in (*self._ask_trackers.values(), *self._notice_trackers.values()):
            untrack()
        self._ask_trackers.clear()
        self._notice_trackers.clear()
        for watcher in self._watchers.values():
            watcher.remove()
        self._watchers.clear()

    @property
    def armed_ids(self) -> set[str]:
        return set(self._watchers)

    # --- A2 / A2b: load, arm, report ----------------------------------------

    async def async_poll(self) -> None:
        """Hourly: what the cloud missed, the current list, asks that are over."""
        if not self._started or self._stopped:
            return
        for queued in self._store.drain_situation_feedback():
            await self._async_send_feedback(
                queued["event_id"], queued["action"], bool(queued.get("executed"))
            )
        for situation_id, change in list(self._store.mode_changes.items()):
            if change.get("send"):
                await self._async_send_mode(situation_id, str(change.get("mode")))
        await self.async_refresh()
        await self._async_sweep()
        await self._store.save()

    async def async_sync(self) -> None:
        """`homapel_insights.sync_situations` (A6): fetch the list now."""
        if self._started:
            await self.async_refresh()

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
                parsed = parse_situations(fetch.body)
                results = await self._async_apply(parsed)
                self._store.set_situations(fetch.body, fetch.etag)
                # A mode change asked for here is settled once the list agrees.
                for situation_id in settled_mode_changes(
                    self._store.mode_changes, parsed.situations
                ):
                    self._store.pop_mode_change(situation_id)
                await self._store.save()
                self._in_sync = True
                self._unreported = results
            if self._unreported and await self._uploader.report_situations(
                [result.to_wire() for result in self._unreported]
            ):
                self._unreported = []

    async def _async_apply(self, parsed: ParsedList) -> list[ArmingResult]:
        """Arm, keep or drop watchers so they match `parsed`. Returns the A2b lines."""
        self._listed = {situation.situation_id: situation for situation in parsed.situations}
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
        if not situation.is_notice:  # a notice has no action to check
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

    def _action_safe(self, situation: Situation) -> bool:
        """Is the action in the Safe class of spec §6 — fit to run unasked?"""
        if situation.is_notice:
            return False
        return check_situation_action(self._hass, situation.action).allowed_in(MODE_ACT)

    async def _async_run_action(self, situation: Situation, mode: str) -> bool:
        """The one place a situation's action is run from. Never for a notice."""
        if situation.is_notice:
            return False
        return await execute_situation_action(
            self._hass,
            situation.situation_id,
            situation.action,
            mode=mode,
            known_entities=inventory_entity_ids(self._hass, self._entry),
        )

    def _muted(self, situation_id: str) -> bool:
        return is_muted(self._store.mode_changes.get(situation_id))

    def _fire_mode(self, situation: Situation) -> str:
        return fire_mode(
            situation,
            action_safe=self._action_safe(situation),
            revoked=is_revoked(self._store.mode_changes.get(situation.situation_id)),
        )

    async def _async_fired(self, situation_id: str, run_variables: dict[str, Any]) -> None:
        """A trigger fired: if the conditions hold, ask about it, act on it — or tell."""
        watcher = self._watchers.get(situation_id)
        if watcher is None or watcher.busy or self._stopped:
            return
        if not watcher.check(run_variables):
            return
        situation = watcher.situation
        if situation.is_notice:
            mode = None
            if not notice_allowed(situation, muted=self._muted(situation_id)):
                return  # somebody said "Don't tell me again"
        else:
            mode = self._fire_mode(situation)
            if mode == MODE_ASK and self._has_open_ask(situation_id):
                return  # already asked, still waiting for the answer
        now = dt_util.utcnow()
        if not fire_allowed(watcher.last_call_at, now):
            return
        if not has_mobile_app(self._hass):
            # Nobody to ask — and nobody to tell, so nothing is done unasked either.
            _LOGGER.debug("situation %s fired, but there is no phone to reach", situation_id)
            return

        watcher.busy = True
        watcher.last_call_at = now
        try:
            if mode is None:
                await self._async_tell(watcher, now)
            elif mode == MODE_ACT:
                await self._async_act(watcher)
            else:
                await self._async_ask(watcher, now)
        finally:
            watcher.busy = False

    async def _async_tell(self, watcher: _Watcher, now: datetime) -> None:
        """A notice: the cloud first, then its text on the phone. Nothing is run.

        The cloud decides whether this is worth a notification and writes the
        body (it names what is open). Without its answer the home stays quiet.
        """
        situation = watcher.situation
        situation_id = situation.situation_id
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
        if not decision.notify:
            _LOGGER.debug("notice %s suppressed (%s)", situation_id, decision.reason)
            return
        if decision.kind != KIND_NOTICE:
            # An ask needs something to say Yes to; a notice has nothing.
            _LOGGER.debug("notice %s: unexpected %s reply", situation_id, decision.kind)
            return
        # The cloud took a moment: has it passed, or been switched off, meanwhile?
        if (
            self._watchers.get(situation_id) is not watcher
            or self._muted(situation_id)
            or not watcher.check(None)
        ):
            return
        title = decision.title or situation.ask_title
        if not await deliver_notice(self._hass, situation_id, title, decision.body):
            return
        self._store.set_open_notice(
            situation_id,
            {
                "revision": situation.revision,
                "sent_at": now.isoformat(),
                "event_id": decision.event_id,
                "title": title,
            },
        )
        self._track_notice(situation_id)
        await self._store.save()

    async def _async_ask(self, watcher: _Watcher, now: datetime) -> None:
        """Mode `ask`: the cloud first; the phone only if it says so."""
        situation = watcher.situation
        situation_id = situation.situation_id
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

    async def _async_act(self, watcher: _Watcher) -> None:
        """Mode `act`: do it here, then tell the cloud and the household.

        The action does not wait for the cloud, and what was done is always
        said: with the cloud's text when it answers, with the text the list
        carries when it does not (or answers with anything but an `acted`
        notice — the home was changed either way).
        """
        situation = watcher.situation
        situation_id = situation.situation_id
        # What the home looked like when it fired, not after the action.
        snapshot = self._snapshot(situation)
        fired_at = dt_util.now().isoformat()
        done = await self._async_run_action(situation, MODE_ACT)
        answer = await self._uploader.situation_fired(
            situation_id,
            {
                "revision": situation.revision,
                "fired_at": fired_at,
                "mode": MODE_ACT,
                "acted": True,
                "action_ok": done,
                "snapshot": snapshot,
            },
        )
        decision = parse_fired_response(answer) if answer is not None else None
        if decision is not None and decision.list_is_stale:
            self._hass.async_create_task(self.async_refresh())
        if not done:
            _LOGGER.warning("situation %s: the action did not go through", situation_id)
            return

        title, body = situation.acted_title, situation.acted_body
        if decision is not None and decision.notify and decision.kind == KIND_ACTED:
            title, body = decision.title or title, decision.body
        token = (decision.event_id if decision is not None else None) or uuid.uuid4().hex
        await deliver_situation_acted(self._hass, token, situation_id, title, body)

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

        @callback
        def _on_change(_event: Event) -> None:
            self._hass.async_create_task(self._async_recheck(event_id))

        self._ask_trackers[event_id] = self._listen(ask.get("situation_id", ""), _on_change)

    @callback
    def _listen(self, situation_id: str, on_change: Callable[[Event], None]) -> CALLBACK_TYPE:
        """Call `on_change` when anything the situation depends on changes."""
        watcher = self._watchers.get(situation_id)
        entities = sorted(watcher.entities) if watcher else []
        if self._cancel_sweep is None:
            self._cancel_sweep = async_track_time_interval(
                self._hass, self._async_on_sweep, SWEEP_INTERVAL
            )
        if not entities:
            return lambda: None
        return async_track_state_change_event(self._hass, entities, on_change)

    @callback
    def _stop_sweep_if_idle(self) -> None:
        if not self._ask_trackers and not self._notice_trackers and self._cancel_sweep:
            self._cancel_sweep()
            self._cancel_sweep = None

    @callback
    def _untrack_ask(self, event_id: str) -> None:
        if untrack := self._ask_trackers.pop(event_id, None):
            untrack()
        self._stop_sweep_if_idle()

    @callback
    def _track_notice(self, situation_id: str) -> None:
        """Watch a notice that is up, so it is taken down when it stops being true."""
        if (
            situation_id not in self._store.open_notices
            or situation_id in self._notice_trackers
            or self._stopped
        ):
            return

        @callback
        def _on_change(_event: Event) -> None:
            self._hass.async_create_task(self._async_recheck_notice(situation_id))

        self._notice_trackers[situation_id] = self._listen(situation_id, _on_change)

    @callback
    def _untrack_notice(self, situation_id: str) -> None:
        if untrack := self._notice_trackers.pop(situation_id, None):
            untrack()
        self._stop_sweep_if_idle()

    def _notice_over(self, situation_id: str, notice: dict[str, Any]) -> bool:
        """Is the situation a notice was about gone, changed or switched off?"""
        watcher = self._watchers.get(situation_id)
        return (
            watcher is None
            or not watcher.situation.is_notice
            or watcher.situation.revision != notice.get("revision")
        )

    async def _async_recheck_notice(self, situation_id: str) -> None:
        notice = self._store.open_notices.get(situation_id)
        if notice is None or self._stopped:
            return
        if self._notice_over(situation_id, notice) or not self._watchers[situation_id].check(None):
            await self._async_close_notice(situation_id)
            await self._store.save()

    async def _async_close_notice(self, situation_id: str) -> None:
        """It is no longer the case: take the notice down. The cloud is not told (no A4)."""
        if self._store.pop_open_notice(situation_id) is None:
            return
        self._untrack_notice(situation_id)
        await clear_notice(self._hass, situation_id)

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
        # A notice has no answer to wait for, so it does not age: it stays up
        # for as long as it is true.
        for situation_id, notice in list(self._store.open_notices.items()):
            if self._notice_over(situation_id, notice) or (
                conditions and not self._watchers[situation_id].check(None)
            ):
                await self._async_close_notice(situation_id)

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
            await self._async_followup(
                event_id, ask, SITUATION_PASSED_TRANSLATION_KEY, SITUATION_PASSED_FALLBACK
            )
            await self._async_send_feedback(event_id, FEEDBACK_ACCEPTED, False)
        else:
            situation = self._watchers[ask["situation_id"]].situation
            executed = await self._async_run_action(situation, MODE_ASK)
            if not executed:
                await self._async_followup(
                    event_id, ask, SITUATION_FAILED_TRANSLATION_KEY, SITUATION_FAILED_FALLBACK
                )
            await self._async_send_feedback(event_id, FEEDBACK_ACCEPTED, executed)
            if executed and standing_offer_allowed(
                situation,
                offered=ask.get("offer_standing") is True,
                action_safe=self._action_safe(situation),
            ):
                # The cloud's choice (A3 `offer_standing`): one follow-up question.
                await deliver_standing_offer(
                    self._hass,
                    situation.situation_id,
                    str(ask.get("title") or ""),
                    await async_common_text(self._hass, *SITUATION_STANDING_QUESTION),
                )
        await self._store.save()

    async def _async_followup(
        self, event_id: str, ask: dict[str, Any], translation_key: str, fallback: str
    ) -> None:
        message = await async_common_text(self._hass, translation_key, fallback)
        await deliver_situation_followup(self._hass, event_id, str(ask.get("title") or ""), message)

    async def _async_send_feedback(self, event_id: str, action: str, executed: bool) -> None:
        """Tell the cloud the answer; keep it for the next poll if it cannot hear."""
        if not await self._uploader.situation_feedback(event_id, action, executed):
            self._store.queue_situation_feedback(event_id, action, executed)

    # --- A5: mode changes from a notification -------------------------------

    async def async_handle_mode_button(self, verb: str, situation_id: str) -> None:
        """A button that changes a situation's mode.

        "Don't do this again" under an `acted` notice, Yes / No to the standing
        offer — or, under a notice, "Don't tell me again".
        """
        situation = self._listed.get(situation_id)
        if situation is None or self._stopped:
            # Only a situation the cloud lists for this home is ever named to it.
            _LOGGER.debug("mode button for a situation that is not listed: %s", situation_id)
            return
        if situation.is_notice != (verb == BTN_SITUATION_MUTE):
            # A notice has one button, and no other situation has that one.
            _LOGGER.debug("button %s does not belong to situation %s", verb, situation_id)
            return
        if verb == BTN_SITUATION_MUTE:
            await self._async_mute(situation)
        elif verb == BTN_SITUATION_STOP:
            await self._async_revoke(situation)
        else:
            await clear_standing_offer(self._hass, situation_id)
            if verb != BTN_SITUATION_KEEP:
                await self._async_grant(situation)
        await self._store.save()

    async def _async_mute(self, situation: Situation) -> None:
        """ "Don't tell me again": off from this tap on, whether or not the cloud hears it."""
        situation_id = situation.situation_id
        notice = self._store.pop_open_notice(situation_id) or {}
        self._untrack_notice(situation_id)
        if situation.mode != MODE_OFF:
            self._store.set_mode_change(situation_id, MODE_OFF, situation.revision, send=True)
            await self._store.save()
            if await self._async_send_mode(situation_id, MODE_OFF) != MODE_RETRY:
                await self.async_refresh()
        # On the notice's own tag: it replaces the notice on the other phones.
        await deliver_notice_followup(
            self._hass,
            situation_id,
            str(notice.get("title") or situation.ask_title),
            await async_common_text(self._hass, *SITUATION_NOTICE_OFF),
        )

    async def _async_revoke(self, situation: Situation) -> None:
        """Back to asking first — from this tap on, whether or not the cloud hears it."""
        situation_id = situation.situation_id
        if situation.mode == MODE_ACT:
            self._store.set_mode_change(situation_id, MODE_ASK, situation.revision, send=True)
            await self._store.save()
            if await self._async_send_mode(situation_id, MODE_ASK) != MODE_RETRY:
                await self.async_refresh()
        elif situation.mode != MODE_ASK:
            return  # switched off meanwhile: there is nothing to take back
        await deliver_standing_notice(
            self._hass,
            situation_id,
            situation.acted_title or situation.ask_title,
            await async_common_text(self._hass, *SITUATION_STANDING_OFF),
        )

    async def _async_grant(self, situation: Situation) -> None:
        """A Yes to the follow-up: ask the cloud for `act`. It decides; the edge only asks."""
        situation_id = situation.situation_id
        if not standing_offer_allowed(
            situation, offered=True, action_safe=self._action_safe(situation)
        ):
            return
        outcome = await self._async_send_mode(situation_id, MODE_ACT)
        if outcome == MODE_DONE:
            await self.async_refresh()
            key = SITUATION_STANDING_ON
        elif outcome == MODE_REFUSED:
            key = SITUATION_STANDING_REFUSED
        else:
            # Not heard: the poll sends it again. Nothing is promised until then.
            return
        await deliver_standing_notice(
            self._hass,
            situation_id,
            situation.ask_title,
            await async_common_text(self._hass, *key),
        )

    async def _async_send_mode(self, situation_id: str, mode: str) -> str:
        """Send a mode change (A5) and keep what is still owed for it."""
        outcome = await self._uploader.set_situation_mode(situation_id, mode)
        listed = self._listed.get(situation_id)
        revision = listed.revision if listed is not None else None
        if outcome == MODE_RETRY:
            self._store.set_mode_change(situation_id, mode, revision, send=True)
        elif mode in (MODE_ASK, MODE_OFF):
            # The cloud has answered. A revoke stays in force here until a
            # fetched list no longer lets the situation act, a "Don't tell me
            # again" until the list says `off`.
            self._store.set_mode_change(situation_id, mode, revision, send=False)
        else:
            self._store.pop_mode_change(situation_id)
        return outcome
