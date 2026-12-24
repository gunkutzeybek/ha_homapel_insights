"""Signed calls to the cloud ingest API: observations, feedback, inventory.

Pull model: the POST response carries this unit's pending suggestions (decision
#5), which the caller delivers as HA notifications. Phase 0 keeps retry/offline
buffering minimal; Phase 1 adds backoff + a Store-backed outbox.

Auth failures are the one class of error the customer has to act on, so they are
surfaced instead of logged:

* **401** — the key was rotated or revoked. Starts a reauth flow, which HA shows
  as a fixable repair ("Reconfigure Laris Insights") leading to `reauth_confirm`.
* **403** — the key is fine but the subscription is not live. Raises the
  `unit_not_active` repair issue pointing at the dashboard.

Both are cleared by the next successful call.

The observation and feedback routes speak wire version 2; the Laris Situations
routes (inventory, situations, fired, feedback on a fired event, mode change)
are version 3 — see `const.py`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .analysis.situations import (
    MODE_DONE,
    MODE_DROPPED,
    MODE_REFUSED,
    MODE_RETRY,
    MODE_SOURCE_NOTIFICATION,
)
from .const import (
    DASHBOARD_URL,
    DOMAIN,
    ISSUE_UNIT_NOT_ACTIVE,
    SCHEMA_VERSION,
    SITUATIONS_SCHEMA_VERSION,
)

_LOGGER = logging.getLogger(__name__)

# `/insights/feedback` 403s a suggestion that belongs to a different unit. That
# is not a subscription problem, so it must not raise the repair issue.
CODE_NOT_YOUR_SUGGESTION = "not_your_suggestion"

# A fired situation waits on the cloud's answer before anybody is asked, and an
# answer waits on nothing: neither may hang on a slow connection.
_SITUATION_TIMEOUT = ClientTimeout(total=15)
# Refusals that say nothing about the request itself: worth another try later.
_RETRY_STATUSES = frozenset({401, 403, 408, 429})


@dataclass(frozen=True)
class SituationsFetch:
    """Outcome of one `GET /v1/insights/situations` (A2)."""

    # False: the call did not go through — keep what is armed, try again later.
    ok: bool
    # True on a 304: the list the edge holds is still the cloud's.
    not_modified: bool = False
    body: dict[str, Any] = field(default_factory=dict)
    etag: str | None = None


async def _error_code(resp: ClientResponse) -> str | None:
    """Read `code` out of the cloud's {"error": {...}} envelope, if it has one.

    FastAPI wraps an HTTPException `detail` in {"detail": ...}, so the envelope
    can be at either level; anything unparsable reads as "no code".
    """
    try:
        body = await resp.json()
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    envelope = body.get("detail", body)
    if isinstance(envelope, dict) and isinstance(error := envelope.get("error"), dict):
        code = error.get("code")
        return str(code) if code is not None else None
    return None


class InsightsUploader:
    def __init__(
        self,
        hass: HomeAssistant,
        session: ClientSession,
        base_url: str,
        api_key: str,
        entry: ConfigEntry,
    ) -> None:
        self._hass = hass
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._entry = entry

    # --- repair issues ------------------------------------------------------

    @property
    def _not_active_issue_id(self) -> str:
        return f"{ISSUE_UNIT_NOT_ACTIVE}_{self._entry.entry_id}"

    async def _handle_error_status(self, resp: ClientResponse) -> None:
        """Turn a 401/403 into something the customer can actually see."""
        if resp.status == 401:
            # HA renders the reauth flow as its own repair issue; raising a
            # second one for the same problem would just double the noise.
            self._entry.async_start_reauth(self._hass)
        elif resp.status == 403 and await _error_code(resp) != CODE_NOT_YOUR_SUGGESTION:
            # A 403 from the auth dependency means the subscription is not live.
            # /feedback also 403s a suggestion belonging to another unit, which
            # says nothing about the subscription — that one is just a bug.
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self._not_active_issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_UNIT_NOT_ACTIVE,
                translation_placeholders={"dashboard_url": DASHBOARD_URL},
                learn_more_url=DASHBOARD_URL,
            )

    def _clear_auth_issues(self) -> None:
        ir.async_delete_issue(self._hass, DOMAIN, self._not_active_issue_id)

    # --- calls --------------------------------------------------------------

    async def upload(self, request: dict) -> list[dict]:
        """POST an ObservationUploadRequest; return the response's pending suggestions.

        Returns an empty list on any error (failures are non-fatal and retried on
        the next poll — the cloud re-analyzes a trailing window each tick).
        """
        url = f"{self._base_url}/v1/insights/observations"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        try:
            async with self._session.post(url, json=request, headers=headers) as resp:
                if resp.status != 200:
                    await self._handle_error_status(resp)
                    _LOGGER.warning("insights upload failed: HTTP %s", resp.status)
                    return []
                self._clear_auth_issues()
                data = await resp.json()
                return data.get("pending_suggestions", [])
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning("insights upload error: %s", err)
            return []

    async def send_feedback(self, suggestion_id: str, action: str) -> None:
        """POST a user action on a suggestion (§6.3)."""
        url = f"{self._base_url}/v1/insights/feedback"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        body = {
            "schema_version": SCHEMA_VERSION,
            "suggestion_id": suggestion_id,
            "action": action,
        }
        try:
            async with self._session.post(url, json=body, headers=headers) as resp:
                if resp.status != 200:
                    await self._handle_error_status(resp)
                    _LOGGER.warning("insights feedback failed: HTTP %s", resp.status)
                else:
                    self._clear_auth_issues()
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning("insights feedback error: %s", err)

    async def upload_inventory(self, body: dict) -> str | None:
        """POST the home's inventory (LARIS_SITUATIONS_SPEC.md §4 A1).

        Returns the cloud's `status` (`unchanged` | `queued`), or None when the
        upload did not go through — the caller retries on the next poll.
        """
        url = f"{self._base_url}/v1/insights/inventory"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        try:
            async with self._session.post(url, json=body, headers=headers) as resp:
                if resp.status == 404:
                    # A cloud that predates Laris Situations has no such route.
                    _LOGGER.debug("the cloud does not accept inventories yet (HTTP 404)")
                    return None
                if resp.status != 200:
                    await self._handle_error_status(resp)
                    _LOGGER.warning("inventory upload failed: HTTP %s", resp.status)
                    return None
                self._clear_auth_issues()
                data = await resp.json()
                return str(data.get("status", "queued"))
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning("inventory upload error: %s", err)
            return None

    # --- Laris Situations (wire v3) ----------------------------------------

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}"}

    async def fetch_situations(self, etag: str | None) -> SituationsFetch:
        """GET the home's situations (spec A2), conditional on `etag`."""
        url = f"{self._base_url}/v1/insights/situations"
        headers = self._headers
        if etag:
            headers["If-None-Match"] = etag
        try:
            async with self._session.get(
                url, headers=headers, timeout=_SITUATION_TIMEOUT
            ) as resp:
                if resp.status == 304:
                    self._clear_auth_issues()
                    return SituationsFetch(ok=True, not_modified=True, etag=etag)
                if resp.status == 404:
                    # A cloud that predates Laris Situations has no such route.
                    _LOGGER.debug("the cloud has no situations yet (HTTP 404)")
                    return SituationsFetch(ok=False)
                if resp.status != 200:
                    await self._handle_error_status(resp)
                    _LOGGER.warning("situations fetch failed: HTTP %s", resp.status)
                    return SituationsFetch(ok=False)
                self._clear_auth_issues()
                body = await resp.json()
                if not isinstance(body, dict):
                    _LOGGER.warning("situations fetch returned something that is not an object")
                    return SituationsFetch(ok=False)
                return SituationsFetch(ok=True, body=body, etag=resp.headers.get("ETag"))
        except (ClientError, TimeoutError, ValueError) as err:
            _LOGGER.warning("situations fetch error: %s", err)
            return SituationsFetch(ok=False)

    async def _post_situations(self, path: str, body: dict, what: str) -> tuple[int, Any] | None:
        """POST a v3 body. Returns (status, json) or None when nothing answered."""
        url = f"{self._base_url}/v1/insights/situations{path}"
        payload = {"schema_version": SITUATIONS_SCHEMA_VERSION, **body}
        try:
            async with self._session.post(
                url, json=payload, headers=self._headers, timeout=_SITUATION_TIMEOUT
            ) as resp:
                if resp.status != 200:
                    await self._handle_error_status(resp)
                    _LOGGER.warning("%s failed: HTTP %s", what, resp.status)
                    return resp.status, None
                self._clear_auth_issues()
                try:
                    return 200, await resp.json()
                except ValueError:
                    return 200, None
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning("%s error: %s", what, err)
            return None

    async def report_situations(self, results: list[dict]) -> bool:
        """POST what was armed and what was refused (spec A2b)."""
        answer = await self._post_situations("/report", {"results": results}, "situation report")
        return answer is not None and answer[0] == 200

    async def situation_fired(self, situation_id: str, body: dict) -> dict | None:
        """POST a fire (spec A3). None = no usable answer: the edge stays quiet."""
        answer = await self._post_situations(f"/{situation_id}/fired", body, "situation fired")
        if answer is None or answer[0] != 200 or not isinstance(answer[1], dict):
            return None
        return answer[1]

    async def situation_feedback(self, event_id: str, action: str, executed: bool) -> bool:
        """POST the answer to a fired event (spec A4).

        False only when it is worth sending again: nothing answered, the cloud
        failed, or the key / subscription is the problem. Any other refusal
        (an event the cloud does not know) is dropped — repeating it cannot help.
        """
        answer = await self._post_situations(
            f"/events/{event_id}/feedback",
            {"action": action, "executed": executed},
            "situation feedback",
        )
        if answer is None:
            return False
        return answer[0] < 500 and answer[0] not in _RETRY_STATUSES

    async def set_situation_mode(self, situation_id: str, mode: str) -> str:
        """POST a mode change a notification button asked for (spec A5).

        Returns how the cloud took it: `MODE_DONE`, `MODE_REFUSED` (409: this
        situation may not run unasked), `MODE_RETRY` (nothing answered, the
        cloud failed, or the key / subscription is the problem) or
        `MODE_DROPPED` (any other refusal — the situation is gone).
        """
        answer = await self._post_situations(
            f"/{situation_id}/mode",
            {"mode": mode, "source": MODE_SOURCE_NOTIFICATION},
            "situation mode change",
        )
        if answer is None or answer[0] >= 500 or answer[0] in _RETRY_STATUSES:
            return MODE_RETRY
        if answer[0] == 200:
            return MODE_DONE
        return MODE_REFUSED if answer[0] == 409 else MODE_DROPPED
