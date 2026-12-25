"""Surface pulled suggestions as HA mobile-app notifications.

Actionable suggestions (kind in ACTIONABLE_KINDS) are delivered to every
registered Companion app (notify.mobile_app_*) with Accept/Reject buttons, and
their action draft is stashed so it can be executed when the user taps Accept.
Non-actionable suggestions (info_only / dismiss) are delivered as a plain
message with no buttons.

Tapping a button fires a `mobile_app_notification_action` event whose action
string encodes the verb + suggestion id; `async_setup_entry` listens for it,
runs the stashed action on accept, and reports the choice back to the cloud.

Laris Situations asks (LARIS_SITUATIONS_SPEC.md §4 A3) go out the same way, with
the same Yes / No labels but their own verbs and tag, so an ask can be cleared
from every phone once the situation has passed. What Laris did on its own is
told with one button, "Don't do this again"; the follow-up "without asking from
now on?" has Yes / No again. A notice (spec §15) — something Laris can only
tell about — has one button too, "Don't tell me again", and one tag per
situation, so a newer notice replaces the older one. Those buttons carry the
situation id.
"""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

from .const import (
    ACTION_PREFIX,
    ACTION_SEPARATOR,
    ACTIONABLE_KINDS,
    BTN_ACCEPT,
    BTN_ACCEPT_FALLBACK,
    BTN_ACCEPT_TRANSLATION_KEY,
    BTN_REJECT,
    BTN_REJECT_FALLBACK,
    BTN_REJECT_TRANSLATION_KEY,
    BTN_SITUATION_ALWAYS,
    BTN_SITUATION_KEEP,
    BTN_SITUATION_MUTE,
    BTN_SITUATION_NO,
    BTN_SITUATION_STOP,
    BTN_SITUATION_YES,
    DOMAIN,
    KIND_RUN_ACTION,
    SITUATION_MUTE_LABEL,
    SITUATION_STOP_LABEL,
    TRANSLATION_CATEGORY_COMMON,
)
from .storage import InsightsStore

_LOGGER = logging.getLogger(__name__)


def _mobile_app_notify_services(hass: HomeAssistant) -> list[str]:
    """Return all registered notify.mobile_app_* service names."""
    notify_services = hass.services.async_services().get("notify", {})
    return [name for name in notify_services if name.startswith("mobile_app_")]


def _encode_action(verb: str, suggestion_id: str) -> str:
    return f"{ACTION_PREFIX}{verb}{ACTION_SEPARATOR}{suggestion_id}"


async def _async_button_labels(hass: HomeAssistant) -> tuple[str, str]:
    """Accept/Reject labels in the home's language (strings.json -> `common`)."""
    translations = await async_get_translations(
        hass, hass.config.language, TRANSLATION_CATEGORY_COMMON, {DOMAIN}
    )
    prefix = f"component.{DOMAIN}.{TRANSLATION_CATEGORY_COMMON}."
    return (
        translations.get(f"{prefix}{BTN_ACCEPT_TRANSLATION_KEY}", BTN_ACCEPT_FALLBACK),
        translations.get(f"{prefix}{BTN_REJECT_TRANSLATION_KEY}", BTN_REJECT_FALLBACK),
    )


def _build_actions(suggestion_id: str, labels: tuple[str, str]) -> list[dict]:
    accept, reject = labels
    return [
        {"action": _encode_action(BTN_ACCEPT, suggestion_id), "title": accept},
        {"action": _encode_action(BTN_REJECT, suggestion_id), "title": reject},
    ]


async def deliver_suggestions(
    hass: HomeAssistant, store: InsightsStore, suggestions: list[dict]
) -> None:
    """Send one notification per suggestion to every mobile app.

    Actionable suggestions get Accept/Reject buttons and have their draft
    stashed in `store` for later execution. The caller is responsible for
    persisting the store afterwards.
    """
    services = _mobile_app_notify_services(hass)
    if not services:
        _LOGGER.warning(
            "no mobile_app notify services found; install the Home Assistant "
            "Companion app to receive actionable insight notifications"
        )
        return

    labels = await _async_button_labels(hass)

    for s in suggestions:
        suggestion_id = s.get("suggestion_id", "unknown")
        action = s.get("action") or {}
        kind = action.get("kind", "info_only")
        actionable = kind in ACTIONABLE_KINDS

        data: dict = {"tag": f"{DOMAIN}_{suggestion_id}"}
        if actionable:
            # Stash the kind-appropriate payload so the executor can run it on
            # Accept: install_automation carries `automation_draft` (persisted),
            # run_action carries `action_payload` ({"sequence": [...]}, one-shot).
            draft = (
                action.get("action_payload")
                if kind == KIND_RUN_ACTION
                else action.get("automation_draft")
            )
            store.stash_action(suggestion_id, kind, draft)
            data["actions"] = _build_actions(suggestion_id, labels)

        payload = {
            "title": s.get("title", "Laris"),
            "message": s.get("body", ""),
            "data": data,
        }
        for service in services:
            await hass.services.async_call("notify", service, payload, blocking=False)
        _LOGGER.debug(
            "delivered suggestion %s (kind=%s, actionable=%s) to %d mobile app(s)",
            suggestion_id,
            kind,
            actionable,
            len(services),
        )


# --- Laris Situations -------------------------------------------------------

# The Companion apps' command for taking a notification down again.
_CLEAR_NOTIFICATION = "clear_notification"
_DEFAULT_TITLE = "Laris"


