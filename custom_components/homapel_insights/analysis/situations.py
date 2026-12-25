"""Situation rules (HA-free) — LARIS_SITUATIONS_SPEC.md §4 A2–A5.

A situation is data the cloud authored for this home: trigger + conditions +
one action + texts + mode. Everything that can be decided without a running
Home Assistant is decided here so it can be tested without one:

* reading the A2 list, and refusing what version 1 does not allow (HA's own
  validators accept far more: templates, device triggers, events…),
* which situations to arm, re-arm or drop after a new list,
* what goes into the `fired` snapshot,
* reading the cloud's answer to `fired`,
* when an unanswered ask is over,
* whether a fire is asked about or acted on, and what happens to a mode change
  a notification button asked for (A5),
* what a notice is (spec §15): a situation with no action, which Laris can only
  tell about — and what the edge refuses to do for one.

`situations.py` (HA-coupled) arms the configs with HA's trigger and condition
helpers and feeds these functions.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .inventory import INVENTORY_DOMAINS
from .safe_actions import contains_template, is_entity_id

MODE_OFF = "off"
MODE_ASK = "ask"
MODE_ACT = "act"
WATCHED_MODES = frozenset({MODE_ASK, MODE_ACT})

# Spec §15. An offer comes with an action Laris may run; a notice has none and
# is only ever told. A list item without a `type` is an offer.
TYPE_OFFER = "offer"
TYPE_NOTICE = "notice"
KNOWN_TYPES = frozenset({TYPE_OFFER, TYPE_NOTICE})

# What the cloud may author in version 1 (A2). The edge refuses anything else.
ALLOWED_TRIGGERS = frozenset({"state", "numeric_state", "time", "sun"})
ALLOWED_CONDITIONS = frozenset({"state", "numeric_state", "time", "sun", "and", "or", "not"})
_GROUP_CONDITIONS = frozenset({"and", "or", "not"})
_NEEDS_ENTITY = frozenset({"state", "numeric_state"})
# Keys that have no business in a version-1 config, whatever the platform.
_FORBIDDEN_KEYS = frozenset({"value_template", "device_id", "domain", "variables"})
_MAX_TRIGGERS = 10
_MAX_CONDITION_DEPTH = 5

ARMED = "armed"
INVALID = "invalid"
# The cloud stores at most this much of an arming error (A2b).
_MAX_ERROR_CHARS = 500

# A3 `snapshot`: at most this many entities, and only device states — never a
# person, a tracker or anything else the inventory would not carry.
MAX_SNAPSHOT_ENTITIES = 50

# An ask nobody answered is over after this long (A4 `expired`).
ASK_LIFETIME = timedelta(hours=12)
# The same situation does not call the cloud twice inside this window. The
# cloud owns cooldown and the daily cap; this only keeps a flapping sensor
# from turning into a request per state change.
MIN_FIRE_SPACING = timedelta(minutes=5)

FEEDBACK_ACCEPTED = "accepted"
FEEDBACK_REJECTED = "rejected"
FEEDBACK_EXPIRED = "expired"

DECISION_NOTIFY = "notify"
KIND_ASK = "ask"
KIND_ACTED = "acted"
KIND_NOTICE = "notice"
_KNOWN_KINDS = frozenset({KIND_ASK, KIND_ACTED, KIND_NOTICE})
# `suppress` reasons that mean "your list is out of date" — fetch it again.
STALE_REASONS = frozenset({"stale_revision", "mode_off"})

# A5: who asked for the mode change, and how the cloud took it.
MODE_SOURCE_NOTIFICATION = "notification"
MODE_DONE = "done"
# Nothing answered, or the cloud / the key is the problem: worth sending again.
MODE_RETRY = "retry"
# 409 `act_not_allowed`: this situation may not run unasked.
MODE_REFUSED = "refused"
# Any other refusal (the situation is gone…): sending it again cannot help.
MODE_DROPPED = "dropped"


@dataclass(frozen=True)
class Situation:
    """One A2 item, reduced to what the edge uses."""

    situation_id: str
    revision: int
    mode: str
    trigger: list[dict[str, Any]]
    condition: list[dict[str, Any]]
    action: dict[str, Any]
    key: str = ""
    watch_entities: tuple[str, ...] = ()
    ask_title: str = ""
    ask_body: str = ""
    acted_title: str = ""
    acted_body: str = ""
    can_act: bool = False
    type: str = TYPE_OFFER

    @property
    def watched(self) -> bool:
        return self.mode in WATCHED_MODES

    @property
    def is_notice(self) -> bool:
        """Nothing to run: Laris can only tell about it (spec §15)."""
        return self.type == TYPE_NOTICE


@dataclass(frozen=True)
class ArmingResult:
    """One line of the A2b report."""

    situation_id: str
    revision: int
    status: str
    error: str | None = None

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "situation_id": self.situation_id,
            "revision": self.revision,
            "status": self.status,
        }
        if self.error:
            wire["error"] = self.error[:_MAX_ERROR_CHARS]
        return wire


def invalid(situation_id: str, revision: int, error: str) -> ArmingResult:
    return ArmingResult(situation_id, revision, INVALID, error)


def armed(situation_id: str, revision: int) -> ArmingResult:
    return ArmingResult(situation_id, revision, ARMED)


# --- shape -----------------------------------------------------------------


def _entity_ids_error(config: Mapping[str, Any], kind: str, *, required: bool) -> str | None:
    if "entity_id" not in config:
        return f"{kind} needs an entity_id" if required else None
    raw = config["entity_id"]
    ids = [raw] if isinstance(raw, str) else raw
    if not isinstance(ids, list) or not ids:
        return f"{kind}: entity_id must name at least one entity"
    for entity_id in ids:
        if not is_entity_id(entity_id):
            return f"{kind}: {entity_id!r} is not an explicit entity id"
    return None


def _common_error(config: Any, kind: str) -> str | None:
    if not isinstance(config, Mapping):
        return f"{kind} must be a mapping"
    if forbidden := set(config) & _FORBIDDEN_KEYS:
        return f"{kind}: {sorted(forbidden)} is not allowed"
    if contains_template(config):
        return f"{kind}: templates are not allowed"
    return None


def trigger_error(config: Any) -> str | None:
    """Why this trigger config is outside version 1, or None."""
    if error := _common_error(config, "trigger"):
        return error
    platform = config.get("platform", config.get("trigger"))
    if platform not in ALLOWED_TRIGGERS:
        return f"trigger platform {platform!r} is not allowed"
    return _entity_ids_error(config, f"{platform} trigger", required=platform in _NEEDS_ENTITY)


def condition_error(config: Any, depth: int = 0) -> str | None:
    """Why this condition config is outside version 1, or None."""
    if depth > _MAX_CONDITION_DEPTH:
        return "conditions are nested too deeply"
    if error := _common_error(config, "condition"):
        return error
    kind = config.get("condition")
    if kind not in ALLOWED_CONDITIONS:
        return f"condition {kind!r} is not allowed"
    if kind in _GROUP_CONDITIONS:
        nested = config.get("conditions")
        if not isinstance(nested, list) or not nested:
            return f"{kind} condition needs a list of conditions"
        for sub in nested:
            if error := condition_error(sub, depth + 1):
                return error
        return None
    return _entity_ids_error(config, f"{kind} condition", required=kind in _NEEDS_ENTITY)


def shape_error(trigger: Any, condition: Any) -> str | None:
    """Why a situation's trigger/condition lists are outside version 1, or None."""
    if not isinstance(trigger, list) or not trigger:
        return "a situation needs at least one trigger"
    if len(trigger) > _MAX_TRIGGERS:
        return "too many triggers"
    for config in trigger:
        if error := trigger_error(config):
            return error
    if not isinstance(condition, list):
        return "condition must be a list"
    for config in condition:
        if error := condition_error(config):
            return error
    return None


