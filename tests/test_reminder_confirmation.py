"""A reminder write is confirmed against Reminders itself before a person is asked.

A helper that reports failure, or a run that stops mid-write, leaves the
outcome unknown, and a second write could make a second reminder. The scanner
asks Reminders whether the reminder exists: found means written; confirmed
absent means writing it is safe; only no answer goes to manual review.
"""

from __future__ import annotations

import pytest

from saidwhen import config
from saidwhen.actions import delivery as action_delivery
from saidwhen.actions import scanner as action_scanner
from saidwhen.integrations import bounded_subprocess
from saidwhen.store import db
from tests._helpers import (
    ACTION_TS,
    capture_reminder_command,
    make_action,
    mirror_message,
    reminder_script_fields,
)

_REMINDER_ID = "x-apple-reminder://0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"


@pytest.fixture
def reminder(mirror) -> action_scanner.Action:
    db.upsert_chat(mirror, 1, "chat-1", "Chat 1", "+15551112222")
    db.upsert_messages(
        mirror,
        [
            mirror_message(1, "earlier line", date_unix=ACTION_TS - 60),
            mirror_message(2, "synthetic trigger", date_unix=ACTION_TS),
        ],
    )
    mirror.commit()
    return make_action(type="reminder", title="Call back", date=None, time=None, source_rowids=[2])


def _ledger_row(mirror, action):
    return mirror.execute(
        "SELECT status, external_id, review_reason FROM action_log WHERE candidate_key = ?",
        (action_scanner._action_fingerprint(action),),
    ).fetchone()


def _script_writes(monkeypatch, outcomes: list[bool | str]) -> list[str]:
    """Make each write attempt report the next outcome; return the attempts made."""
    attempts: list[str] = []

    def _process(action, *, dry_run=False, event_id=None):
        attempts.append(action.title)
        return outcomes[len(attempts) - 1]

    monkeypatch.setattr(action_scanner, "process_action", _process)
    return attempts


