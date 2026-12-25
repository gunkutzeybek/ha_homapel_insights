"""Edge collection/aggregation logic (HA-free): rollup, occupancy, observation
projection onto the §6.1 wire shape, privacy minimization.

There is no edge-side decision layer anymore — the cloud LLM decides, and the
cloud owns dedup (one upserted row per entity). These tests cover the senses:
collect → roll up → project → minimize.
"""

from datetime import UTC, datetime, timedelta

import pytest
from analysis.household import PersonSnapshot, home_occupied, tracked_person_ids
from analysis.models import EntityWindow, OnEvent
from analysis.observation import on_event_to_wire, to_observation
from analysis.occupancy import build_occupancy, merge_intervals, presence_intervals
from analysis.origin import ChangeOrigins, is_manual
from analysis.privacy import apply_privacy
from analysis.rollup import (
    GAP_STATES,
    TRANSITIONAL_STATES,
    OnPeriod,
    StateSpan,
    build_windows,
    on_periods,
)


def _dt(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 5, day, hour, minute, tzinfo=UTC)


# ── rollup ──────────────────────────────────────────────────────────────────
def test_build_windows_keeps_only_on_spans() -> None:
    spans = [
        StateSpan("light.a", "on", _dt(1, 8), _dt(1, 9)),
        StateSpan("light.a", "off", _dt(1, 9), _dt(1, 10)),
        StateSpan("switch.b", "open", _dt(1, 8), _dt(1, 12)),
    ]
    windows = {w.entity_id: w for w in build_windows(spans)}
    assert len(windows["light.a"].on_events) == 1
    assert windows["light.a"].on_events[0].duration_s == 3600
    assert windows["switch.b"].domain == "switch"


def test_build_windows_carries_manual_and_area() -> None:
    spans = [StateSpan("light.a", "on", _dt(1, 8), _dt(1, 9), manual=False)]
    windows = {w.entity_id: w for w in build_windows(spans, {"light.a": "salon"})}
    assert windows["light.a"].area_id == "salon"
    assert windows["light.a"].on_events[0].manual is False


def test_build_windows_leaves_an_unknown_origin_unknown() -> None:
    [window] = build_windows([StateSpan("light.a", "on", _dt(1, 8), _dt(1, 9))])
    assert window.on_events[0].manual is None


# ── observation projection (collector EntityWindow → §6.1 ObservationWindow) ──
def test_on_event_to_wire_maps_all_fields() -> None:
    wire = on_event_to_wire(OnEvent(start=_dt(1, 9, 30), duration_s=7200, manual=False, away=True))
    assert wire == {
        "start": _dt(1, 9, 30).isoformat(),
        "duration_s": 7200,
        "manual": False,
        "away": True,
    }


def test_on_event_to_wire_omits_manual_when_unknown() -> None:
    # The wire field is a bool; "not known" is the absence of the key, never a guess.
    wire = on_event_to_wire(OnEvent(start=_dt(1, 9), duration_s=60))
    assert "manual" not in wire
    assert wire == {"start": _dt(1, 9).isoformat(), "duration_s": 60, "away": False}


def test_to_observation_is_a_straight_field_mapping() -> None:
    window = EntityWindow(
        entity_id="climate.salon",
        domain="climate",
        on_events=[OnEvent(start=_dt(1, 23), duration_s=8 * 3600, away=True)],
        area_id="salon",
        energy_kwh=3.25,
    )
    obs = to_observation(window)

    # No id, no timestamps, no presence flag — the cloud owns dedup; envelope owns
    # window bounds + had_presence_data.
    assert "observation_id" not in obs
    assert obs["entity_id"] == "climate.salon"
    assert obs["domain"] == "climate"
    assert obs["area_id"] == "salon"
    assert obs["energy_kwh"] == 3.25  # carried verbatim — no threshold, no verdict
    assert len(obs["on_events"]) == 1
    assert obs["on_events"][0]["away"] is True
    assert obs["on_events"][0]["duration_s"] == 8 * 3600


def test_to_observation_keeps_null_energy_and_empty_events() -> None:
    obs = to_observation(EntityWindow("light.b", "light"))
    assert obs["energy_kwh"] is None
    assert obs["area_id"] is None
    assert obs["on_events"] == []


# ── privacy minimization ──────────────────────────────────────────────────────
def test_privacy_coarsens_on_event_start_to_the_hour() -> None:
    obs = to_observation(EntityWindow("light.living", "light", [OnEvent(_dt(1, 19, 42), 1800)]))
    [out] = apply_privacy([obs])
    # minute/second precision dropped; floored to 19:00.
    assert out["on_events"][0]["start"] == _dt(1, 19).isoformat()