# --- reading the A2 list ---------------------------------------------------


def _text(raw: Any) -> tuple[str, str]:
    if not isinstance(raw, Mapping):
        return "", ""
    return str(raw.get("title") or ""), str(raw.get("body") or "")


@dataclass(frozen=True)
class ParsedList:
    situations: list[Situation] = field(default_factory=list)
    # Listed but unusable: reported back as `invalid` (A2b).
    rejected: list[ArmingResult] = field(default_factory=list)


def parse_situations(body: Any) -> ParsedList:
    """Read an A2 body. Unknown fields are ignored; an item without an id is skipped.

    An item in a mode the edge does not know is read as `off`: not watched, not
    reported — a newer cloud must not get its situation retired for it. An item
    of a `type` the edge does not know is never armed, and reported `invalid`
    when the list wants it watched.

    A notice (spec §15) is read without an action, without `can_act` and without
    an `acted_text`, whatever the item carries: nothing downstream can run or
    grant what was never read. One that does carry an action is refused.
    """
    items = body.get("situations") if isinstance(body, Mapping) else None
    parsed = ParsedList()
    if not isinstance(items, list):
        return parsed
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        situation_id = raw.get("situation_id")
        revision = raw.get("revision")
        if not isinstance(situation_id, str) or not situation_id or situation_id in seen:
            continue
        if not isinstance(revision, int) or isinstance(revision, bool):
            continue
        seen.add(situation_id)

        mode = raw.get("mode")
        if not isinstance(mode, str) or mode not in WATCHED_MODES:
            mode = MODE_OFF
        kind = raw.get("type")
        if kind is None:
            kind = TYPE_OFFER
        if not isinstance(kind, str) or kind not in KNOWN_TYPES:
            if mode != MODE_OFF:
                parsed.rejected.append(
                    invalid(situation_id, revision, f"unknown situation type {str(kind)[:40]!r}")
                )
            continue
        notice = kind == TYPE_NOTICE
        trigger, condition = raw.get("trigger"), raw.get("condition", [])
        action = raw.get("action")
        if mode != MODE_OFF and (error := shape_error(trigger, condition)):
            parsed.rejected.append(invalid(situation_id, revision, error))
            continue
        if mode != MODE_OFF and notice and action:
            error = "a notice cannot have an action"
            parsed.rejected.append(invalid(situation_id, revision, error))
            continue
        ask_title, ask_body = _text(raw.get("ask_text"))
        if mode != MODE_OFF and not ask_body:
            parsed.rejected.append(invalid(situation_id, revision, "ask_text has no body"))
            continue
        acted_title, acted_body = ("", "") if notice else _text(raw.get("acted_text"))
        watch = raw.get("watch_entities")
        parsed.situations.append(
            Situation(
                situation_id=situation_id,
                revision=revision,
                mode=mode,
                trigger=list(trigger) if isinstance(trigger, list) else [],
                condition=list(condition) if isinstance(condition, list) else [],
                action=dict(action) if isinstance(action, Mapping) and not notice else {},
                key=str(raw.get("key") or ""),
                watch_entities=tuple(e for e in watch if isinstance(e, str))
                if isinstance(watch, list)
                else (),
                ask_title=ask_title,
                ask_body=ask_body,
                acted_title=acted_title,
                acted_body=acted_body,
                can_act=raw.get("can_act") is True and not notice,
                type=kind,
            )
        )
    return parsed


