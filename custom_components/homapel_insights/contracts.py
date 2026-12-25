"""Edge-side mirror of the §6 wire contracts (kept in sync with the cloud's
app/contracts.py). Plain dicts — Home Assistant core ships no pydantic — but the
shapes and `schema_version` are identical and must be versioned in lock-step.

§6.1 is now an ObservationUploadRequest of aggregated EntityWindow rollups, NOT
edge-computed verdicts. The cloud LLM does the analysis; the edge only ships
observations.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .analysis.automations import (
    MAX_ACTIONS,
    MAX_AUTOMATIONS,
    MAX_PLATFORM_LENGTH,
    MAX_SERVICE_LENGTH,
    MAX_TEXT_LENGTH,
    MAX_TRIGGERS,
    TRIGGER_KEYS,
)
from .analysis.inventory import MAX_ENTITIES, inventory_hash
from .analysis.models import EntityWindow
from .analysis.observation import to_observation
from .const import SCHEMA_VERSION, SITUATIONS_SCHEMA_VERSION

# ── A1 inventory (LARIS_SITUATIONS_SPEC.md §4 A1, §17.3) ─────────────────────
# Mirrors `InventoryUploadRequest` and, for `automations`, `InventoryAutomation`
# / `InventoryAutomationTrigger` / `InventoryAutomationAction`:
#
#   automations: [                       optional; absent = the edge does not
#     {                                  say, [] = the home has none
#       "triggers": [{"platform": str,   always; beyond it only:
#                     "event": str, "offset": "[-]HH:MM:SS",        (sun)
#                     "at": "HH:MM:SS",                             (time)
#                     "entity_id": [str], "to": [str], "from": [str],
#                     "above": number, "below": number}],  (state / numeric_state)
#       "actions": [{"service": str, "entity_ids": [str]}],
#       "partial": bool
#     }
#   ]
#
# No alias, no description, no automation entity id. Lists are sorted and
# deduplicated; the cloud refuses a key it does not know on these objects.
INVENTORY_MAX_ENTITIES = MAX_ENTITIES
INVENTORY_MAX_AUTOMATIONS = MAX_AUTOMATIONS
AUTOMATION_MAX_TRIGGERS = MAX_TRIGGERS
AUTOMATION_MAX_ACTIONS = MAX_ACTIONS
AUTOMATION_TRIGGER_KEYS = TRIGGER_KEYS
AUTOMATION_ACTION_KEYS = frozenset({"service", "entity_ids"})
AUTOMATION_KEYS = frozenset({"triggers", "actions", "partial"})
AUTOMATION_PLATFORM_MAX_LENGTH = MAX_PLATFORM_LENGTH
AUTOMATION_SERVICE_MAX_LENGTH = MAX_SERVICE_LENGTH
AUTOMATION_TEXT_MAX_LENGTH = MAX_TEXT_LENGTH


def build_inventory_upload_request(
    *,
    ha_version: str,
    integration_version: str,
    language: str,
    timezone: str,
    home: dict[str, Any],
    entities: list[dict[str, Any]],
    automations: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Build an A1 InventoryUploadRequest body.

    `automations` None leaves the field out — what an edge before 0.7.0 sent,
    and what this one sends when it cannot read them. `schema_version` stays 3.
    """
    body: dict[str, Any] = {
        "schema_version": SITUATIONS_SCHEMA_VERSION,
        "inventory_hash": inventory_hash(
            language=language,
            timezone=timezone,
            home=home,
            entities=entities,
            automations=automations,
        ),
        "ha_version": ha_version,
        "integration_version": integration_version,
        "language": language,
        "timezone": timezone,
        "home": home,
        "entities": entities,
    }
    if automations is not None:
        body["automations"] = automations
    return body


def build_observation_window(window: EntityWindow) -> dict:
    """Build one §6.1 ObservationWindow from an EntityWindow.

    Straight field mapping — no analysis, no thresholds, no id (the cloud owns
    dedup, upserting one row per entity keyed on uuid5(unit_id, entity_id)).
    """
    return to_observation(window)


def build_observation_upload_request(
    *,
    window_start: datetime,
    window_end: datetime,
    had_presence_data: bool,
    observations: list[dict],
) -> dict:
    """Build a §6.1 ObservationUploadRequest body.

    `had_presence_data` tells the cloud whether any person/device_tracker history
    existed this tick, so it can tell "no away tags because everyone was home"
    from "no away tags because we have no presence data at all".
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "had_presence_data": had_presence_data,
        "observations": observations,
    }
