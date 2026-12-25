"""Constants for the Laris Insights edge integration."""

from datetime import timedelta

DOMAIN = "homapel_insights"

# Config entry keys
CONF_CLOUD_BASE_URL = "cloud_base_url"
CONF_API_KEY = "api_key"
CONF_OPT_IN = "opt_in"
# Where the key is validated (the voice backend, agentic_service) and the unit
# id that validation returns — the entry's unique_id since v0.4.0.
CONF_VOICE_API_BASE = "voice_api_base"
CONF_UNIT_ID = "unit_id"

# Phase 0 default cloud endpoint base. Override per-deployment in the config flow.
DEFAULT_CLOUD_BASE_URL = "https://insights.api.homapel.com"

# The Laris cloud API that owns units and api_keys. Same host the voice
# integration talks to; `GET /v1/units/status` is the cheap key check the config
# flow uses. Overridable per entry (staging installs).
DEFAULT_VOICE_API_BASE = "https://api.homapel.com"
# Seconds to wait for that check before calling it a connection failure.
STATUS_TIMEOUT = 10

# Where the customer buys the subscription and reads/rotates the API key.
DASHBOARD_URL = "https://laris.homapel.com"

# The voice integration (homapel.agentic_assistant). It stores the SAME api_key
# under the same subscription, so the config flow offers to reuse it instead of
# making the customer paste the key twice.
VOICE_DOMAIN = "homapel_conversation"
VOICE_CONF_API_KEY = "api_key"
VOICE_CONF_API_BASE = "api_base"

# Repair issue raised from the upload loop on a 403 — the subscription is not
# live (suspended / dormant). A 401 has no issue of its own: it starts a reauth
# flow, which HA already renders as a fixable repair.
ISSUE_UNIT_NOT_ACTIVE = "unit_not_active"

# Pull/upload cadence. Periodic-only for MVP (recommended in the plan); live
# streaming is deferred to a later safety allowlist.
DEFAULT_POLL_INTERVAL = timedelta(hours=1)

# Wire contract version of the EXISTING routes (observations, feedback). Must
# match the cloud's app.contracts.SCHEMA_VERSION.
# v2: edge ships aggregated EntityWindow observations (ObservationUploadRequest);
# the cloud LLM does the deciding. v1 shipped edge-computed CandidateSignals.
# These routes stay on v2: a cloud that predates Laris Situations rejects
# anything else, and the cloud keeps accepting v2 while the fleet updates.
SCHEMA_VERSION = 2
# Wire contract version of the Laris Situations routes (inventory, situations…)
# — LARIS_SITUATIONS_SPEC.md §4, Contract A. Those routes are v3 only.
SITUATIONS_SCHEMA_VERSION = 3

# Options (options flow). Persons left out of the household occupancy rule.
CONF_EXCLUDED_PERSONS = "excluded_persons"

# The occupancy entity this integration provides (spec §5): `on` while at least
# one counted person is home, `unavailable` when nobody is counted. The entity
# registry may hand out another id (a clash, a rename); the inventory always
# reports the real one.
OCCUPANCY_ENTITY_ID = "binary_sensor.laris_home_occupied"
OCCUPANCY_TRANSLATION_KEY = "home_occupied"
# Sent to the occupancy entity when the excluded-person option changes.
SIGNAL_OPTIONS_UPDATED = f"{DOMAIN}_options_updated_{{entry_id}}"

# Service exposed for end-to-end verification: craft + upload one observation.
SERVICE_UPLOAD_TEST_SIGNAL = "upload_test_signal"
# Spec A6: fetch the situations now (called by the voice service after a change).
SERVICE_SYNC_SITUATIONS = "sync_situations"

# Actionable notification wiring (mobile-app Companion only).
# Buttons fire this event when tapped; the encoded action string carries the
# verb + suggestion id back through the feedback queue.
EVENT_MOBILE_APP_NOTIFICATION_ACTION = "mobile_app_notification_action"
# Button action string format: "homapel_insights__<verb>::<suggestion_id>".
ACTION_PREFIX = f"{DOMAIN}__"
ACTION_SEPARATOR = "::"
# Button verb tokens embedded in the action string (what the user tapped).
BTN_ACCEPT = "accept"
BTN_REJECT = "reject"