# --- arming plan -----------------------------------------------------------


@dataclass(frozen=True)
class ArmingPlan:
    """What to do with the watchers after a new list."""

    # Arm from scratch: new, or a new revision (drop the old watcher first).
    arm: list[Situation] = field(default_factory=list)
    # Same revision as the armed one: keep the watcher, take the new data.
    keep: list[Situation] = field(default_factory=list)
    # Watchers to remove: gone from the list, switched off, or about to re-arm.
    drop: list[str] = field(default_factory=list)


def plan_arming(armed_revisions: Mapping[str, int], listed: Collection[Situation]) -> ArmingPlan:
    """Compare what is armed (id → revision) with the cloud's list."""
    plan = ArmingPlan()
    wanted: set[str] = set()
    for situation in listed:
        if not situation.watched:
            continue
        wanted.add(situation.situation_id)
        if armed_revisions.get(situation.situation_id) == situation.revision:
            plan.keep.append(situation)
        else:
            plan.arm.append(situation)
    rearmed = {s.situation_id for s in plan.arm}
    for situation_id in armed_revisions:
        if situation_id not in wanted or situation_id in rearmed:
            plan.drop.append(situation_id)
    return plan


# --- fired -----------------------------------------------------------------


def snapshot_entity_ids(watch_entities: Collection[str]) -> list[str]:
    """Which of a situation's `watch_entities` may go into the A3 snapshot."""
    kept: list[str] = []
    for entity_id in watch_entities:
        if not is_entity_id(entity_id) or entity_id in kept:
            continue
        if entity_id.split(".", 1)[0] not in INVENTORY_DOMAINS:
            continue
        kept.append(entity_id)
    return kept[:MAX_SNAPSHOT_ENTITIES]


def fire_allowed(last_call_at: datetime | None, now: datetime) -> bool:
    """May this situation call the cloud again?"""
    return last_call_at is None or now - last_call_at >= MIN_FIRE_SPACING


@dataclass(frozen=True)
class FiredDecision:
    """The cloud's answer to A3, reduced to what the edge acts on."""

    notify: bool
    event_id: str | None = None
    kind: str | None = None
    title: str = ""
    body: str = ""
    offer_standing: bool = False
    reason: str | None = None

    @property
    def list_is_stale(self) -> bool:
        return not self.notify and self.reason in STALE_REASONS


