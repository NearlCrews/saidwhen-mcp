"""A plan restated by a later message must not create a second external item."""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import config
from saidwhen.actions import duplicates as action_duplicates
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import db
from tests._helpers import ACTION_TS as _TS
from tests._helpers import mirror_message, ready_text, reserve_candidate

pytestmark = pytest.mark.usefixtures("no_date_has_passed")

_DAY = 86_400.0


@pytest.fixture
def mirror(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTION_DUPLICATE_WINDOW_DAYS", 14, raising=False)
    conn = mirror
    for chat_id in (1, 2):
        db.upsert_chat(conn, chat_id, f"chat-{chat_id}", f"Chat {chat_id}", "+15551112222")
    conn.commit()
    return conn


def _insert_msg(
    conn: sqlite3.Connection,
    rowid: int,
    *,
    date_unix: float = _TS,
    chat_id: int = 1,
    text: str | None = None,
) -> None:
    body = f"synthetic message {rowid}" if text is None else text
    db.upsert_messages(
        conn,
        [
            mirror_message(
                rowid, body, chat_id=chat_id, date_unix=date_unix, sender_handle="+15551112222"
            )
        ],
    )
    conn.commit()


def _event(rowid: int, **overrides) -> action_scanner.Action:
    fields = {
        "type": "calendar_event",
        "title": "Dentist appointment",
        "sender": "Contact",
        "confidence": 0.9,
        "date": "2026-08-10",
        "time": "14:00",
        "source_rowids": [rowid],
    }
    fields.update(overrides)
    return action_scanner.Action(**fields)


def _reminder(rowid: int, **overrides) -> action_scanner.Action:
    fields = {
        "type": "reminder",
        "title": "Pick up the prescription",
        "sender": "Contact",
        "confidence": 0.9,
        "source_rowids": [rowid],
    }
    fields.update(overrides)
    return action_scanner.Action(**fields)


@pytest.fixture
def writes(monkeypatch):
    """Record external writes instead of calling Calendar/Reminders."""
    calls: list[tuple[str, bool]] = []

    def _process(action, *, dry_run=False, event_id=None):
        calls.append((action.title, dry_run))
        return True

    monkeypatch.setattr(action_scanner, "process_action", _process)
    return calls


def _row(conn: sqlite3.Connection, action: action_scanner.Action) -> sqlite3.Row:
    return conn.execute(
        "SELECT status, review_reason FROM action_log WHERE candidate_key = ?",
        (action_scanner._action_fingerprint(action),),
    ).fetchone()


def test_restated_event_in_one_run_is_written_once(mirror, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    first, second = _event(1), _event(2)

    failed = action_scanner._deliver_actions([first, second], dry_run=False)

    assert failed is False
    assert len(writes) == 1
    assert _row(mirror, first)["status"] == "created"
    duplicate = _row(mirror, second)
    assert duplicate["status"] == "dismissed"
    assert duplicate["review_reason"].startswith("duplicate of ")


def test_restated_event_in_a_later_run_is_written_once(mirror, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 4 * _DAY)
    first, second = _event(1), _event(2, title="Dentist Appointment")

    assert action_scanner._deliver_actions([first], dry_run=False) is False
    assert action_scanner._deliver_actions([second], dry_run=False) is False

    assert len(writes) == 1
    assert _row(mirror, second)["status"] == "dismissed"


def test_same_title_about_different_reference_codes_is_two_items(mirror, writes):
    # An automated sender texts once per order; the model gives every text
    # the same title, so only the code in the message tells them apart.
    _insert_msg(mirror, 1, text=ready_text("ABCDXXXX"))
    _insert_msg(mirror, 2, date_unix=_TS + 60, text=ready_text("EFGHXXXX"))
    first, second = _reminder(1), _reminder(2)

    action_scanner._deliver_actions([first, second], dry_run=False)

    assert len(writes) == 2
    assert _row(mirror, second)["status"] == "created"


def test_a_code_both_messages_share_does_not_merge_different_orders(mirror, writes):
    # The store number is in every text; the order number still differs.
    _insert_msg(mirror, 1, text="Order ORD48213 is ready at STORE-0042")
    _insert_msg(mirror, 2, date_unix=_TS + 60, text="Order ORD48214 is ready at STORE-0042")
    first, second = _reminder(1, title="Pick up order"), _reminder(2, title="Pick up order")

    action_scanner._deliver_actions([first, second], dry_run=False)

    assert len(writes) == 2
    assert _row(mirror, second)["status"] == "created"


def test_repeat_about_the_same_reference_code_is_written_once(mirror, writes):
    _insert_msg(mirror, 1, text=ready_text("ABCDXXXX"))
    _insert_msg(mirror, 2, date_unix=_TS + 60, text=ready_text("EFGHXXXX"))
    reminder_text = "Pharmacy: Rx ABCDXXXX is filled and still waiting for pick-up."
    _insert_msg(mirror, 3, date_unix=_TS + 3 * _DAY, text=reminder_text)
    first, second, nag = _reminder(1), _reminder(2), _reminder(3)

    action_scanner._deliver_actions([first, second], dry_run=False)
    action_scanner._deliver_actions([nag], dry_run=False)

    assert len(writes) == 2
    duplicate = _row(mirror, nag)
    assert duplicate["status"] == "dismissed"
    assert duplicate["review_reason"].startswith("duplicate of ")


@pytest.mark.parametrize(
    ("first_title", "repeat_text", "repeat_title"),
    [
        # The earlier reminder was written before titles named the code.
        ("Pay bill", "Invoice INV-2024-00017 is due", "Pay bill (INV-2024-00017)"),
        # The follow-up text does not repeat the code.
        ("Pay bill (INV-2024-00017)", "Your invoice is still unpaid", "Pay bill"),
    ],
)
def test_a_code_in_one_title_does_not_hide_a_repeat(
    mirror, writes, first_title, repeat_text, repeat_title
):
    _insert_msg(mirror, 1, text="Invoice INV-2024-00017 is due")
    _insert_msg(mirror, 2, date_unix=_TS + 2 * _DAY, text=repeat_text)
    first, repeat = _reminder(1, title=first_title), _reminder(2, title=repeat_title)

    action_scanner._deliver_actions([first], dry_run=False)
    action_scanner._deliver_actions([repeat], dry_run=False)

    assert len(writes) == 1
    assert _row(mirror, repeat)["status"] == "dismissed"


def test_message_without_a_reference_code_still_matches_by_title(mirror, writes):
    _insert_msg(mirror, 1, text=ready_text("ABCDXXXX"))
    _insert_msg(mirror, 2, date_unix=_TS + 60, text="Don't forget the prescription")
    first, second = _reminder(1), _reminder(2)

    action_scanner._deliver_actions([first, second], dry_run=False)

    assert len(writes) == 1


def test_restated_undated_reminder_is_written_once(mirror, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 3 * _DAY)
    first, second = _reminder(1), _reminder(2, type="todo")

    assert action_scanner._deliver_actions([first], dry_run=False) is False
    assert action_scanner._deliver_actions([second], dry_run=False) is False

    assert len(writes) == 1
    assert _row(mirror, second)["status"] == "dismissed"


def _deliver_each(*actions: action_scanner.Action) -> None:
    for action in actions:
        assert action_scanner._deliver_actions([action], dry_run=False) is False


@pytest.mark.parametrize(
    "second_overrides",
    [
        pytest.param({"date": "2026-08-11"}, id="different-day"),
        pytest.param({"title": "Soccer practice"}, id="unrelated-title-same-slot"),
        pytest.param({"title": "Dentist follow-up call", "time": "16:30"}, id="other-time"),
        pytest.param({"type": "reminder", "time": None}, id="other-sink"),
    ],
)
def test_distinct_items_in_one_chat_are_both_written(mirror, writes, second_overrides):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    first, second = _event(1), _event(2, **second_overrides)

    _deliver_each(first, second)

    assert len(writes) == 2
    assert _row(mirror, second)["status"] == "created"


def test_same_plan_in_another_chat_is_still_written(mirror, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, chat_id=2)

    _deliver_each(_event(1), _event(2))

    assert len(writes) == 2


@pytest.mark.parametrize(
    ("second_overrides", "detail"),
    [
        pytest.param({"time": "15:30"}, "same title and day, different time", id="moved"),
        pytest.param({"time": None}, "only one has a date or time", id="untimed"),
        pytest.param(
            {"title": "Dentist cleaning visit"},
            "similar title, same schedule",
            id="similar-title",
        ),
    ],
)
def test_partial_match_is_parked_for_review_not_written(mirror, writes, second_overrides, detail):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    first, second = _event(1, title="Dentist cleaning appointment"), _event(2, **second_overrides)
    if "title" not in second_overrides:
        second.title = first.title

    _deliver_each(first, second)

    assert len(writes) == 1
    parked = _row(mirror, second)
    assert parked["status"] == "needs_review"
    assert parked["review_reason"].startswith("possible duplicate of ")
    assert detail in parked["review_reason"]


def test_review_reason_never_contains_the_title(mirror, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    first, second = _event(1), _event(2, time="15:30")

    _deliver_each(first, second)

    reason = _row(mirror, second)["review_reason"]
    assert "Dentist" not in reason
    assert action_scanner._action_fingerprint(first)[:12] in reason


def test_unwritten_earlier_candidate_does_not_suppress_a_restatement(mirror, monkeypatch):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    first, second = _event(1), _event(2)
    outcomes = iter([False, True])
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: next(outcomes),
    )

    assert action_scanner._deliver_actions([first, second], dry_run=False) is True

    assert _row(mirror, first)["status"] == "attempting"
    assert _row(mirror, second)["status"] == "created"


def test_failed_first_write_is_retired_once_its_restatement_exists(mirror, monkeypatch, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    first, second = _event(1), _event(2)
    outcomes = iter([False, True])
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: next(outcomes),
    )
    assert action_scanner._deliver_actions([first, second], dry_run=False) is True
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: pytest.fail("the restated event already exists"),
    )

    assert action_scanner._deliver_actions([first], dry_run=False) is False

    assert _row(mirror, first)["status"] == "dismissed"


def test_undated_reminder_window_bounds_the_match(mirror, writes, monkeypatch):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 15 * _DAY)
    _insert_msg(mirror, 3, date_unix=_TS + 16 * _DAY)

    _deliver_each(_reminder(1), _reminder(2))
    assert len(writes) == 2  # 15 days apart: outside the 14-day window

    _deliver_each(_reminder(3))
    assert len(writes) == 2  # one day after the second: a restatement

    monkeypatch.setattr(config, "ACTION_DUPLICATE_WINDOW_DAYS", 0)
    _insert_msg(mirror, 4, date_unix=_TS + 16 * _DAY + 60)
    _deliver_each(_reminder(4))
    assert len(writes) == 3  # 0 disables undated matching