def test_privacy_enforces_consent_allow_list() -> None:
    living = to_observation(EntityWindow("light.living", "light", [OnEvent(_dt(1, 19), 60)]))
    bedroom = to_observation(EntityWindow("light.bedroom", "light", [OnEvent(_dt(1, 22), 60)]))

    # whole-home opt-in (None) → everything passes through
    assert len(apply_privacy([living, bedroom])) == 2

    # per-entity consent → only the allowed entity survives
    kept = apply_privacy([living, bedroom], allowed_entities={"light.living"})
    assert [o["entity_id"] for o in kept] == ["light.living"]


def test_privacy_does_not_mutate_input() -> None:
    obs = to_observation(EntityWindow("light.a", "light", [OnEvent(_dt(1, 19, 42), 60)]))
    original_start = obs["on_events"][0]["start"]
    apply_privacy([obs])
    assert obs["on_events"][0]["start"] == original_start  # input untouched


# ── occupancy ─────────────────────────────────────────────────────────────────
def test_merge_intervals_unions_overlaps() -> None:
    merged = merge_intervals(
        [(_dt(1, 8), _dt(1, 10)), (_dt(1, 9), _dt(1, 12)), (_dt(1, 14), _dt(1, 15))]
    )
    assert merged == [(_dt(1, 8), _dt(1, 12)), (_dt(1, 14), _dt(1, 15))]


def test_occupancy_away_fraction_and_no_data_assumes_home() -> None:
    # Present 08:00–10:00; ask about 09:00–11:00 → half the span was away.
    tl = build_occupancy([(_dt(1, 8), _dt(1, 10))])
    assert tl.away_fraction(_dt(1, 9), _dt(1, 11)) == 0.5
    assert tl.is_away(_dt(1, 10), _dt(1, 12)) is True  # fully away
    assert tl.is_away(_dt(1, 8), _dt(1, 10)) is False  # fully home
    assert tl.has_data is True

    # No presence data → never away (conservative), and has_data is reported so
    # the cloud knows absent "away" tags mean "unknown", not "was home".
    empty = build_occupancy([], has_data=False)
    assert empty.has_data is False
    assert empty.away_fraction(_dt(1, 0), _dt(1, 23)) == 0.0
    assert empty.is_away(_dt(1, 0), _dt(1, 23)) is False


def test_presence_intervals_split_home_from_known() -> None:
    home, known = presence_intervals(
        [
            ("home", _dt(1, 8), _dt(1, 10)),
            ("not_home", _dt(1, 10), _dt(1, 12)),
            ("unknown", _dt(1, 12), _dt(1, 14)),
            ("Work", _dt(1, 14), _dt(1, 16)),
            ("unavailable", _dt(1, 16), _dt(1, 18)),
        ]
    )
    assert home == [(_dt(1, 8), _dt(1, 10))]
    # A zone name is a known whereabouts; unknown/unavailable are not.
    assert known == [(_dt(1, 8), _dt(1, 10)), (_dt(1, 10), _dt(1, 12)), (_dt(1, 14), _dt(1, 16))]


def test_occupancy_does_not_call_unknown_time_away() -> None:
    # Home 08–10, away 10–12, tracker dead 12–16.
    home, known = presence_intervals(
        [
            ("home", _dt(1, 8), _dt(1, 10)),
            ("not_home", _dt(1, 10), _dt(1, 12)),
            ("unavailable", _dt(1, 12), _dt(1, 16)),
        ]
    )
    tl = build_occupancy(home, known_intervals=known)
    assert tl.is_away(_dt(1, 10), _dt(1, 12)) is True
    # Nobody's whereabouts were known 12–16: not evidence of an empty home.
    assert tl.away_fraction(_dt(1, 12), _dt(1, 16)) == 0.0
    assert tl.is_away(_dt(1, 12), _dt(1, 16)) is False
    # 11–13: one known-away hour out of two.
    assert tl.away_fraction(_dt(1, 11), _dt(1, 13)) == 0.5


# ── household rule (spec §5) ─────────────────────────────────────────────────
def _person(name: str, state: str | None, *, tracker: bool = True) -> PersonSnapshot:
    return PersonSnapshot(f"person.{name}", state, tracker)


def test_home_is_occupied_when_one_counted_person_is_home() -> None:
    assert home_occupied([_person("a", "not_home"), _person("b", "home")]) is True
    assert home_occupied([_person("a", "not_home"), _person("b", "Work")]) is False


def test_persons_without_tracker_or_known_state_are_not_counted() -> None:
    # A person with no tracker sits at "unknown" forever — it must not count,
    # and neither does a tracked person whose state is unknown/unavailable.
    assert home_occupied([_person("kid", "home", tracker=False)]) is None
    assert home_occupied([_person("a", "unknown"), _person("b", "unavailable")]) is None
    assert home_occupied([]) is None
    # …but they do not hide a counted person either.
    assert home_occupied([_person("a", "unknown"), _person("b", "not_home")]) is False


