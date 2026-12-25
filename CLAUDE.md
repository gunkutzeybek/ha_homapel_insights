# CLAUDE.md

Guidance for Claude (and humans) working in this repository.

---

## 1. What this is

**Laris Insights — edge** (`custom_components/homapel_insights/`, HA domain `homapel_insights`): the Home Assistant custom integration half of the **Laris** proactive layer. It runs inside the customer's HA, reads recorder history on an hourly poll, builds aggregated per-entity **observation windows** (on/off behaviour, home-vs-away context, energy context), minimizes them for privacy, uploads them to the cloud (`laris_insights`), and surfaces the suggestions the cloud returns as notifications (with accept/reject feedback and, for some suggestions, an on-edge action). The LLM lives **only** in the cloud; this side ships aggregates, never raw telemetry.

**Laris** is Homapel's voice-first smart-home AI. Sibling repos under `D:\Homapel\Projects\Aris\`: `agentic_service` (backend — **its `CLAUDE.md` §1a is the canonical business-model statement**), `laris_insights` (the cloud half, owns the ingest API), `homapel.agentic_assistant` (the voice integration, same API key), `dashboard`, `proactive_service` (design docs).

---

## 2. Business model & onboarding — B2C (decided 2026-08-23)

Laris was designed B2B (installer-provisioned homes, Basic/Pro plans, insights = **Pro-only**). **That is retired.** Laris is sold **B2C** — directly and through dealers — as **one subscription** (₺550/mo). The customer signs up on the dashboard, pays, is shown their **API key**, installs HA (or uses a Homapel-sold HA server), installs the Laris integrations through HACS and pastes the key. **The same key** configures `homapel_conversation` and this integration. Insights is **included in the plan**.

### Target customer path

1. HACS → custom repository (later: HACS default store) → install **Laris Insights** → restart.
2. Add the integration → paste the API key from `laris.homapel.com` → opt in to whole-home collection.
3. Suggestions appear as HA notifications once the cloud has enough history; the customer answers Evet/Hayır (Yes/No) and feedback goes back to the cloud.

### What exists today vs. what is left (this repo)

Onboarding was built out for B2C on 2026-08-24 (branch `b2c-onboarding`).

| Area | Today | Left to do |
|---|---|---|
| Config flow | Validates the key at setup against the voice backend's `GET /v1/units/status` (`voice_api.py`), prefills it from the `homapel_conversation` entry, and keeps the whole-home opt-in as the first gate — no network call without consent. Errors (`invalid_auth`, `forbidden`, `cannot_connect`, `unknown`, `consent_required`) in TR + EN | — |
| Reauth / reconfigure | `async_step_reauth` swaps a key rotated on the dashboard (the uploader starts it on a 401); `async_step_reconfigure` moves `cloud_base_url` / `voice_api_base` and re-checks the stored key | — |
| Entry identity | `unique_id` is the `unit_id` from `/v1/units/status`. Entries created before that (keyed on the api_key) are backfilled on the next setup — a rejected key raises `ConfigEntryAuthFailed`, an unreachable cloud `ConfigEntryNotReady` | Drop the backfill once no pre-0.4.0 entry can exist |
| Copy | "Your Laris API key (from the dashboard — the same one as Homapel Conversation)" in `strings.json` + `translations/{en,tr}.json`; README/info.md are a self-install guide with no "Pro unit" left | — |
| Cloud gate | The cloud gates on ACTIVE only (no Pro tier). A `403` from either endpoint raises the `unit_not_active` repair issue pointing at the dashboard; the next successful call clears it. `/feedback`'s `not_your_suggestion` 403 is excluded | — |
| Default cloud URL | Still `https://insights.api.homapel.com` (`const.py`) — nothing answers there; Caddy routes `/v1/insights/*` on the main API host. `voice_api_base` defaults to `https://api.homapel.com`, the host the voice integration uses | Set `DEFAULT_CLOUD_BASE_URL` to the real production host once decided; keep the field as an override |
| Consent granularity | One whole-home toggle | Per-entity / per-area consent (Phase 3) |
| Docs & contracts | Feedback posts `const.SCHEMA_VERSION` (2); README documents `/v1/insights/observations` + `/v1/insights/feedback` | — |

Dealers (planned, not built) have no footprint here.

---

## 3. Core principles