def test_dated_reminders_match_on_their_date_not_the_window(mirror, writes, monkeypatch):
    monkeypatch.setattr(config, "ACTION_DUPLICATE_WINDOW_DAYS", 0)
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 20 * _DAY)
    _insert_msg(mirror, 3, date_unix=_TS + 21 * _DAY)

    _deliver_each(
        _reminder(1, date="2026-09-01"),
        _reminder(2, date="2026-09-01"),
        _reminder(3, date="2026-09-02"),
    )

    assert len(writes) == 2


def test_undated_restatement_of_a_dated_reminder_is_parked(mirror, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + _DAY)
    second = _reminder(2)

    _deliver_each(_reminder(1, date="2026-08-07"), second)

    assert len(writes) == 1
    assert _row(mirror, second)["status"] == "needs_review"


def test_match_against_a_cancel_marked_event_is_parked(mirror, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    _insert_msg(mirror, 3, date_unix=_TS + 1200)
    first, restated = _event(1), _event(3)
    _deliver_each(first)
    first_key = action_scanner._action_fingerprint(first)
    event_id = action_scanner._calendar_event_id(first_key)
    cancel = _event(2, change_type="cancel", date=None, time=None)
    reserve_candidate(mirror, cancel)
    mirror.execute(
        "UPDATE action_log SET status = 'created', change_target_id = ? WHERE candidate_key = ?",
        (event_id, action_scanner._action_fingerprint(cancel)),
    )
    mirror.commit()

    _deliver_each(restated)

    assert len(writes) == 1
    parked = _row(mirror, restated)
    assert parked["status"] == "needs_review"
    assert "marked cancelled" in parked["review_reason"]


def test_missing_trigger_row_never_blocks_a_write(mirror, writes):
    _insert_msg(mirror, 1)

    _deliver_each(_event(1), _event(99))

    assert len(writes) == 2


def test_failed_duplicate_check_leaves_the_candidate_retryable(mirror, writes, monkeypatch):
    _insert_msg(mirror, 1)
    action = _reminder(1)

    def _broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("synthetic failure")

    monkeypatch.setattr(action_scanner, "find_restatement", _broken)

    assert action_scanner._deliver_actions([action], dry_run=False) is True

    assert writes == []
    assert _row(mirror, action)["status"] == "reserved"


def test_dry_run_previews_a_restatement_without_writing_state(mirror, writes, capsys):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    _insert_msg(mirror, 3, date_unix=_TS + 1200)

    failed = action_scanner._deliver_actions(
        [_event(1), _event(2), _event(3, time="15:30")],
        dry_run=True,
    )

    assert failed is False
    assert writes == [("Dentist appointment", True)]
    output = capsys.readouterr().out
    assert "[DRY RUN] Would skip" in output
    assert "[DRY RUN] Would park for review" in output
    assert "Dentist" not in output
    assert mirror.execute("SELECT COUNT(*) FROM action_log").fetchone()[0] == 0


def test_dry_run_compares_against_previously_created_actions(mirror, writes):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + _DAY)
    _deliver_each(_event(1))

    assert action_scanner._deliver_actions([_event(2)], dry_run=True) is False

    assert writes == [("Dentist appointment", False)]