# Laris Situations asks use their own verbs and carry the cloud's event id:
# "homapel_insights__sit_yes::<event_id>".
BTN_SITUATION_YES = "sit_yes"
BTN_SITUATION_NO = "sit_no"
SITUATION_VERBS = frozenset({BTN_SITUATION_YES, BTN_SITUATION_NO})
# Buttons that change a situation's mode (A5) carry the situation id instead:
#   "Don't do this again" under an `acted` notice, and Yes / No under the
#   follow-up "Shall I do this without asking from now on?".
BTN_SITUATION_STOP = "sit_stop"
BTN_SITUATION_ALWAYS = "sit_always"
BTN_SITUATION_KEEP = "sit_keep"
#   "Don't tell me again" under a notice (spec §15) — the only button a notice has.
BTN_SITUATION_MUTE = "sit_mute"
SITUATION_MODE_VERBS = frozenset(
    {BTN_SITUATION_STOP, BTN_SITUATION_ALWAYS, BTN_SITUATION_KEEP, BTN_SITUATION_MUTE}
)

# Feedback verbs sent to the cloud /feedback endpoint. These MUST match the
# cloud's FeedbackActionLiteral (app/contracts.py): accepted | rejected | snoozed.
FEEDBACK_ACCEPTED = "accepted"
FEEDBACK_REJECTED = "rejected"

# Suggestion action kinds (mirror of the cloud's SuggestionAction.kind).
#   install_automation → install a standing HA automation (persists, recurs);
#                        carries `automation_draft`.
#   run_action         → run a ONE-TIME action now on the user's "yes"; carries
#                        `action_payload` of shape {"sequence": [...]}. Not persisted.
#   info_only / dismiss → not actionable; delivered without Accept/Reject buttons.
# The cloud's SuggestionAction contract supports all of these; the edge executor
# handles install_automation + run_action (see executor.py).
KIND_INSTALL_AUTOMATION = "install_automation"
KIND_RUN_ACTION = "run_action"
KIND_INFO_ONLY = "info_only"
KIND_DISMISS = "dismiss"
# Kinds that warrant Accept/Reject buttons and an execution on accept.
ACTIONABLE_KINDS = frozenset({KIND_INSTALL_AUTOMATION, KIND_RUN_ACTION})

# Notification button labels live in strings.json (`common`) so they follow the
# customer's HA language instead of being hardcoded Turkish.
TRANSLATION_CATEGORY_COMMON = "common"
BTN_ACCEPT_TRANSLATION_KEY = "notification_accept"
BTN_REJECT_TRANSLATION_KEY = "notification_reject"
# Used only if the translation cache has nothing (never in a normal HA).
BTN_ACCEPT_FALLBACK = "Evet"
BTN_REJECT_FALLBACK = "Hayır"

# Texts the edge itself says about a situation (the ask text is the cloud's).
SITUATION_PASSED_TRANSLATION_KEY = "situation_passed"
SITUATION_FAILED_TRANSLATION_KEY = "situation_failed"
SITUATION_PASSED_FALLBACK = "Sorduğumdan beri durum değişti, bir şey yapmadım."
SITUATION_FAILED_FALLBACK = "Bunu yapamadım."
# (translation key, fallback) of the texts around a standing permission.
SITUATION_STOP_LABEL = ("situation_stop", "Bir daha yapma")
SITUATION_STANDING_QUESTION = (
    "situation_standing_question",
    "Bundan sonra bunu sormadan yapayım mı?",
)
SITUATION_STANDING_ON = ("situation_standing_on", "Tamam, bundan sonra sormadan yapacağım.")
SITUATION_STANDING_OFF = ("situation_standing_off", "Tamam, bundan sonra önce soracağım.")
SITUATION_STANDING_REFUSED = (
    "situation_standing_refused",
    "Bunu sormadan yapmama izin yok, sormaya devam edeceğim.",
)
# A notice (spec §15): its one button, and what the edge says once it was tapped.
SITUATION_MUTE_LABEL = ("situation_mute", "Bir daha bildirme")
SITUATION_NOTICE_OFF = ("situation_notice_off", "Tamam, bunu bir daha bildirmeyeceğim.")
