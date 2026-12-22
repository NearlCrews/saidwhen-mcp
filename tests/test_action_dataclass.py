"""``action_scanner.Action.from_json`` — validator + back-compat semantics."""

import pytest

from saidwhen import config
from saidwhen.actions.scanner import Action
from tests._helpers import action_payload as _payload


def test_rejects_non_dict():
    assert Action.from_json(None) is None
    assert Action.from_json("not a dict") is None
    assert Action.from_json([1, 2, 3]) is None


def test_rejects_unknown_type():
    assert Action.from_json(_payload(type="appointment")) is None
    assert Action.from_json(_payload(type=None)) is None
    assert Action.from_json({k: v for k, v in _payload().items() if k != "type"}) is None


def test_rejects_none_confidence():
    """Drops bad items rather than propagating TypeError on the comparison."""
    assert Action.from_json(_payload(confidence=None)) is None


def test_rejects_non_numeric_confidence():
    assert Action.from_json(_payload(confidence="not a number")) is None


def test_rejects_boolean_confidence():
    assert Action.from_json(_payload(confidence=True)) is None
    assert Action.from_json(_payload(confidence=False)) is None


def test_rejects_infinite_confidence():
    """``inf >= 0.7`` is True, so without the finite-check ``inf`` would
    pass the filter. Reject at parse time."""
    assert Action.from_json(_payload(confidence=float("inf"))) is None
    assert Action.from_json(_payload(confidence=float("-inf"))) is None


def test_rejects_nan_confidence():
    assert Action.from_json(_payload(confidence=float("nan"))) is None


def test_rejects_out_of_range_confidence():
    assert Action.from_json(_payload(confidence=1.5)) is None
    assert Action.from_json(_payload(confidence=-0.1)) is None
    assert Action.from_json(_payload(confidence="1e10")) is None


def test_coerces_string_confidence():
    a = Action.from_json(_payload(confidence="0.5"))
    assert a is not None
    assert a.confidence == 0.5


def test_missing_relevance_flag_is_rejected():
    p = _payload()
    del p["involves_user_directly"]
    assert Action.from_json(p) is None


def test_unknown_priority_normalized_to_none():
    a = Action.from_json(_payload(priority="urgent"))
    assert a is not None
    assert a.priority is None


def test_string_booleans_are_rejected():
    """Strict Structured Outputs must still pass local type validation."""
    assert Action.from_json(_payload(involves_user_directly="false")) is None
    assert Action.from_json(_payload(involves_user_directly="true")) is None
    assert Action.from_json(_payload(involves_user_directly=1)) is None


def test_ambiguous_boolean_is_rejected():
    assert Action.from_json(_payload(involves_user_directly="definitely")) is None


def test_priority_none_string_normalized_to_none():
    a = Action.from_json(_payload(priority="none"))
    assert a is not None
    assert a.priority is None


def test_source_rowids_default_is_independent_list():
    """``field(default_factory=list)`` must yield a fresh list per instance."""
    a = Action.from_json(_payload())
    b = Action.from_json(_payload())
    assert a is not None
    assert b is not None
    a.source_rowids.append(1)
    assert b.source_rowids == []


def test_slots_blocks_typo_writes():
    """``@dataclass(slots=True)`` catches misspelled attribute assignments."""
    a = Action.from_json(_payload())
    assert a is not None
    with pytest.raises(AttributeError):
        a.titel = "typo"  # type: ignore[attr-defined]


def test_missing_required_fields_is_rejected():
    a = Action.from_json(
        {
            "type": "reminder",
            "sender": "Alice",
            "confidence": 0.9,
        }
    )
    assert a is None


def test_blank_title_is_rejected():
    assert Action.from_json(_payload(title=" \n ")) is None


def test_time_without_date_is_rejected():
    assert Action.from_json(_payload(time="12:00", date=None)) is None


def test_new_enrichment_fields_default_none():
    a = Action.from_json(_payload())
    assert a is not None
    assert a.location is None
    assert a.time_slot is None
    assert a.change_type is None
    assert a.change_target_hint is None


def test_time_slot_resolves_to_concrete_times():
    a = Action.from_json(_payload(type="calendar_event", date="2026-08-07", time_slot="night"))
    assert a is not None
    assert a.time == "19:00"
    assert a.end_time == "21:00"
    assert a.time_slot == "night"


def test_end_time_beside_a_slot_is_kept():
    """ "Friday evening until 10": the slot is the start the end time needs."""
    a = Action.from_json(
        _payload(type="calendar_event", date="2026-08-07", time_slot="evening", end_time="22:00")
    )
    assert a is not None
    assert a.time == config.ACTION_TIME_SLOTS["evening"]
    assert a.end_time == "22:00"


def test_end_time_without_any_start_is_rejected():
    assert (
        Action.from_json(_payload(type="calendar_event", date="2026-08-07", end_time="22:00"))
        is None
    )


def test_explicit_time_beats_slot():
    a = Action.from_json(
        _payload(type="calendar_event", date="2026-08-07", time="13:15", time_slot="night")
    )
    assert a is not None
    assert a.time == "13:15"
    assert a.end_time is None


def test_slot_near_midnight_caps_end_time(monkeypatch):
    monkeypatch.setattr(config, "ACTION_TIME_SLOTS", {**config.ACTION_TIME_SLOTS, "night": "23:30"})
    a = Action.from_json(_payload(type="calendar_event", date="2026-08-07", time_slot="night"))
    assert a is not None
    assert a.time == "23:30"
    assert a.end_time == "23:59"