- **Privacy first.** Aggregate, don't ship raw logs. Explicit whole-home opt-in today; per-entity/area consent is the planned next step. Observations carry entity ids only; the **inventory** (Laris Situations, below) also carries entity, device and area *names* — never states, persons, trackers or coordinates. The home's **automations** travel with it reduced to triggers + service calls on inventory entities — never an alias, a description, an automation entity id or a template's text. A situation that **fires** sends the current state of the entities it watches (only ones the inventory names); nothing is sent while nothing fires. Who is home never leaves the home: the cloud only ever sees the occupancy entity.
- **Cost is bounded by the edge.** The hourly cadence, the 14-day lookback and the observation shape decide what the cloud LLM ever sees — change them consciously.
- **Don't be annoying.** Notification volume, snooze and rejection handling are product behaviour, not polish.
- **What Laris may do in a home is decided on the edge, in code.** Situation actions run only through `analysis/safe_actions.py` (spec §6): explicit `entity_id` targets from the inventory, switch-off class without asking, switch-on class only after a Yes, never unlock / open a door / alarm. A model or the cloud never widens that.
- **Wire contracts are shared.** `const.py`/upload models mirror `laris_insights/app/contracts.py` (`SCHEMA_VERSION = 2` for observations and feedback); a change lands in both repos together. The Laris Situations routes are `SITUATIONS_SCHEMA_VERSION = 3` and are fixed by the shared spec, not by either repo.

### Laris Situations (edge phases 1–3 released in 0.5.0; notices in 0.6.0; §17 built for 0.7.0)

Besides the 14-day habit analysis, Laris notices what is happening *now* and offers a one-time action. The cross-repo contracts live in **`../proactive_service/plans/LARIS_SITUATIONS_SPEC.md`** (owned by the coordinating session — never edit it from here; a wrong contract is a report). This repo's part, by phase:

