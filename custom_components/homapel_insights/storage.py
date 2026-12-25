"""HA Store wrapper: last-run cursor + queued feedback (HA-coupled).

Cloud dedupe is handled cloud-side (one upserted row per entity), so this keeps
only the small local state the edge owns: when we last ran, feedback actions
awaiting the next upload poll, which inventory the cloud last accepted, and the
Laris Situations state — the list the cloud last sent (with its ETag), the asks
that are still waiting for an answer, the notices that are up on a phone,
answers the cloud has not heard yet, and mode changes asked for on a
notification that are not settled yet.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_STORAGE_VERSION = 1


class InsightsStore:
    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store = Store(hass, _STORAGE_VERSION, f"{DOMAIN}.{entry_id}")
        self._data: dict[str, Any] = {
            "feedback_queue": [],
            "last_run": None,
            "pending_actions": {},
            "inventory": {},
            "situations": {},
            "open_asks": {},
            "open_notices": {},
            "situation_feedback": [],
            "mode_changes": {},
        }

    async def load(self) -> None:
        stored = await self._store.async_load()
        if stored:
            self._data = stored
        self._data.setdefault("feedback_queue", [])
        self._data.setdefault("last_run", None)
        self._data.setdefault("pending_actions", {})
        self._data.setdefault("inventory", {})
        self._data.setdefault("situations", {})
        self._data.setdefault("open_asks", {})
        self._data.setdefault("open_notices", {})
        self._data.setdefault("situation_feedback", [])
        self._data.setdefault("mode_changes", {})

    async def save(self) -> None:
        await self._store.async_save(self._data)

    def queue_feedback(self, suggestion_id: str, action: str) -> None:
        self._data["feedback_queue"].append({"suggestion_id": suggestion_id, "action": action})

    def drain_feedback(self) -> list[dict[str, str]]:
        queued = list(self._data["feedback_queue"])
        self._data["feedback_queue"] = []
        return queued

    def stash_action(self, suggestion_id: str, kind: str, draft: dict | None) -> None:
        """Remember a delivered suggestion's action so we can run it when the
        user later taps Accept (the notification event carries only the id)."""
        self._data["pending_actions"][suggestion_id] = {"kind": kind, "draft": draft}

    def pop_action(self, suggestion_id: str) -> dict | None:
        """Take the stashed action for a suggestion (removing it)."""
        return self._data["pending_actions"].pop(suggestion_id, None)

    @property
    def inventory_hash(self) -> str | None:
        """Hash of the inventory the cloud last accepted."""
        return self._data["inventory"].get("hash")

    @property
    def inventory_sent_at(self) -> str | None:
        """When that upload happened (ISO 8601, UTC)."""
        return self._data["inventory"].get("sent_at")

    def set_inventory_sent(self, inventory_hash: str, sent_at: str) -> None:
        self._data["inventory"] = {"hash": inventory_hash, "sent_at": sent_at}

    # --- Laris Situations ---------------------------------------------------

    @property
    def situations_etag(self) -> str | None:
        """ETag of the situations list the cloud last sent."""
        return self._data["situations"].get("etag")

    @property
    def situations_body(self) -> dict | None:
        """That list, as received (an A2 body)."""
        return self._data["situations"].get("body")

    def set_situations(self, body: dict, etag: str | None) -> None:
        self._data["situations"] = {"body": body, "etag": etag}

    @property
    def open_asks(self) -> dict[str, dict]:
        """Asks waiting for an answer, by the cloud's event id."""
        return self._data["open_asks"]

    def add_open_ask(self, event_id: str, ask: dict) -> None:
        self._data["open_asks"][event_id] = ask

    def pop_open_ask(self, event_id: str) -> dict | None:
        return self._data["open_asks"].pop(event_id, None)

    @property
    def open_notices(self) -> dict[str, dict]:
        """Notices that are up on a phone, by situation id (one per situation)."""
        return self._data["open_notices"]

    def set_open_notice(self, situation_id: str, notice: dict) -> None:
        self._data["open_notices"][situation_id] = notice

    def pop_open_notice(self, situation_id: str) -> dict | None:
        return self._data["open_notices"].pop(situation_id, None)

    def queue_situation_feedback(self, event_id: str, action: str, executed: bool) -> None:
        """Keep an answer the cloud could not be told (retried by the poll)."""
        self._data["situation_feedback"].append(
            {"event_id": event_id, "action": action, "executed": executed}
        )

    def drain_situation_feedback(self) -> list[dict]:
        queued = list(self._data["situation_feedback"])
        self._data["situation_feedback"] = []
        return queued

    @property
    def mode_changes(self) -> dict[str, dict]:
        """Mode changes a notification button asked for, by situation id.

        `{mode, revision, send}` — see `analysis.situations.settled_mode_changes`.
        """
        return self._data["mode_changes"]

    def set_mode_change(
        self, situation_id: str, mode: str, revision: int | None, *, send: bool
    ) -> None:
        self._data["mode_changes"][situation_id] = {
            "mode": mode,
            "revision": revision,
            "send": send,
        }

    def pop_mode_change(self, situation_id: str) -> dict | None:
        return self._data["mode_changes"].pop(situation_id, None)

    @property
    def last_run(self) -> str | None:
        return self._data.get("last_run")

    @last_run.setter
    def last_run(self, value: str) -> None:
        self._data["last_run"] = value