def test_slot_in_dst_gap_is_rejected(monkeypatch):
    # America/New_York 2026-03-08: 02:00-02:59 does not exist. Silently
    # changing a timed plan into an all-day event would alter its meaning.
    monkeypatch.setattr(config, "ACTION_TIME_SLOTS", {**config.ACTION_TIME_SLOTS, "night": "02:30"})
    a = Action.from_json(_payload(type="calendar_event", date="2026-03-08", time_slot="night"))
    assert a is None


def test_implausibly_long_timed_event_is_rejected(monkeypatch):
    monkeypatch.setattr(config, "ACTION_MAX_TIMED_EVENT_HOURS", 18.0)

    assert (
        Action.from_json(
            _payload(
                type="calendar_event",
                date="2026-08-07",
                time="06:00",
                end_time="05:00",
            )
        )
        is None
    )


def test_invalid_time_slot_is_rejected():
    assert Action.from_json(_payload(time_slot="brunch")) is None


def test_change_fields_validated():
    a = Action.from_json(
        _payload(
            type="calendar_event",
            date="2026-08-07",
            change_type="reschedule",
            change_target_hint="the Wednesday dinner " + "x" * 300,
        )
    )
    assert a is not None
    assert a.change_type == "reschedule"
    assert a.change_target_hint is not None
    assert len(a.change_target_hint) <= 160
    assert Action.from_json(_payload(change_type="explode")) is None


def test_cancel_needs_no_date():
    a = Action.from_json(_payload(type="calendar_event", date=None, change_type="cancel"))
    assert a is not None
    assert a.date is None


def test_calendar_event_without_date_still_rejected_when_not_cancel():
    assert Action.from_json(_payload(type="calendar_event", date=None)) is None


def test_location_normalized_and_capped():
    a = Action.from_json(_payload(location="  Sal's Pizza  " + "x" * 300))
    assert a is not None
    assert a.location is not None
    assert len(a.location) <= 120
    assert a.location.startswith("Sal's Pizza")


def test_create_and_cancel_from_one_trigger_stay_distinct():
    from saidwhen.actions import scanner as action_scanner

    base = _payload(type="calendar_event", date="2026-08-07")
    create = Action.from_json(base, source_rowids=[7])
    cancel = Action.from_json({**base, "change_type": "cancel"}, source_rowids=[7])
    assert create is not None
    assert cancel is not None
    assert action_scanner._action_payload_signature(create) != (
        action_scanner._action_payload_signature(cancel)
    )


def test_location_enters_signature():
    from saidwhen.actions import scanner as action_scanner

    base = _payload(type="calendar_event", date="2026-08-07")
    plain = Action.from_json(base, source_rowids=[7])
    located = Action.from_json({**base, "location": "Sal's Pizza"}, source_rowids=[7])
    assert plain is not None
    assert located is not None
    assert action_scanner._action_payload_signature(plain) != (
        action_scanner._action_payload_signature(located)
    )


def test_dateless_cancel_has_a_signature():
    from saidwhen.actions import scanner as action_scanner

    cancel = Action.from_json(
        _payload(type="calendar_event", date=None, change_type="cancel"),
        source_rowids=[7],
    )
    assert cancel is not None
    signature = action_scanner._action_payload_signature(cancel)
    assert "cancel" in signature


@pytest.mark.parametrize("bad_slot", [["night"], {"slot": "night"}, 19])
def test_non_string_time_slot_is_rejected_not_raised(bad_slot):
    """Unhashable slot values must fail validation instead of raising TypeError.

    ``from_json`` also re-validates persisted ledger payloads, whose callers
    only handle ``None``/``RuntimeError``.
    """
    assert Action.from_json(_payload(date="2026-08-05", time_slot=bad_slot)) is None


@pytest.mark.parametrize("action_type", ["calendar_event", "reminder", "todo"])
@pytest.mark.parametrize(
    ("date", "time"),
    [
        ("9999-12-31", None),
        ("9999-12-31", "23:30"),
        ("2200-01-01", None),
        ("1969-12-31", None),
        ("0001-01-01", "00:30"),
    ],
)
def test_implausible_year_is_rejected_not_raised(action_type, date, time):
    """An all-day event on 9999-12-31 used to pass validation and then overflow."""
    assert Action.from_json(_payload(type=action_type, date=date, time=time)) is None


@pytest.mark.parametrize("date", ["1970-01-01", "2199-12-31"])
def test_supported_year_bounds_are_accepted(date):
    action = Action.from_json(_payload(type="calendar_event", date=date))
    assert action is not None
    assert action.date == date


def test_all_day_event_with_unrepresentable_end_fails_closed_at_the_sink(monkeypatch):
    """A directly built Action must not crash delivery with OverflowError."""
    from saidwhen.actions import scanner as action_scanner
    from tests._helpers import make_action

    assert (
        action_scanner.create_calendar_event(
            make_action(date="9999-12-31", time=None), dry_run=True
        )
        is False
    )


@pytest.mark.parametrize("action_type", ["calendar_event", "reminder"])
def test_unpadded_date_and_time_are_stored_canonically(action_type):
    """Sinks send ``date``/``time`` verbatim, so they must be ``YYYY-MM-DD``/``HH:MM``."""
    action = Action.from_json(
        _payload(type=action_type, date="2026-8-5", time="9:05", end_time="9:45")
    )
    assert action is not None
    assert (action.date, action.time, action.end_time) == ("2026-08-05", "09:05", "09:45")