def _reminders_answers(monkeypatch, *answers: str | Exception | None) -> list[int]:
    """Make each lookup give the next answer; return a counter of lookups."""
    lookups: list[int] = []

    def _find(_action):
        lookups.append(1)
        answer = answers[len(lookups) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(action_scanner, "find_reminder", _find)
    return lookups


# ---------------------------------------------------------------------------
# The helper commands
# ---------------------------------------------------------------------------


def test_write_returns_the_id_reminders_reports(monkeypatch):
    def _run(cmd, **_kwargs):
        return bounded_subprocess.ProcessResult(
            args=tuple(cmd), returncode=0, stdout=f"{_REMINDER_ID}\n".encode(), stderr=b""
        )

    monkeypatch.setattr(bounded_subprocess, "run", _run)

    assert action_scanner.create_reminder(make_action(type="reminder", date=None)) == _REMINDER_ID


@pytest.mark.parametrize("output", [b"", b"ok\n", b"x-apple-reminder://short\n"])
def test_write_without_a_usable_id_still_succeeds(monkeypatch, output):
    def _run(cmd, **_kwargs):
        return bounded_subprocess.ProcessResult(
            args=tuple(cmd), returncode=0, stdout=output, stderr=b""
        )

    monkeypatch.setattr(bounded_subprocess, "run", _run)

    assert action_scanner.create_reminder(make_action(type="reminder", date=None)) is True


def test_lookup_matches_the_title_and_the_notes_without_the_excerpt(mirror, reminder, monkeypatch):
    monkeypatch.setattr(config, "ACTION_EXCERPT_MAX_MESSAGES", 4)
    written = capture_reminder_command(monkeypatch)
    assert action_scanner.create_reminder(reminder)
    notes = reminder_script_fields(written)["notes"]
    looked_up = capture_reminder_command(monkeypatch)

    assert action_delivery.find_reminder(reminder) is None

    script, separator, title, notes_head = looked_up[2:]
    assert (script, separator) == (action_delivery._FIND_REMINDER_SCRIPT, "--")
    assert title == reminder_script_fields(written)["title"]
    assert "earlier line" in notes
    assert "earlier line" not in notes_head
    assert notes.startswith(notes_head + "\n")


@pytest.mark.parametrize(
    ("returncode", "output", "expected"),
    [(0, f"{_REMINDER_ID}\n".encode(), _REMINDER_ID), (0, b"\n", None)],
    ids=["found", "absent"],
)
def test_lookup_reads_an_id_or_nothing(monkeypatch, returncode, output, expected):
    def _run(cmd, **_kwargs):
        return bounded_subprocess.ProcessResult(
            args=tuple(cmd), returncode=returncode, stdout=output, stderr=b""
        )

    monkeypatch.setattr(bounded_subprocess, "run", _run)

    assert action_delivery.find_reminder(make_action(type="reminder", date=None)) == expected


@pytest.mark.parametrize(
    "outcome",
    [
        1,
        b"something else",
        bounded_subprocess.ProcessTimeoutError("no answer"),
        OSError("no osascript"),
    ],
    ids=["refused", "unexpected-answer", "no-answer", "missing"],
)
def test_lookup_that_cannot_tell_raises(monkeypatch, outcome):
    def _run(cmd, **_kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        failed = isinstance(outcome, int)
        return bounded_subprocess.ProcessResult(
            args=tuple(cmd),
            returncode=outcome if failed else 0,
            stdout=b"" if failed else outcome,
            stderr=b"private",
        )

    monkeypatch.setattr(bounded_subprocess, "run", _run)

    with pytest.raises(action_delivery.ReminderLookupError) as raised:
        action_delivery.find_reminder(make_action(type="reminder", date=None))
    assert "private" not in str(raised.value)


def test_lookup_of_an_action_with_an_invalid_date_cannot_tell():
    with pytest.raises(action_delivery.ReminderLookupError):
        action_delivery.find_reminder(make_action(type="reminder", date="2026-02-30"))


# ---------------------------------------------------------------------------
# A write that reports failure
# ---------------------------------------------------------------------------


def test_successful_write_records_the_reminder_id(mirror, reminder, monkeypatch):
    attempts = _script_writes(monkeypatch, [_REMINDER_ID])
    lookups = _reminders_answers(monkeypatch)

    assert action_scanner._deliver_actions([reminder], dry_run=False) is False

    row = _ledger_row(mirror, reminder)
    assert (row["status"], row["external_id"]) == ("created", _REMINDER_ID)
    assert (len(attempts), len(lookups)) == (1, 0)


def test_reported_failure_that_wrote_the_reminder_is_recorded_as_created(
    mirror, reminder, monkeypatch
):
    attempts = _script_writes(monkeypatch, [False])
    _reminders_answers(monkeypatch, _REMINDER_ID)

    assert action_scanner._deliver_actions([reminder], dry_run=False) is False

    row = _ledger_row(mirror, reminder)
    assert (row["status"], row["external_id"]) == ("created", _REMINDER_ID)
    assert len(attempts) == 1


def test_confirmed_absence_allows_one_more_attempt(mirror, reminder, monkeypatch):
    attempts = _script_writes(monkeypatch, [False, True])
    lookups = _reminders_answers(monkeypatch, None)

    assert action_scanner._deliver_actions([reminder], dry_run=False) is False

    assert _ledger_row(mirror, reminder)["status"] == "created"
    assert (len(attempts), len(lookups)) == (2, 1)


def test_two_failures_with_no_reminder_are_parked_with_the_reason(mirror, reminder, monkeypatch):
    attempts = _script_writes(monkeypatch, [False, False])
    _reminders_answers(monkeypatch, None, None)

    assert action_scanner._deliver_actions([reminder], dry_run=False) is True

    row = _ledger_row(mirror, reminder)
    assert row["status"] == "needs_review"
    assert row["review_reason"] == action_scanner._REMINDER_NOT_WRITTEN_REASON
    assert len(attempts) == 2


def test_failure_reminders_cannot_explain_is_parked_without_a_second_write(
    mirror, reminder, monkeypatch
):
    attempts = _script_writes(monkeypatch, [False])
    _reminders_answers(monkeypatch, action_delivery.ReminderLookupError("no answer"))

    assert action_scanner._deliver_actions([reminder], dry_run=False) is True

    row = _ledger_row(mirror, reminder)
    assert (row["status"], row["review_reason"]) == ("needs_review", None)
    assert len(attempts) == 1


def test_a_dry_run_never_asks_reminders(mirror, reminder, monkeypatch):
    _script_writes(monkeypatch, [False])
    lookups = _reminders_answers(monkeypatch)

    assert action_scanner._deliver_actions([reminder], dry_run=True) is True
    assert lookups == []


# ---------------------------------------------------------------------------
# A run that stopped between starting a write and recording it
# ---------------------------------------------------------------------------


@pytest.fixture
def interrupted(mirror, reminder, monkeypatch) -> action_scanner.Action:
    """The reminder as an earlier run left it: write started, outcome unrecorded."""

    def _stop(action, *, dry_run=False, event_id=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(action_scanner, "process_action", _stop)
    with pytest.raises(KeyboardInterrupt):
        action_scanner._deliver_actions([reminder], dry_run=False)
    assert _ledger_row(mirror, reminder)["status"] == "attempting"
    return reminder


def test_interrupted_write_that_reached_reminders_is_recorded(mirror, interrupted, monkeypatch):
    attempts = _script_writes(monkeypatch, [True])
    _reminders_answers(monkeypatch, _REMINDER_ID)

    assert action_scanner._deliver_actions([interrupted], dry_run=False) is False

    row = _ledger_row(mirror, interrupted)
    assert (row["status"], row["external_id"]) == ("created", _REMINDER_ID)
    assert attempts == []


def test_interrupted_write_that_never_reached_reminders_is_written(
    mirror, interrupted, monkeypatch
):
    attempts = _script_writes(monkeypatch, [_REMINDER_ID])
    _reminders_answers(monkeypatch, None)

    assert action_scanner._deliver_actions([interrupted], dry_run=False) is False

    row = _ledger_row(mirror, interrupted)
    assert (row["status"], row["external_id"]) == ("created", _REMINDER_ID)
    assert len(attempts) == 1


def test_interrupted_write_reminders_cannot_explain_goes_to_review(
    mirror, interrupted, monkeypatch
):
    attempts = _script_writes(monkeypatch, [True])
    _reminders_answers(monkeypatch, action_delivery.ReminderLookupError("no answer"))

    action_scanner._deliver_actions([interrupted], dry_run=False)

    assert _ledger_row(mirror, interrupted)["status"] == "needs_review"
    assert attempts == []