def test_excluded_persons_are_left_out() -> None:
    persons = [_person("a", "home"), _person("b", "not_home")]
    assert home_occupied(persons, {"person.a"}) is False
    assert home_occupied(persons, {"person.a", "person.b"}) is None
    assert tracked_person_ids(persons, {"person.a"}) == ["person.b"]
    assert tracked_person_ids([_person("kid", "home", tracker=False)]) == []


# ── who started a change (the `manual` flag) ─────────────────────────────────
def test_is_manual_reads_the_context() -> None:
    assert is_manual(has_user=True, has_parent=False) is True  # app / dashboard / voice
    assert is_manual(has_user=False, has_parent=True) is False  # automation / script
    assert is_manual(has_user=False, has_parent=False) is True  # wall switch, remote
    assert is_manual(has_user=True, has_parent=True) is True  # a person ran a script


def test_change_origins_lookup_by_entity_and_change_time() -> None:
    origins = ChangeOrigins()
    changed = _dt(1, 8, 30)
    origins.add("light.a", changed.timestamp(), has_user=False, has_parent=True)
    origins.add("light.a", _dt(1, 9).timestamp(), has_user=True, has_parent=False)

    assert origins.lookup("light.a", changed) is False
    assert origins.lookup("light.a", _dt(1, 9)) is True
    # Not recorded (e.g. the state the entity already had when the window began).
    assert origins.lookup("light.a", _dt(1, 7)) is None
    assert origins.lookup("light.b", changed) is None
    assert len(origins) == 2


def test_change_origins_tolerate_float_rounding() -> None:
    origins = ChangeOrigins()
    changed = datetime(2026, 5, 1, 8, 30, 0, 123457, tzinfo=UTC)
    # The recorder's float is a hair off the microsecond the datetime rounds to.
    origins.add("light.a", changed.timestamp() - 0.0000006, has_user=False, has_parent=True)
    assert origins.lookup("light.a", changed) is False


def test_the_context_of_an_automation_run_is_not_manual() -> None:
    """A sun- or time-triggered automation has no parent; its run is the tell (§17.2)."""
    assert is_manual(has_user=False, has_parent=False, automated=True) is False
    assert is_manual(has_user=False, has_parent=True, automated=True) is False
    assert is_manual(has_user=True, has_parent=False, automated=True) is True  # a person ran it


def test_change_origins_know_the_runs_the_recorder_kept() -> None:
    origins = ChangeOrigins()
    sunrise_run, wall_switch = b"\x01" * 16, b"\x02" * 16
    origins.add(
        "cover.a", _dt(1, 8).timestamp(), has_user=False, has_parent=False, context_id=sunrise_run
    )
    origins.add(
        "cover.b", _dt(1, 8).timestamp(), has_user=False, has_parent=False, context_id=wall_switch
    )
    origins.add("cover.c", _dt(1, 8).timestamp(), has_user=False, has_parent=False)
    assert origins.lookup("cover.a", _dt(1, 8)) is True  # before the runs are known

    origins.mark_automated([sunrise_run, None])

    assert origins.automated_contexts == 1
    assert origins.lookup("cover.a", _dt(1, 8)) is False
    assert origins.lookup("cover.b", _dt(1, 8)) is True
    assert origins.lookup("cover.c", _dt(1, 8)) is True  # no context id recorded


# ── real use: on-periods (§17.1, §17.2) ──────────────────────────────────────
T0 = datetime(2026, 12, 25, 5, 0, tzinfo=UTC)


def _at(minute: float) -> datetime:
    return T0 + timedelta(minutes=minute)


def _stretches(*steps: tuple[str, float], until: float) -> list[tuple[str, datetime, datetime]]:
    """(state, minute it began) → (state, start, end) stretches, as the collector makes them."""
    starts = [minute for _state, minute in steps] + [until]
    return [(state, _at(begin), _at(starts[i + 1])) for i, (state, begin) in enumerate(steps)]


def _periods(domain: str, *steps: tuple[str, float], until: float) -> list[tuple]:
    """(state, start minute, end minute, origin minute or None) of each on-period."""

    def minute(moment: datetime | None) -> float | None:
        return None if moment is None else (moment - T0).total_seconds() / 60

    return [
        (p.state, minute(p.start), minute(p.end), minute(p.origin_at))
        for p in on_periods(domain, _stretches(*steps, until=until))
    ]