| Phase | Edge scope | State |
|---|---|---|
| 1 Foundations | `binary_sensor.laris_home_occupied` (spec §5) + the excluded-persons option; collector uses the same rule, device-area fallback, `manual` read from the recorded context; inventory upload (A1) | built |
| 2 Ask | load + arm situations (A2/A2b), fired → notification → answer (A3/A4), safe-action check (§6) | built |
| 3 Act and revoke | local execution in `act`, "Don't do this again", `offer_standing`, A5, `sync_situations` service (A6) | built |
| §15 Notices (0.6.0) | `type: notice` — a situation with no action: armed and reported like any other, a fire is only told (A3 → the cloud's text, one button "Don't tell me again" → A5 `off`), cleared when it passes; unknown `type` → `invalid` | built |
| §17 What the home already does (0.7.0) | Habit pipeline: an on-event survives `unavailable` / `unknown` (§17.1); `manual` is false for the context of a recorded automation / script run, and is read from the row that began the change (§17.2). Inventory: `automations` in A1 (§17.3). **The cloud must accept `automations` before a home runs 0.7.0** | built |

---

## 4. Repository map & commands

```
custom_components/homapel_insights/
  __init__.py        entry setup (opt-in gate → unit_id backfill), hourly poll
                     (recorder history → analysis → upload → deliver → inventory)
  config_flow.py     user / reauth / reconfigure steps; validates the key, prefills it
                     from homapel_conversation, keys the entry on unit_id. Options flow:
                     persons left out of the occupancy rule
  voice_api.py       GET /v1/units/status — the cheap key check (agentic_service)
  uploader.py        POST /v1/insights/observations · /feedback (v2) · /inventory ·
                     /situations… (v3) (Bearer api_key); 401 → reauth, 403 → repair issue
  collector.py       recorder history → on-periods; occupancy from persons, device-area
                     fallback, `manual` from the recorder's context columns and the
                     automation / script runs it recorded
  binary_sensor.py   binary_sensor.laris_home_occupied (spec §5)
  household.py       person entities + options → inputs of the occupancy rule
  inventory.py       registries → A1 body; registry-change debounce, upload timing;
                     an automation reload queues an upload
  automations.py     the enabled automations out of Home Assistant (raw config, or
                     what a blueprint automation runs) → A1 `automations`; resolves
                     areas / devices / labels / groups, looks up scripts and scenes
  situations.py      Laris Situations: load (A2, ETag) → arm with HA's trigger/condition
                     helpers → report (A2b) → fired (A3) → ask → answer (A4), or in
                     mode `act`: act → tell; clears an ask whose situation has passed;
                     mode changes from notification buttons (A5); `sync_situations` (A6);
                     notices (§15): tell, track, take down, "Don't tell me again"
  analysis/          HA-free logic (unit-tested via conftest sys.path shim): rollup
                     (on-periods over connection drops and slow changes),
                     occupancy timeline, household rule, change origin, privacy,
                     inventory filter / cap / hash / "is an upload due?",
                     automations (triggers + service calls, `partial`, canonical order),
                     safe_actions (spec §6), situations (what version 1 allows,
                     arming plan, fired snapshot, the cloud's answer, ask-or-act,
                     kept mode changes, offer vs. notice)
  delivery.py        mobile-app notifications with translated Accept/Reject actions;
                     situation asks (Yes / No), `acted` notices ("Don't do this
                     again"), the standing-permission offer, follow-ups, clearing;
                     notices (one button, one tag per situation)
  executor.py        on-edge execution of accepted actions; situation actions go
                     through the safe-action check, service call by service call
  storage.py         HA Store for local state
  const.py, strings.json, translations/{en,tr}.json, manifest.json (requirements: [])
tests/test_analyzers.py · test_inventory_rules.py · test_automation_rules.py ·
test_situation_rules.py                                                       HA-free logic
tests/test_config_flow.py · test_uploader.py · test_delivery.py · test_collector.py ·
test_occupancy_entity.py · test_inventory.py · test_situations.py
                            on a real HA (pytest-homeassistant-custom-component);
                            test_collector.py runs against a real in-memory recorder
tests/test_ha_trigger_helpers.py   what situations lean on in HA itself (no integration)
pyproject.toml       ruff (py312, line 100, E,F,I,N,UP,B,SIM) + pytest (asyncio auto) +
                     the `test` extra pinning pytest-homeassistant-custom-component; no mypy
.github/workflows/validate.yml   hacs/action + hassfest + ruff/pytest
```

```bash
pip install -e ".[test]"      # pulls HA; needs a POSIX host (use WSL on Windows)
ruff check . && pytest        # both green before committing (CI runs them too)
```

Dev install: copy `custom_components/homapel_insights/` into HA's `config/custom_components/`, restart, add the integration. End-to-end check: bring up `laris_insights` against the shared Postgres, add the integration with a real unit key, call the `homapel_insights.upload_test_signal` service, run the cloud synth worker, call it again → a notification appears.

---

## 5. Conventions & hard gates

1. **Tests for new analysis logic** (keep `analysis/` HA-free so it stays testable without an HA runtime); `ruff check .` and `pytest` green before committing.
2. **Never commit straight to `main`.** Feature branch → PR → `main`.
3. **Every user-visible string in TR and EN** (`strings.json` + `translations/{en,tr}.json`), notification buttons included — they come from the `common` section, not from literals in `delivery.py`. hassfest validates `strings.json` **and** `translations/en.json`: no HTML, no bare URLs (use a placeholder).
4. **Never upload anything the customer didn't opt in to**; the opt-in gate in `__init__.py` must stay the first check.
5. **No third-party requirements** in `manifest.json`.
6. Product is Laris; the manifest `name` still says "Homapel Insights" and the directory says `homapel_insights` — cosmetic, don't rename without being asked.

---

## 6. Gotchas

- `manifest.json` `issue_tracker`/`documentation` point at `github.com/homapel/homapel_insights` / `homapel.com` — make sure they match the repo customers actually install from before a HACS store submission.
- Validating a key means talking to `agentic_service` (`/v1/units/status`), not to `laris_insights` — the ingest API has no validation endpoint, so an entry carries two endpoints: `cloud_base_url` (uploads) and `voice_api_base` (key checks).
- **`manual` leans on recorder internals.** Recorder history states carry an empty context, so `collector._read_change_origins` reads `States.context_user_id_bin` / `context_parent_id_bin` itself (lazy import, any failure → `manual` is left out of the upload, never guessed). If a Home Assistant release moves those columns, `tests/test_collector.py` is what goes red.
- **Occupancy entity id.** The entity asks for `binary_sensor.laris_home_occupied`, but the registry may hand out another id (clash, rename). Never hardcode it in a contract: the inventory reports the real id in `home.occupancy_entity`.
- **Inventory hash** covers `language`, `timezone`, `home`, `entities` and (from 0.7.0) `automations` — not `ha_version` / `integration_version`, so a Home Assistant update does not cost a profile run. Entities come from the registries only (not from states), so it does not flap while integrations load. Automations that could not be read are left out of the body *and* the hash (`[]` is a statement: the home has none).
- **A connection drop is not a use (§17.1).** `analysis.rollup.on_periods` folds one entity's stretches: `unavailable` / `unknown` between two rows of the same state does not end the on-period; a different state after the gap ends it where the gap began; an on-period that comes out of a gap has `manual: null`. Consequence: a bulb switched off at the wall and on again is one long on-period. Presence intervals do not use it.
- **`manual` is read from the row that began the change (§17.2).** `TRANSITIONAL_STATES` (`cover`: `opening`, `closing`; `media_player`: `buffering`; no other collected domain has one) are walked back over, because Home Assistant keeps a service call's context for five seconds only. A change is not manual when it has a parent **or** its context id is that of a recorded `automation_triggered` / `script_started` event (`collector._read_automation_contexts`, a second read of recorder internals: `Events.context_id_bin`, `EventTypes`; a failure there leaves 0.6.0's behaviour, a failure in `_read_change_origins` leaves `manual` out). A person outranks both.
- **Automations lean on Home Assistant internals.** `automations.py` reaches the automation, script and scene integrations through `hass.data` (`"automation"`, `"script"`, `"homeassistant_scene"`) and reads `raw_config`, or — for an automation built from a blueprint — `_trigger_config` and `action_script.sequence`. Nothing is imported from those integrations (hassfest: they are not dependencies). One unreadable automation is skipped; an unreadable list sends the inventory without the field. `tests/test_inventory.py` runs real automations, a script, a scene and a blueprint and is what goes red when a release moves these.
- **`automations` is bounded by the edge.** The cloud refuses an unknown key on a trigger or an action, so `analysis.automations` emits only `TRIGGER_KEYS` and caps platform / service / text lengths, triggers (100) and automations (200) — one odd automation must never cost the home its whole inventory upload. Switching an automation on or off reloads nothing: the hourly poll picks that up.
- **Situations lean on HA's automation helpers.** `situations.py` validates with
  `cv.TRIGGER_SCHEMA` / `cv.CONDITIONS_SCHEMA` + `helpers.trigger.async_validate_trigger_config`
  / `helpers.condition.async_validate_conditions_config` and arms with
  `async_initialize_triggers` / `async_conditions_from_config`. No automation entity, no
  `automations.yaml`. `tests/test_ha_trigger_helpers.py` pins that behaviour; it is what goes
  red when a Home Assistant release changes it. The trigger action has to be a plain coroutine
  function, and HA's validators accept far more than the spec allows (templates, device
  triggers…) — `analysis/situations.py` refuses those first.
