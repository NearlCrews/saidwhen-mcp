"""A reminder waits, still queued, until this program may control Reminders.

macOS asks once whether the program may script Reminders, and only when the
program first tries. A write attempted before the answer would fail and be
parked for manual review; the scanner asks first and leaves the reminder for
the next run instead.
"""

from __future__ import annotations

import pytest

from saidwhen.actions import delivery as action_delivery
from saidwhen.actions import scanner as action_scanner
from saidwhen.integrations import bounded_subprocess
from saidwhen.store import db
from tests._helpers import ACTION_TS, make_action, mirror_message

pytestmark = pytest.mark.usefixtures("no_date_has_passed")

# The suite replaces the probe with a stub that always succeeds; keep the real one.
_reminders_scriptable = action_delivery._reminders_scriptable


@pytest.fixture
def reminder(mirror) -> action_scanner.Action:
    db.upsert_chat(mirror, 1, "chat-1", "Chat 1", "+15551112222")
    db.upsert_messages(mirror, [mirror_message(1, "synthetic message", date_unix=ACTION_TS)])
    mirror.commit()
    return make_action(type="reminder", title="Call back", date=None, time=None, source_rowids=[1])


@pytest.fixture
def writes(monkeypatch) -> list[str]:
    calls: list[str] = []

    def _process(action, *, dry_run=False, event_id=None):
        calls.append(action.title)
        return True

    monkeypatch.setattr(action_scanner, "process_action", _process)
    return calls


def _status(mirror, action) -> str:
    return mirror.execute(
        "SELECT status FROM action_log WHERE candidate_key = ?",
        (action_scanner._action_fingerprint(action),),
    ).fetchone()["status"]


def test_reminder_stays_queued_until_reminders_answers(
    mirror, reminder, writes, monkeypatch, capsys
):
    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: False)

    assert action_scanner._deliver_actions([reminder], dry_run=False) is True

    assert writes == []
    assert _status(mirror, reminder) == "reserved"
    assert "Automation" in capsys.readouterr().err

    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: True)

    assert action_scanner._deliver_actions([reminder], dry_run=False) is False
    assert writes == ["Call back"]
    assert _status(mirror, reminder) == "created"


def test_calendar_events_do_not_ask_reminders(mirror, reminder, writes, monkeypatch):
    def _never():
        raise AssertionError("a calendar event must not probe Reminders")

    monkeypatch.setattr(action_delivery, "_reminders_scriptable", _never)
    event = make_action(source_rowids=[1])

    assert action_scanner._deliver_actions([event], dry_run=False) is False
    assert writes == [event.title]


@pytest.mark.parametrize("change", ["reschedule", "cancel"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_a_change_to_a_reminder_is_parked_without_reminders(
    mirror, reminder, writes, monkeypatch, change, interrupted
):
    """It is never written, so waiting for permission would queue it for nothing."""

    def _never(*_args):
        raise AssertionError("a parked change must not ask Reminders")

    monkeypatch.setattr(action_delivery, "_reminders_scriptable", _never)
    monkeypatch.setattr(action_scanner, "find_reminder", _never)
    reminder.change_type = change
    if interrupted:
        action_scanner._reserve_action_batches(mirror, [reminder], [1])
        action_scanner._mark_action_attempting(mirror, action_scanner._action_fingerprint(reminder))

    assert action_scanner._deliver_actions([reminder], dry_run=False) is False

    assert writes == []
    assert _status(mirror, reminder) == "needs_review"


def test_geofenced_reminder_for_remindctl_does_not_ask_applescript(monkeypatch):
    monkeypatch.setattr(action_delivery, "_remindctl_available", lambda: True)
    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: False)

    with_place = make_action(type="reminder", location="Example Market", date=None, time=None)
    without_place = make_action(type="reminder", date=None, time=None)

    assert action_delivery.reminder_sink_ready(with_place) is True
    assert action_delivery.reminder_sink_ready(without_place) is False


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (0, True),
        (1, False),
        (bounded_subprocess.ProcessTimeoutError("unanswered prompt"), False),
        (OSError("no osascript"), False),
    ],
    ids=["allowed", "refused", "unanswered", "missing"],
)
def test_probe_asks_once_and_reads_only_the_exit_status(monkeypatch, outcome, expected):
    calls: list[list[str]] = []

    def _run(cmd, **_kwargs):
        calls.append(cmd)
        if isinstance(outcome, Exception):
            raise outcome
        return bounded_subprocess.ProcessResult(
            args=tuple(cmd), returncode=outcome, stdout=b"3", stderr=b"private"
        )

    monkeypatch.setattr(bounded_subprocess, "run", _run)
    _reminders_scriptable.cache_clear()
    try:
        assert _reminders_scriptable() is expected
        assert _reminders_scriptable() is expected
    finally:
        _reminders_scriptable.cache_clear()

    assert len(calls) == 1
    assert calls[0][1:] == ["-e", action_delivery._REMINDERS_PROBE_SCRIPT]


def test_an_unknown_action_type_writes_nothing(monkeypatch, capsys):
    def _refuse(*_args, **_kwargs):
        raise AssertionError("an unknown action type reached a sink")

    monkeypatch.setattr(action_delivery, "create_calendar_event", _refuse)
    monkeypatch.setattr(action_delivery, "create_reminder", _refuse)

    assert action_delivery.process_action(make_action(type="payment")) is False
    assert "Unknown or missing action type" in capsys.readouterr().err