def test_a_connection_drop_does_not_end_an_on_period() -> None:
    periods = _periods(
        "cover",
        ("open", 0),
        ("unavailable", 10),
        ("open", 10.2),
        ("unknown", 20),
        ("open", 21),
        until=60,
    )

    assert periods == [("open", 0, 60, 0)]


def test_a_shutter_that_only_lost_its_connection_was_used_once() -> None:
    """The owner's terrace shutter: `open` ↔ `unavailable` 1363 times, about 12 s each."""
    steps: list[tuple[str, float]] = []
    for drop in range(1363):
        steps += [("open", drop * 10), ("unavailable", drop * 10 + 9.8)]
    steps.append(("open", 13630))

    periods = _periods("cover", *steps, until=14400)

    assert periods == [("open", 0, 14400, 0)]


def test_a_period_ends_where_the_gap_began_when_the_state_differs_afterwards() -> None:
    assert _periods("light", ("on", 0), ("unavailable", 10), ("off", 12), until=60) == [
        ("on", 0, 10, 0)
    ]
    # ...and when the device has not come back by the end of the window.
    assert _periods("light", ("on", 0), ("unavailable", 10), until=60) == [("on", 0, 10, 0)]
    # Another "on" state is another period, and nobody saw who started it.
    assert _periods("climate", ("heat", 0), ("unavailable", 10), ("cool", 12), until=60) == [
        ("heat", 0, 10, 0),
        ("cool", 12, 60, None),
    ]


@pytest.mark.parametrize(
    "before", [[("closed", 0), ("unavailable", 5)], [("unavailable", 0)], [("unknown", 0)]]
)
def test_a_period_that_begins_out_of_a_gap_has_no_known_origin(before: list) -> None:
    [period] = _periods("cover", *before, ("open", 8), until=60)

    assert period == ("open", 8, 60, None)


def test_without_a_gap_nothing_changes() -> None:
    assert _periods("light", ("off", 0), ("on", 5), ("off", 9), ("on", 20), until=60) == [
        ("on", 5, 9, 5),
        ("on", 20, 60, 20),
    ]
    assert _periods("light", ("off", 0), until=60) == []
    assert on_periods("light", []) == []


def test_a_gap_between_two_offs_is_nothing() -> None:
    assert _periods("light", ("off", 0), ("unavailable", 5), ("off", 6), ("on", 9), until=60) == [
        ("on", 9, 60, 9)
    ]


def test_the_origin_of_a_slow_change_is_the_row_that_began_it() -> None:
    """`closed → opening → open`: the shutter is open from the last row, started at the first."""
    assert _periods("cover", ("closed", 0), ("opening", 5), ("open", 5.3), until=60) == [
        ("open", 5.3, 60, 5)
    ]
    # A partly closed shutter that stops is open again; whoever began the move did it.
    assert _periods("cover", ("open", 0), ("closing", 5), ("open", 5.2), until=60) == [
        ("open", 0, 5, 0),
        ("open", 5.2, 60, 5),
    ]
    assert _periods("media_player", ("idle", 0), ("buffering", 5), ("playing", 5.1), until=60) == [
        ("playing", 5.1, 60, 5)
    ]


def test_a_transitional_state_means_nothing_in_a_domain_that_has_none() -> None:
    # A light does not "open"; the origin stays the row that turned it on.
    assert _periods("light", ("off", 0), ("opening", 5), ("on", 6), until=60) == [("on", 6, 60, 6)]


def test_a_slow_change_and_a_gap() -> None:
    # Lost while moving and back in the same movement: still one change.
    assert _periods(
        "cover",
        ("closed", 0),
        ("opening", 5),
        ("unavailable", 5.1),
        ("opening", 5.2),
        ("open", 5.4),
        until=60,
    ) == [("open", 5.4, 60, 5)]
    # Lost while moving and back already open: nobody saw it arrive.
    assert _periods(
        "cover", ("closed", 0), ("opening", 5), ("unavailable", 5.1), ("open", 5.4), until=60
    ) == [("open", 5.4, 60, None)]
    # The movement itself came out of a gap.
    assert _periods(
        "cover", ("closed", 0), ("unavailable", 4), ("opening", 5), ("open", 5.4), until=60
    ) == [("open", 5.4, 60, None)]
    # Something else happened in between: the earlier movement is not the origin.
    assert _periods("cover", ("opening", 0), ("closed", 1), ("open", 5), until=60) == [
        ("open", 5, 60, 5)
    ]


def test_what_counts_as_a_gap_and_as_a_transition() -> None:
    assert {"unavailable", "unknown"} == GAP_STATES
    assert {
        "cover": {"opening", "closing"},
        "media_player": {"buffering"},
    } == TRANSITIONAL_STATES
    assert isinstance(on_periods("light", _stretches(("on", 0), until=1))[0], OnPeriod)