- **Automation semantics.** Only a *change* fires: a situation that is already true when it
  is armed (HA restart, new `revision`) stays silent until its trigger entity changes again,
  and a running `for` timer is lost. "Has it passed?" is decided from `condition` alone.
- **`act` on the list is a request, not an order.** The edge acts unasked only when the
  mode is `act`, `can_act` is true, the action is in the Safe class by the edge's own check,
  the list carries `acted_text`, there is a phone to tell, and nobody tapped "Don't do this
  again" since (`analysis.situations.fire_mode`). Anything less is asked about. What was done
  is always said, with the stored `acted_text` when the cloud is away or answers anything
  but an `acted` notice.
- **A revoke is local first.** "Don't do this again" is kept in the store
  (`mode_changes`) and stops the acting from the tap on; the cloud is told (A5) then or by
  the next poll, and the entry goes when a fetched list no longer says `act`. A grant is the
  opposite: nothing changes here until the cloud has accepted it and the list says so.
- **The cloud bumps `revision` on a mode change**, so a grant or a revoke re-arms the
  situation (a running `for` timer is lost, an open ask on the old revision expires).
- **A notice has no way to an action.** `parse_situations` reads a `type: notice` item
  without action, `can_act` or `acted_text` (and refuses one that carries an action);
  `_async_arm` skips the safe-action check for it; `_async_run_action` — the only caller of
  `execute_situation_action` in the manager — returns False for it; a notice accepts one
  button (`sit_mute`) and no other situation accepts that one. `tests/test_situations.py`
  spies on the check, the executor and the standing offer to pin that.
- **A notice does not age.** An ask is over after 12 hours (A4 `expired`); a notice has no
  answer to wait for, so it stays up while it is true and is taken down when it passes, is
  switched off, changes revision or leaves the list. The cloud is not told (no A4). One
  notification per situation (tag `…_situation_notice_<situation_id>`): a newer fire
  replaces the older text.
- **"Don't tell me again" is local first**, like a revoke: kept in `mode_changes` as `off`,
  the notice is not told from the tap on, and the entry goes when a fetched list says `off`.
- **`integration_version` is the manifest's `version`** (`async_get_integration`), sent with
  every inventory upload; the setup upload always goes out, so an update is told on the
  restart it needs. The cloud gates notices on it (>= 0.6.0): bump the manifest with a
  release, never a literal.
- **Two execution paths, on purpose.** Habit suggestions (`run_action` /
  `install_automation`) run the cloud's draft as a script after an Accept; situation actions
  never do — they are single service calls checked against `analysis/safe_actions.py` and
  the home's inventory right before each run. Do not route one through the other.
- **Tests with chained state changes** (person → occupancy entity → trigger) need several
  turns of the event loop before the frozen clock moves — see `_settle` in
  `tests/test_situations.py`.
- `proactive_service/PROACTIVE_INSIGHTS_PLAN.md` describes edge-side deterministic analyzers producing verdicts; the shipped design ships observation windows and lets the cloud decide. Where they disagree, the code wins.