def test_plan_change_is_never_treated_as_a_restatement(mirror):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 600)
    change = _event(2, change_type="reschedule")

    assert action_duplicates.find_restatement(mirror, change, "k") is None


@pytest.mark.parametrize(
    ("left", "right", "minimum", "maximum"),
    [
        ("Dentist appointment", "dentist  APPOINTMENT", 1.0, 1.0),
        ("Dinner at Example Pizza", "Dinner at Example Pizza with Sam", 0.6, 1.0),
        ("Pick up Emma", "Pick up Omar", 0.0, 0.39),
        ("歯医者の予約", "歯医者の予約", 1.0, 1.0),
        ("Ужин в субботу", "Ужин в субботу вечером", 0.6, 1.0),
        ("Dinner", "Lunch", 0.0, 0.0),
        ("", "", 1.0, 1.0),
    ],
)
def test_title_similarity(left, right, minimum, maximum):
    assert minimum <= action_duplicates._title_similarity(left, right) <= maximum


@pytest.mark.parametrize(
    ("first_title", "second_title"),
    [
        ("Call Al", "Call Bo"),
        ("Pay invoice 41", "Pay invoice 42"),
        ("Pay Q3 taxes", "Pay Q4 taxes"),
        ("Buy size 10 shoes", "Buy size 12 shoes"),
        ("Pick up Casey from soccer practice", "Pick up Robin from soccer practice"),
    ],
)
def test_titles_that_each_name_something_else_are_reviewed_not_dropped(
    mirror, writes, first_title, second_title
):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 60)
    first, second = _reminder(1, title=first_title), _reminder(2, title=second_title)

    action_scanner._deliver_actions([first, second], dry_run=False)

    assert [title for title, _dry_run in writes] == [first_title]
    row = _row(mirror, second)
    assert row["status"] == "needs_review"
    assert row["review_reason"].endswith("similar title, same schedule")


@pytest.mark.parametrize(
    ("first_title", "second_title"),
    [
        ("Pay invoice 41", "Pay invoice 41"),
        ("Call Al", "call  al"),
        ("Dinner at Example Cafe", "Dinner in the Example Cafe"),
        ("Return the library books", "Return library books to Al"),
    ],
    ids=["identical", "case-and-spacing", "function-words", "one-side-adds"],
)
def test_a_repeat_is_still_skipped(mirror, writes, first_title, second_title):
    _insert_msg(mirror, 1)
    _insert_msg(mirror, 2, date_unix=_TS + 60)
    first, second = _reminder(1, title=first_title), _reminder(2, title=second_title)

    action_scanner._deliver_actions([first, second], dry_run=False)

    assert len(writes) == 1
    assert _row(mirror, second)["status"] == "dismissed"


@pytest.mark.parametrize("value", ["25:00", "12:75", "noon", 1400])
def test_malformed_time_is_rejected_not_guessed(value):
    with pytest.raises(ValueError, match="time"):
        action_duplicates._parse_minutes(value)