def parse_fired_response(body: Any) -> FiredDecision:
    """Read an A3 response. Anything that is not a complete `notify` is a suppress."""
    if not isinstance(body, Mapping):
        return FiredDecision(notify=False)
    reason = body.get("reason") if isinstance(body.get("reason"), str) else None
    event_id = body.get("event_id") if isinstance(body.get("event_id"), str) else None
    notification = body.get("notification")
    if body.get("decision") != DECISION_NOTIFY or not isinstance(notification, Mapping):
        return FiredDecision(notify=False, event_id=event_id, reason=reason)
    kind, text = notification.get("kind"), notification.get("body")
    if not event_id or kind not in _KNOWN_KINDS or not isinstance(text, str) or not text:
        return FiredDecision(notify=False, event_id=event_id, reason=reason)
    return FiredDecision(
        notify=True,
        event_id=event_id,
        kind=kind,
        title=str(notification.get("title") or ""),
        body=text,
        offer_standing=notification.get("offer_standing") is True,
        reason=reason,
    )


# --- open asks -------------------------------------------------------------


def ask_expired(sent_at: datetime, now: datetime) -> bool:
    """Has an unanswered ask outlived its 12 hours?"""
    return now - sent_at >= ASK_LIFETIME


# --- ask or act ------------------------------------------------------------


def fire_mode(situation: Situation, *, action_safe: bool, revoked: bool) -> str:
    """How a fire of this situation is handled: `ask` or `act`.

    The edge acts on its own only when all of this holds, whatever the list says:
    the mode is `act`, the cloud marks the situation `can_act`, the action is in
    the Safe class of spec §6 (`action_safe`, checked here on the edge), the
    list carries the text to tell afterwards, and nobody in the home has taken
    the permission back since (`revoked`). Anything less is asked about.
    A notice is never acted on: it has nothing to run.
    """
    if (
        not situation.is_notice
        and situation.mode == MODE_ACT
        and situation.can_act
        and action_safe
        and bool(situation.acted_body)
        and not revoked
    ):
        return MODE_ACT
    return MODE_ASK


def standing_offer_allowed(situation: Situation, *, offered: bool, action_safe: bool) -> bool:
    """After a Yes: may the edge ask "without asking from now on?" (A3 `offer_standing`)."""
    return (
        offered
        and not situation.is_notice
        and situation.mode == MODE_ASK
        and situation.can_act
        and action_safe
        and bool(situation.acted_body)
    )


def is_revoked(change: Any) -> bool:
    """Does this kept mode change take the standing permission back?"""
    return isinstance(change, Mapping) and change.get("mode") == MODE_ASK


def is_muted(change: Any) -> bool:
    """Does this kept mode change switch the situation off ("Don't tell me again")?"""
    return isinstance(change, Mapping) and change.get("mode") == MODE_OFF


def notice_allowed(situation: Situation, *, muted: bool) -> bool:
    """May a fire of this notice be told? Not once somebody said "Don't tell me again"."""
    return situation.is_notice and situation.watched and not muted


def settled_mode_changes(
    changes: Mapping[str, Mapping[str, Any]], listed: Collection[Situation]
) -> list[str]:
    """Which kept mode changes a freshly fetched list has made moot.

    A change is kept as `{mode, revision, send}`: `send` while the cloud has not
    answered it, and — for a revoke — for as long as the list still says `act`,
    so the home stops acting from the tap on, not from the next fetch on. The
    same holds for "Don't tell me again": kept until the list says `off`.
    """
    by_id = {situation.situation_id: situation for situation in listed}
    settled: list[str] = []
    for situation_id, change in changes.items():
        situation = by_id.get(situation_id)
        if situation is None:
            settled.append(situation_id)  # no such situation any more
        elif change.get("mode") == MODE_OFF and situation.mode == MODE_OFF:
            settled.append(situation_id)  # the list has switched it off
        elif change.get("mode") == MODE_ASK and situation.mode != MODE_ACT:
            settled.append(situation_id)  # the list no longer lets it act
        elif change.get("mode") == MODE_ACT and situation.mode == MODE_ACT:
            settled.append(situation_id)  # already granted
        elif not change.get("send") and situation.revision != change.get("revision"):
            # The cloud answered, and the situation has changed since: the list
            # is the newer word.
            settled.append(situation_id)
    return settled
