# Laris Insights — Edge Integration (`homapel_insights`)

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

Home Assistant custom component — the edge half of the Laris proactive layer.
It runs inside your Home Assistant, reads recorder history on an hourly poll,
aggregates it into per-entity **observation windows**, minimizes them for
privacy, and uploads them to the Laris cloud. The cloud decides which
suggestions are worth making and returns them in the upload response (pull
model); this integration surfaces them as notifications you can accept or
reject.

The LLM lives **only** in the cloud. The edge ships aggregated observations —
never raw telemetry, and never its own verdicts.

Design: [`../proactive_service/PROACTIVE_INSIGHTS_PLAN.md`](../proactive_service/PROACTIVE_INSIGHTS_PLAN.md)
· Build plan: [`../proactive_service/plans/IMPLEMENTATION_PLAN.md`](../proactive_service/plans/IMPLEMENTATION_PLAN.md)

## Setup

Laris Insights is included in the Laris subscription — there is no separate
plan to buy. You need an API key from [laris.homapel.com](https://laris.homapel.com);
it is the **same key** the Homapel Conversation (voice) integration uses.

1. **Install.** In HACS, open the three-dot menu → **Custom repositories**, add
   this repository with category **Integration**, download **Laris Insights**,
   and restart Home Assistant.
2. **Add the integration.** **Settings → Devices & Services → Add Integration →
   Laris Insights**.
3. **Paste your API key.** If you already set up Homapel Conversation, the key
   is prefilled from it — just confirm. The key is checked against the Laris
   cloud before the entry is created, so a wrong key is caught immediately
   instead of failing silently an hour later.
4. **Opt in.** Tick the whole-home consent box. Nothing about your home is
   collected or uploaded without it.

Suggestions start arriving as notifications once the cloud has seen enough
history. Answer **Evet / Hayır** (Yes / No) on the notification: accepted
actions run locally, and either answer is reported back so the cloud stops
suggesting what you turn down.

Once this repository is published to the
[HACS default store](https://hacs.xyz/docs/publish/integration), the
custom-repository step goes away.

### When something needs your attention

- **The key was rotated on the dashboard** → the integration asks you to paste
  the new one (Settings → Devices & Services → *Reconfigure*).
- **The subscription is not active** → a repair issue points you at the
  dashboard. Uploads resume on their own once it is live again.
- **Endpoints** (cloud addresses) can be changed from *Reconfigure* without
  re-entering the key. Leave them alone unless Laris support says otherwise.

## What is collected

- **On/off behaviour**: `light`, `switch`, `fan`, `climate`, `cover`,
  `media_player` — aggregated into on-intervals, not raw state logs. An
  on-interval is real use: a device that drops off the network and comes back in
  the same state (`open → unavailable → open`) has not been used again.
- **Who started it**: each on-interval is tagged `manual` when a person started
  it rather than a Home Assistant automation or script (left out when that is
  not known). What an automation triggered by the clock or the sun did counts as
  the automation's, and a slow device (a shutter that is `opening` for a while)
  is attributed to whoever began the movement.
- **Occupancy context**: a home-vs-away timeline built from your `person`
  entities, used only to tag each on-interval with an `away` flag (silent when
  no person has a device tracker). Raw `device_tracker`s are never used.
- **Energy context**: per-entity kWh totals from sibling energy sensors on the
  same device.
- **Inventory** (Laris Situations): what your home *has* — for each light,
  switch, climate, cover, media player, lock, vacuum… and each motion, door,
  temperature or similar sensor: its entity id, name, room, type, the device's
  manufacturer and model, and the states it can be in. Sent when your devices
  change, at most once a day otherwise. It never contains states, persons,
  trackers, coordinates, or the sensors of a tracked phone.
- **What your home already does by itself** (with the inventory, from 0.7.0):
  for each enabled automation, what starts it (sunrise + 30 min, a time, a
  device's state) and which service it calls on which of the devices above — so
  Laris does not offer you an automation you already have. Never its name or
  description, never the text of a template, never a person, tracker or helper
  it mentions; an automation that touches none of the listed devices is not
  sent at all.
- **A snapshot when a situation fires** (Laris Situations): the current state of
  the few devices that situation watches — "the salon climate is cooling" — and
  when each last changed. Only devices the inventory already names; never a
  person or a tracker. Nothing is sent while nothing fires.

Device and room **names** leave the house with the inventory (the cloud cannot
tell an iron from a lamp without them); who is home never does. Per-entity and
per-area consent is the planned next step; today consent is whole-home.

## Home occupancy

The integration provides `binary_sensor.laris_home_occupied`: `on` while at
least one person with a device tracker is home, `off` when all of them are away,
`unavailable` when nobody can be counted. It is computed locally and you can use
it in your own automations. To leave someone out (a child without a phone, a
guest), open the integration's **Configure** dialog and pick them under
*Persons to leave out*.

## Situations

Besides habits, Laris notices what is happening *now* and offers a one-time
action: "Nobody is home but the living-room AC is on. Shall I turn it off?"

- The cloud works out from the inventory which situations are possible in your
  home and sends them down as data. The integration watches for them **locally**,
  with Home Assistant's own trigger machinery — no automation is created and
  `automations.yaml` is not touched. The cloud does not listen to your home.
- When one happens, you get a phone notification with **Yes / No** (Home
  Assistant Companion app required). On Yes the integration checks that the
  situation is still the case and only then acts; if it has passed meanwhile,
  the notification is taken down, or you are told nothing was done.
- **Without asking.** A situation can be given a standing permission — from the
  dashboard, by voice, or by answering Yes when Laris follows up with "Shall I
  do this without asking from now on?". From then on the integration acts first
  and tells you afterwards, every time. That notification has one button,
  **Don't do this again**, which puts the situation back to asking — from the
  moment you tap it, even if the cloud cannot be reached. A home with no phone
  to tell is never acted in unasked.
- **Things Laris can only tell you about.** Some situations have nothing Laris
  could do — a window or the door left open while nobody is home, a leak
  sensor in a home without a valve. Those are *notices*: one notification
  that says what is open, with no Yes / No and one button, **Don't tell me
  again**, which switches that notice off from the moment you tap it. The
  notification is taken down by itself once it is no longer the case. Nothing
  is ever run for a notice.
- If the cloud is unreachable, nothing is asked or told; a standing permission
  keeps working and still tells you what was done.
- What a situation may do is a fixed list enforced inside the integration:
  switching off, pausing, closing, locking — and, only ever after your Yes,
  switching on or changing a temperature. Only the first group can ever run
  without asking. It never unlocks, never opens a door, garage or gate, never
  touches an alarm, and only acts on devices that are in the inventory.
- The `homapel_insights.sync_situations` service (no arguments) fetches the
  situations now instead of at the next hourly check; the Laris voice service
  calls it after a change made by voice or on the dashboard.

## Wire contract

`schema_version: 2`, mirroring the cloud's `laris_insights/app/contracts.py`:

- `POST /v1/insights/observations` — the aggregated observation windows; the
  response carries this unit's pending suggestions.
- `POST /v1/insights/feedback` — accepted / rejected / snoozed.

`schema_version: 3` — Laris Situations, Contract A of
`../proactive_service/plans/LARIS_SITUATIONS_SPEC.md`:

- `POST /v1/insights/inventory` — the home's inventory (A1); from 0.7.0 with
  `automations` (spec §17.3) — the cloud must accept the field before a home
  runs 0.7.0.
- `GET /v1/insights/situations` — the home's situations, with `ETag` /
  `If-None-Match` (A2); `POST /v1/insights/situations/report` — what was armed
  and what was refused (A2b).
- `POST /v1/insights/situations/{situation_id}/fired` — a situation fired; the
  answer says whether to ask, or to tell (A3).
- `POST /v1/insights/situations/events/{event_id}/feedback` — accepted /
  rejected / expired (A4). Never sent for a notice.
- `POST /v1/insights/situations/{situation_id}/mode` — a mode change asked for
  on a notification: `ask` from "Don't do this again", `act` from a Yes to the
  follow-up, `off` from "Don't tell me again" under a notice (A5).

A list item's `type` is `offer` (also when the field is absent) or `notice`
(spec §15, understood from 0.6.0 on); an item of any other type is reported
`invalid` and not watched. The cloud reads `integration_version` from the
inventory upload to know whether a home may be sent notices.

All authenticate with `Authorization: Bearer <api_key>`. The two existing routes
stay on version 2.

## Install (dev / manual)

Copy `custom_components/homapel_insights/` into your HA `config/custom_components/`,
restart HA, then add the **Laris Insights** integration.

```bash
pip install -e ".[test]"     # Home Assistant needs a POSIX host (WSL on Windows)
ruff check . && pytest       # both must be green before committing
```

## Verify end-to-end

1. Bring up `laris_insights` (cloud) pointed at the shared Postgres.
2. Add this integration with a real unit `api_key` and the cloud URL.
3. Call `homapel_insights.upload_test_signal`; run the cloud synth worker; call
   the service again — a notification should appear.