def has_mobile_app(hass: HomeAssistant) -> bool:
    """Is there a phone an ask could reach?"""
    return bool(_mobile_app_notify_services(hass))


def situation_tag(event_id: str) -> str:
    """Notification tag of one fired situation: later messages replace or clear it."""
    return f"{DOMAIN}_situation_{event_id}"


async def async_common_text(hass: HomeAssistant, key: str, fallback: str) -> str:
    """One of the integration's own sentences (strings.json -> `common`)."""
    translations = await async_get_translations(
        hass, hass.config.language, TRANSLATION_CATEGORY_COMMON, {DOMAIN}
    )
    return translations.get(f"component.{DOMAIN}.{TRANSLATION_CATEGORY_COMMON}.{key}", fallback)


async def _notify_all(hass: HomeAssistant, payload: dict) -> bool:
    services = _mobile_app_notify_services(hass)
    for service in services:
        await hass.services.async_call("notify", service, payload, blocking=False)
    return bool(services)


async def deliver_situation_ask(hass: HomeAssistant, event_id: str, title: str, body: str) -> bool:
    """Ask every phone, with Yes / No. False when there is no phone to ask."""
    yes, no = await _async_button_labels(hass)
    return await _notify_all(
        hass,
        {
            "title": title or _DEFAULT_TITLE,
            "message": body,
            "data": {
                "tag": situation_tag(event_id),
                "actions": [
                    {"action": _encode_action(BTN_SITUATION_YES, event_id), "title": yes},
                    {"action": _encode_action(BTN_SITUATION_NO, event_id), "title": no},
                ],
            },
        },
    )


async def deliver_situation_followup(
    hass: HomeAssistant, event_id: str, title: str, message: str
) -> bool:
    """A plain follow-up on the same tag (it replaces the ask where it is still up)."""
    return await _notify_all(
        hass,
        {
            "title": title or _DEFAULT_TITLE,
            "message": message,
            "data": {"tag": situation_tag(event_id)},
        },
    )


async def clear_situation_notification(hass: HomeAssistant, event_id: str) -> bool:
    """Take an ask down from every phone: the situation has passed."""
    return await _notify_all(
        hass, {"message": _CLEAR_NOTIFICATION, "data": {"tag": situation_tag(event_id)}}
    )


async def deliver_situation_acted(
    hass: HomeAssistant, token: str, situation_id: str, title: str, body: str
) -> bool:
    """Tell every phone what Laris just did on its own, with "Don't do this again"."""
    stop = await async_common_text(hass, *SITUATION_STOP_LABEL)
    return await _notify_all(
        hass,
        {
            "title": title or _DEFAULT_TITLE,
            "message": body,
            "data": {
                "tag": situation_tag(token),
                "actions": [
                    {"action": _encode_action(BTN_SITUATION_STOP, situation_id), "title": stop}
                ],
            },
        },
    )


def standing_tag(situation_id: str) -> str:
    """Tag of everything said about one situation's standing permission."""
    return situation_tag(f"standing_{situation_id}")


async def deliver_standing_offer(
    hass: HomeAssistant, situation_id: str, title: str, question: str
) -> bool:
    """After a Yes: "Shall I do this without asking from now on?" — Yes / No."""
    yes, no = await _async_button_labels(hass)
    return await _notify_all(
        hass,
        {
            "title": title or _DEFAULT_TITLE,
            "message": question,
            "data": {
                "tag": standing_tag(situation_id),
                "actions": [
                    {"action": _encode_action(BTN_SITUATION_ALWAYS, situation_id), "title": yes},
                    {"action": _encode_action(BTN_SITUATION_KEEP, situation_id), "title": no},
                ],
            },
        },
    )


async def deliver_standing_notice(
    hass: HomeAssistant, situation_id: str, title: str, message: str
) -> bool:
    """What became of the standing permission (it replaces the offer where it is still up)."""
    return await deliver_situation_followup(hass, f"standing_{situation_id}", title, message)


async def clear_standing_offer(hass: HomeAssistant, situation_id: str) -> bool:
    """One answer is the answer: take the offer down from every phone."""
    return await clear_situation_notification(hass, f"standing_{situation_id}")


# --- notices (spec §15) -----------------------------------------------------


def notice_tag(situation_id: str) -> str:
    """Tag of a situation's notice: one per situation, the newest replaces the older."""
    return situation_tag(f"notice_{situation_id}")


async def deliver_notice(hass: HomeAssistant, situation_id: str, title: str, body: str) -> bool:
    """Tell every phone about something Laris cannot fix. One button, no Yes / No."""
    mute = await async_common_text(hass, *SITUATION_MUTE_LABEL)
    return await _notify_all(
        hass,
        {
            "title": title or _DEFAULT_TITLE,
            "message": body,
            "data": {
                "tag": notice_tag(situation_id),
                "actions": [
                    {"action": _encode_action(BTN_SITUATION_MUTE, situation_id), "title": mute}
                ],
            },
        },
    )


async def deliver_notice_followup(
    hass: HomeAssistant, situation_id: str, title: str, message: str
) -> bool:
    """A plain message in the notice's place (after "Don't tell me again")."""
    return await deliver_situation_followup(hass, f"notice_{situation_id}", title, message)


async def clear_notice(hass: HomeAssistant, situation_id: str) -> bool:
    """Take a notice down from every phone: it is no longer the case."""
    return await clear_situation_notification(hass, f"notice_{situation_id}")
