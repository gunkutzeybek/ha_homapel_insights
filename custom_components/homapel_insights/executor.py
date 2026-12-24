"""Execute the action the cloud attached to an accepted suggestion.

The cloud only ships the *idea* (suggestion text + an `automation_draft`); the
side effect runs here on the edge, because only the edge has a path into the
home. Dispatch is by `action.kind`:

  install_automation → install a standing HA automation (persists + recurs),
                       keyed by suggestion_id for idempotency.
  run_action         → run the draft's action steps once now (one-shot).

Everything fails soft: a bad draft logs and returns False rather than killing
the notification-action handler.

Laris Situations actions take a different, narrower path
(`execute_situation_action`): they are not scripts but a list of service calls,
and every one is checked against the safe-action table of
LARIS_SITUATIONS_SPEC.md §6 right before it runs — whatever the cloud sent and
whatever was checked when the situation was armed.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Collection
from typing import Any

from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_ENTITY_ID
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.script import Script
from homeassistant.util.yaml import load_yaml, save_yaml

from .analysis.safe_actions import ActionCheck, check_action
from .const import DOMAIN, KIND_INSTALL_AUTOMATION, KIND_RUN_ACTION

_LOGGER = logging.getLogger(__name__)

_AUTOMATIONS_FILE = "automations.yaml"


async def execute_accepted_action(
    hass: HomeAssistant, suggestion_id: str, kind: str, draft: dict[str, Any] | None
) -> bool:
    """Run the accepted suggestion's side effect. Returns True on success."""
    if kind == KIND_INSTALL_AUTOMATION:
        return await _install_automation(hass, suggestion_id, draft)
    if kind == KIND_RUN_ACTION:
        return await _run_once(hass, suggestion_id, draft)
    _LOGGER.debug("suggestion %s kind %r has no executable action", suggestion_id, kind)
    return False


def _action_steps(draft: dict[str, Any] | None) -> list | None:
    """Pull the executable action sequence out of a draft, if present."""
    if not isinstance(draft, dict):
        return None
    steps = draft.get("action") or draft.get("sequence")
    if not isinstance(steps, list) or not steps:
        return None
    return steps


async def _run_once(
    hass: HomeAssistant, suggestion_id: str, draft: dict[str, Any] | None
) -> bool:
    """Execute the draft's action steps a single time (no trigger installed)."""
    steps = _action_steps(draft)
    if steps is None:
        _LOGGER.warning("run_action suggestion %s has no action steps", suggestion_id)
        return False
    alias = (draft or {}).get("alias", f"{DOMAIN} {suggestion_id}")
    script = Script(hass, steps, alias, DOMAIN)
    try:
        await script.async_run(context=Context())
    except Exception:  # never let a bad draft crash the event handler
        _LOGGER.exception("run_action failed for suggestion %s", suggestion_id)
        return False
    _LOGGER.info("ran one-shot action for suggestion %s", suggestion_id)
    return True


async def _install_automation(
    hass: HomeAssistant, suggestion_id: str, draft: dict[str, Any] | None
) -> bool:
    """Append the draft to automations.yaml and reload.

    Assumes the default config layout (`automation: !include automations.yaml`).
    The automation `id` is the suggestion_id, so re-accepting the same
    suggestion replaces rather than duplicates it.
    """
    if _action_steps(draft) is None:
        _LOGGER.warning(
            "install_automation suggestion %s has no action steps", suggestion_id
        )
        return False

    path = hass.config.path(_AUTOMATIONS_FILE)
    automation = {**draft, "id": suggestion_id}

    try:
        await hass.async_add_executor_job(_upsert_automation, path, automation)
    except Exception:  # malformed file, non-default layout, permissions, …
        _LOGGER.exception(
            "could not install automation for suggestion %s (is %s a plain "
            "list-style automations file?)",
            suggestion_id,
            _AUTOMATIONS_FILE,
        )
        return False

    await hass.services.async_call("automation", "reload", blocking=True)
    _LOGGER.info("installed automation for suggestion %s", suggestion_id)
    return True


def _upsert_automation(path: str, automation: dict[str, Any]) -> None:
    """Load automations.yaml (a list), upsert by id, write it back.

    Runs in the executor — synchronous file IO only.
    """
    existing: list = []
    if os.path.exists(path):
        loaded = load_yaml(path)
        if isinstance(loaded, list):
            existing = loaded
        elif loaded:  # file exists but isn't a plain list — refuse to clobber it
            raise ValueError(f"{path} is not a list-style automations file")

    new_id = automation["id"]
    deduped = [a for a in existing if not (isinstance(a, dict) and a.get("id") == new_id)]
    deduped.append(automation)
    save_yaml(path, deduped)


# --- Laris Situations -------------------------------------------------------


def entity_device_class(hass: HomeAssistant, entity_id: str) -> str | None:
    """An entity's device class: its state first, the registry as a fallback."""
    if (state := hass.states.get(entity_id)) and (
        device_class := state.attributes.get(ATTR_DEVICE_CLASS)
    ):
        return str(device_class)
    if entry := er.async_get(hass).async_get(entity_id):
        device_class = entry.device_class or entry.original_device_class
        return str(device_class) if device_class else None
    return None


def check_situation_action(hass: HomeAssistant, action: Any) -> ActionCheck:
    """Classify a situation's action against the safe-action table (spec §6)."""
    return check_action(action, lambda entity_id: entity_device_class(hass, entity_id))


async def execute_situation_action(
    hass: HomeAssistant,
    situation_id: str,
    action: Any,
    *,
    mode: str,
    known_entities: Collection[str] | None = None,
) -> bool:
    """Run a situation's action, if the safe-action table allows it in `mode`.

    `mode` is how the action came to run: `ask` (a person said Yes) or `act`
    (nobody was asked). `known_entities` is the home's inventory: a target
    outside it is refused, whatever the service. Nothing runs unless every
    call passes; returns True only when every service call went through.
    """
    check = check_situation_action(hass, action)
    if not check.allowed_in(mode):
        _LOGGER.warning(
            "refusing the action of situation %s in mode %s: %s",
            situation_id,
            mode,
            check.reason or f"{check.action_class} actions need a Yes",
        )
        return False
    for call in check.calls:
        if missing := [e for e in call.entity_ids if hass.states.get(e) is None]:
            _LOGGER.warning(
                "refusing the action of situation %s: %s does not exist", situation_id, missing
            )
            return False
        if known_entities is not None and (
            unknown := [e for e in call.entity_ids if e not in known_entities]
        ):
            _LOGGER.warning(
                "refusing the action of situation %s: %s is not in this home's inventory",
                situation_id,
                unknown,
            )
            return False

    context = Context()
    try:
        for call in check.calls:
            await hass.services.async_call(
                call.domain,
                call.service,
                {**call.data, ATTR_ENTITY_ID: list(call.entity_ids)},
                blocking=True,
                context=context,
            )
    except Exception:  # an unknown service, a device that refuses, …
        _LOGGER.exception("the action of situation %s failed", situation_id)
        return False
    _LOGGER.info("ran the action of situation %s (%s)", situation_id, mode)
    return True
