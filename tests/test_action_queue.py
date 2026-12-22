"""Accepted actions that could not be written wait in the ledger.

The watermark passes a message once its answer is frozen, so the ledger alone
carries an unfinished write to the next live run. These tests pin who may be
written from that queue, when an action is too old to write unasked, and that
one stuck action holds up neither the others nor the scan.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from datetime import datetime, timedelta

import pytest

from saidwhen import config
from saidwhen.actions import delivery as action_delivery
from saidwhen.actions import ledger as action_ledger
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import db
from tests._helpers import ACTION_TS, action_payload, make_action, make_fake_openai, mirror_message

_DAY = 86_400
_NOW = ACTION_TS + 3_600


def _date(offset_days: int) -> str:
    today = datetime.fromtimestamp(_NOW, config.TZ).date()
    return (today + timedelta(days=offset_days)).isoformat()


class _Clock:
    """A settable stand-in for ``time.time`` in the scanner and the ledger."""

    def __init__(self) -> None:
        self.now = _NOW

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(action_scanner.time, "time", clock)
    return clock


@pytest.fixture
def mirror(mirror, tmp_path, monkeypatch, clock):
    monkeypatch.setattr(action_scanner, "STATE_FILE", tmp_path / "scanner_state.json")
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(config, "CALENDAR_ID", "primary")
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live"])
    db.upsert_chat(mirror, 1, "chat-1", "Chat 1", "+15551112222")
    mirror.commit()
    action_scanner.save_state(
        {
            "last_scan_unix": ACTION_TS,
            "last_rowid": 0,
            "rowid_watermark_initialized": True,
            "revision_watermark_initialized": True,
        }
    )
    return mirror


def _message(conn: sqlite3.Connection, rowid: int, text: str, **overrides) -> None:
    db.upsert_messages(
        conn, [mirror_message(rowid, text, date_unix=ACTION_TS + rowid, **overrides)]
    )
    conn.commit()


def _provider(monkeypatch, items_by_trigger: dict[int, list[dict]]):
    """Answer each request from its trigger rowid; returns the fake client."""

    def _answer(prompt: str) -> str:
        match = re.search(r'"rowid":(\d+),"is_context":false', prompt)
        assert match is not None
        rowid = int(match.group(1))
        return json.dumps(
            {
                "items": [
                    action_payload(trigger_rowid=rowid, **item)
                    for item in items_by_trigger.get(rowid, [])
                ]
            }
        )

    client = make_fake_openai(_answer)
    action_scanner.openai_client.close_clients()
    monkeypatch.setattr("openai.OpenAI", lambda **_: client)
    return client


def _event(title: str, offset_days: int = 3) -> dict:
    return {
        "type": "calendar_event",
        "title": title,
        "date": _date(offset_days),
        "time": "19:00",
    }


def _writes(monkeypatch, *, failing: frozenset[str] = frozenset()) -> list[str]:
    """Record every external write; titles in ``failing`` do not succeed."""
    titles: list[str] = []

    def _process(action, **_kwargs):
        titles.append(action.title)
        return action.title not in failing

    monkeypatch.setattr(action_scanner, "process_action", _process)
    return titles


def _queue(conn: sqlite3.Connection, *actions: action_scanner.Action) -> None:
    """Freeze ``actions`` as an earlier run whose writes never happened."""
    for action in actions:
        rowid = action.source_rowids[0]
        _message(conn, rowid, f"synthetic message {rowid}")
        action_scanner._reserve_action_batches(
            conn, [action], [rowid], trigger_revisions={rowid: 0}
        )
    state = action_scanner.load_state()
    state["last_rowid"] = max(action.source_rowids[0] for action in actions)
    action_scanner.save_state(state)


def _row(conn: sqlite3.Connection, action: action_scanner.Action) -> sqlite3.Row:
    return conn.execute(
        "SELECT status, review_reason FROM action_log WHERE candidate_key = ?",
        (action_scanner._action_fingerprint(action),),
    ).fetchone()


def _queued_event(rowid: int, title: str, offset_days: int = 3) -> action_scanner.Action:
    return make_action(
        title=title, date=_date(offset_days), source_rowids=[rowid], source_revision=0
    )


def test_failed_write_is_retried_without_reading_the_message_again(mirror, monkeypatch):
    _message(mirror, 1, "Dinner on Friday at 7?")
    _message(mirror, 2, "Book club next week")
    client = _provider(monkeypatch, {1: [_event("Dinner")], 2: [_event("Book club", 5)]})
    _writes(monkeypatch, failing=frozenset({"Dinner"}))

    assert action_scanner.main() == 1
    assert action_scanner.load_state()["last_rowid"] == 2
    assert len(client.responses.calls) == 2

    _message(mirror, 3, "ok, thanks for the update")
    client = _provider(monkeypatch, {})
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0
    assert written == ["Dinner"]
    assert len(client.responses.calls) == 1
    assert '"rowid":3,"is_context":false' in client.responses.calls[0]
    assert action_scanner.load_state()["last_rowid"] == 3


def test_a_failed_extraction_still_holds_the_watermark_behind_a_delivered_queue(
    mirror, monkeypatch
):
    from openai import OpenAIError

    queued = _queued_event(1, "Dinner")
    _queue(mirror, queued)
    _message(mirror, 2, "Pay the rent on Friday")
    action_scanner.openai_client.close_clients()
    monkeypatch.setattr("openai.OpenAI", lambda **_: make_fake_openai([OpenAIError("down")]))
    written = _writes(monkeypatch)

    assert action_scanner.main() == 1
    assert written == ["Dinner"]
    assert action_scanner.load_state()["last_rowid"] == 1


@pytest.mark.parametrize(
    ("argv", "enabled"),
    [(["--dry-run"], True), ([], True), (["--live"], False), (["--dry-run"], False)],
    ids=["dry-run", "default", "live-disabled", "dry-run-disabled"],
)
def test_queue_is_written_only_by_an_enabled_live_run(mirror, monkeypatch, argv, enabled):
    queued = _queued_event(1, "Dinner")
    _queue(mirror, queued)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", enabled)
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", *argv])
    written = _writes(monkeypatch)
    before = [tuple(row) for row in mirror.execute("SELECT * FROM action_log")]

    if enabled:
        assert action_scanner.main() == 0
    else:
        with contextlib.suppress(SystemExit):
            assert action_scanner.main() == 2

    assert written == []
    assert [tuple(row) for row in mirror.execute("SELECT * FROM action_log")] == before


@pytest.mark.parametrize(
    ("age", "status"),
    [
        (7 * _DAY, "created"),
        (7 * _DAY + 1, "needs_review"),
        (-7 * _DAY, "created"),
        (-7 * _DAY - 1, "needs_review"),
    ],
    ids=["at-limit", "past-limit", "future-at-limit", "future-past-limit"],
)
def test_an_action_queued_too_long_is_parked_not_written(mirror, monkeypatch, clock, age, status):
    queued = _queued_event(1, "Dinner", 30)
    _queue(mirror, queued)
    mirror.execute("UPDATE action_extraction_batches SET updated_unix = ?", (_NOW,))
    mirror.execute("UPDATE action_log SET updated_unix = ?", (_NOW,))
    mirror.commit()
    clock.now = _NOW + age
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0

    row = _row(mirror, queued)
    assert row["status"] == status
    assert written == (["Dinner"] if status == "created" else [])
    if status == "needs_review":
        assert row["review_reason"] == "queued for more than 7 days; it was never written"


@pytest.mark.parametrize(
    ("offset_days", "status"),
    [(-1, "needs_review"), (0, "created")],
    ids=["yesterday", "today"],
)
def test_an_action_whose_date_passed_is_parked_not_written(
    mirror, monkeypatch, offset_days, status
):
    queued = _queued_event(1, "Dinner", offset_days)
    _queue(mirror, queued)
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0

    row = _row(mirror, queued)
    assert row["status"] == status
    assert written == (["Dinner"] if status == "created" else [])
    if status == "needs_review":
        assert "its date passed while it was queued" in row["review_reason"]


def test_parked_reason_says_when_an_attempt_may_have_been_written(mirror, monkeypatch):
    queued = _queued_event(1, "Dinner", -1)
    _queue(mirror, queued)
    action_scanner._mark_action_attempting(mirror, action_scanner._action_fingerprint(queued))
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0

    assert written == []
    assert "an earlier attempt may have written it" in _row(mirror, queued)["review_reason"]


def test_a_row_older_than_its_snapshot_counts_from_the_row(mirror, monkeypatch):
    """An upgrade gave existing rows a snapshot stamped with the upgrade time."""
    queued = _queued_event(1, "Dinner", 30)
    _queue(mirror, queued)
    mirror.execute("UPDATE action_log SET updated_unix = ?", (_NOW - 90 * _DAY,))
    mirror.commit()
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0

    assert written == []
    assert _row(mirror, queued)["status"] == "needs_review"


def test_a_queued_row_without_a_snapshot_is_parked(mirror, monkeypatch):
    queued = _queued_event(1, "Dinner")
    _queue(mirror, queued)
    mirror.execute("DELETE FROM action_extraction_batches")
    mirror.commit()
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0

    assert written == []
    row = _row(mirror, queued)
    assert row["status"] == "needs_review"
    assert "no record of when it was queued" in row["review_reason"]


@pytest.mark.parametrize(
    ("offset_days", "status"),
    [(-1, "needs_review"), (0, "created")],
    ids=["yesterday", "today"],
)
def test_a_new_action_whose_date_passed_is_parked_not_written(
    mirror, monkeypatch, offset_days, status
):
    """A scan that is days behind finds plans that are already over."""
    _message(mirror, 1, "Dinner tomorrow at 7?")
    _provider(monkeypatch, {1: [_event("Dinner", offset_days)]})
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0

    row = mirror.execute("SELECT status, review_reason FROM action_log").fetchone()
    assert row["status"] == status
    assert written == (["Dinner"] if status == "created" else [])
    if status == "needs_review":
        assert row["review_reason"] == (
            "its date had passed before the scan reached it; it was never written"
        )
    assert action_scanner.load_state()["last_rowid"] == 1


def test_a_past_action_does_not_stop_the_others_from_the_same_message(mirror, monkeypatch):
    _message(mirror, 1, "Dinner tomorrow, brunch next week")
    _provider(monkeypatch, {1: [_event("Dinner", -2), _event("Brunch", 5)]})
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0
    assert written == ["Brunch"]


def test_a_past_repeat_of_a_written_action_is_dismissed_not_parked(mirror, monkeypatch, clock):
    """Nobody has to review a repeat of something that was written in time."""
    _message(mirror, 1, "Dinner on Saturday at 7?")
    _provider(monkeypatch, {1: [_event("Dinner", 3)]})
    written = _writes(monkeypatch)
    assert action_scanner.main() == 0

    _message(mirror, 2, "Dinner on Saturday at 7, see you there")
    _provider(monkeypatch, {2: [_event("Dinner", 3)]})
    clock.now = _NOW + 5 * _DAY
    assert action_scanner.main() == 0

    assert written == ["Dinner"]
    statuses = [row[0] for row in mirror.execute("SELECT status FROM action_log ORDER BY rowid")]
    assert statuses == ["created", "dismissed"]


def test_dry_run_says_a_past_action_would_be_parked(mirror, monkeypatch, capsys):
    _message(mirror, 1, "Dinner tomorrow at 7?")
    _provider(monkeypatch, {1: [_event("Dinner", -1)]})
    written = _writes(monkeypatch)
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--dry-run"])

    assert action_scanner.main() == 0

    out = capsys.readouterr().out
    assert "[DRY RUN] Would park for review" in out
    assert "its date had passed before the scan reached it" in out
    assert "Would create 0/1 items." in out
    assert written == []
    assert mirror.execute("SELECT COUNT(*) FROM action_log").fetchone()[0] == 0


def test_one_stuck_action_does_not_stop_the_others(mirror, monkeypatch, clock):
    actions = {
        title: _queued_event(rowid, title, rowid + 1)
        for rowid, title in enumerate(["Unreadable", "Broken", "Stuck", "Fine"], start=1)
    }
    for action in actions.values():
        clock.now += 1
        _queue(mirror, action)
    _message(mirror, 5, "Book club next week")
    _provider(monkeypatch, {5: [_event("Book club", 9)]})
    load_record = action_ledger._load_action_record
    unreadable = action_scanner._action_fingerprint(actions["Unreadable"])
    written: list[str] = []

    def _load(conn, key):
        if key == unreadable:
            raise RuntimeError("synthetic failure")
        return load_record(conn, key)

    def _process(action, **_kwargs):
        if action.title == "Broken":
            raise RuntimeError("synthetic failure")
        written.append(action.title)
        return action.title != "Stuck"

    monkeypatch.setattr(action_scanner, "_load_action_record", _load)
    monkeypatch.setattr(action_scanner, "process_action", _process)

    assert action_scanner.main() == 1

    assert written == ["Stuck", "Fine", "Book club"]
    assert _row(mirror, actions["Fine"])["status"] == "created"
    assert _row(mirror, actions["Unreadable"])["status"] == "reserved"
    assert action_scanner.load_state()["last_rowid"] == 5


def test_more_stuck_actions_than_one_run_retries_cannot_starve_a_new_one(
    mirror, monkeypatch, clock
):
    monkeypatch.setattr(action_scanner, "_QUEUED_ACTIONS_PER_RUN", 2)
    stuck = [_queued_event(rowid, f"Stuck {rowid}", rowid) for rowid in (1, 2, 3)]
    fine = _queued_event(4, "Fine", 9)
    _queue(mirror, *stuck, fine)
    failing = frozenset(action.title for action in stuck)

    attempts: list[int] = []
    for _ in range(2):
        clock.now += 900
        written = _writes(monkeypatch, failing=failing)
        assert action_scanner.main() == 1
        attempts.append(len(written))

    assert attempts == [2, 2]
    assert _row(mirror, fine)["status"] == "created"


def test_a_queued_action_whose_message_was_edited_is_not_written(mirror, monkeypatch):
    queued = _queued_event(1, "Dinner")
    _queue(mirror, queued)
    _message(mirror, 1, "Dinner is off", date_edited=80)
    client = _provider(monkeypatch, {1: []})
    written = _writes(monkeypatch)

    action_scanner.main()
    assert action_scanner.main() == 0

    assert written == []
    assert len(client.responses.calls) == 1
    assert _row(mirror, queued)["status"] == "superseded"


def test_a_queued_reminder_waits_for_reminders_and_holds_nothing_up(mirror, monkeypatch):
    queued = make_action(
        type="reminder",
        title="Bring wine",
        date=None,
        time=None,
        source_rowids=[1],
        source_revision=0,
    )
    _queue(mirror, queued)
    _message(mirror, 2, "Dinner on Friday at 7?")
    _provider(monkeypatch, {2: [_event("Dinner")]})
    written = _writes(monkeypatch)
    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: False)

    assert action_scanner.main() == 1
    assert written == ["Dinner"]
    assert _row(mirror, queued)["status"] == "reserved"
    assert action_scanner.load_state()["last_rowid"] == 2

    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: True)
    assert action_scanner.main() == 0
    assert written == ["Dinner", "Bring wine"]


def test_a_queued_repeat_of_a_written_action_is_dismissed(mirror, monkeypatch):
    first = _queued_event(1, "Dinner at Example Cafe")
    _queue(mirror, first)
    action_scanner._mark_action_created(
        mirror, action_scanner._action_fingerprint(first), "imsg-first"
    )
    repeat = _queued_event(2, "Dinner at Example Cafe")
    _queue(mirror, repeat)
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0

    assert written == []
    assert _row(mirror, repeat)["status"] == "dismissed"


def test_a_stored_item_that_no_longer_validates_is_parked_alone(mirror, monkeypatch):
    invalid = _queued_event(1, "Dinner")
    fine = _queued_event(2, "Book club", 5)
    _queue(mirror, invalid, fine)
    mirror.execute(
        "UPDATE action_log SET payload_json = json_set(payload_json, '$.title', 7) "
        "WHERE trigger_rowid = 1"
    )
    mirror.commit()
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0

    assert written == ["Book club"]
    row = _row(mirror, invalid)
    assert row["status"] == "needs_review"
    assert "no longer valid" in row["review_reason"]


def test_oversized_stored_item_is_parked_alone(mirror, monkeypatch):
    oversized = _queued_event(1, "Dinner")
    _queue(mirror, oversized)
    mirror.execute(
        "UPDATE action_log SET payload_json = payload_json || ?",
        (" " * action_ledger._MAX_PERSISTED_ACTION_JSON_CHARS,),
    )
    mirror.commit()
    written = _writes(monkeypatch)

    assert action_scanner.main() == 0
    assert written == []
    assert _row(mirror, oversized)["status"] == "needs_review"


def test_an_edit_of_an_unwritten_action_delivers_the_new_version_once(mirror, monkeypatch):
    """Also on the first runs, before edits are scanned through their own cursor."""
    action_scanner.STATE_FILE.unlink()
    _message(mirror, 1, "Remind me to bring wine")
    _provider(monkeypatch, {1: [{"title": "Bring wine"}]})
    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: False)
    written = _writes(monkeypatch)
    assert action_scanner.main() == 1

    _message(mirror, 1, "Remind me to bring red wine", date_edited=80)
    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: True)
    _provider(monkeypatch, {1: [{"title": "Bring red wine"}]})
    codes = [action_scanner.main() for _ in range(3)]

    assert written == ["Bring red wine"]
    assert codes[-1] == 0


def test_an_edit_back_to_the_same_item_is_written_again(mirror, monkeypatch):
    """The retired row has the same identity, so it must not stand in for the new one."""
    _message(mirror, 1, "Remind me to bring wine")
    _provider(monkeypatch, {1: [{"title": "Bring wine"}]})
    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: False)
    written = _writes(monkeypatch)
    assert action_scanner.main() == 1

    mirror.execute("UPDATE action_log SET status = 'superseded', payload_json = NULL")
    mirror.commit()
    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: True)
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live", "--lookback", "1"])

    assert action_scanner.main() == 0
    assert written == ["Bring wine"]


def test_lookback_answers_only_messages_that_have_no_frozen_answer(mirror, monkeypatch):
    _message(mirror, 1, "Dinner on Friday at 7?")
    _provider(monkeypatch, {1: [_event("Dinner")]})
    written = _writes(monkeypatch)
    assert action_scanner.main() == 0

    _message(mirror, 2, "Book club next week")
    client = _provider(monkeypatch, {2: [_event("Book club", 5)]})
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live", "--lookback", "1"])

    assert action_scanner.main() == 0
    assert len(client.responses.calls) == 1
    assert written == ["Dinner", "Book club"]


def test_an_edit_after_a_write_goes_to_review_even_through_lookback(mirror, monkeypatch):
    from openai import OpenAIError

    _message(mirror, 1, "Dinner on Friday at 7")
    _provider(monkeypatch, {1: [_event("Dinner")]})
    written = _writes(monkeypatch)
    assert action_scanner.main() == 0

    _message(mirror, 1, "Dinner on Saturday at 7", date_edited=80)
    action_scanner.openai_client.close_clients()
    monkeypatch.setattr("openai.OpenAI", lambda **_: make_fake_openai([OpenAIError("down")]))
    assert action_scanner.main() == 1

    _provider(monkeypatch, {1: [_event("Dinner", 4)]})
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live", "--lookback", "1"])
    assert action_scanner.main() == 0

    assert written == ["Dinner"]
    statuses = [row["status"] for row in mirror.execute("SELECT status FROM action_log")]
    assert sorted(statuses) == ["created", "needs_review"]


def test_an_unreadable_ledger_after_delivery_holds_the_watermark_and_fails(mirror, monkeypatch):
    """Whether every answer was frozen is then unknown, so the run must say so."""
    _message(mirror, 1, "Dinner on Friday at 7?")
    _provider(monkeypatch, {1: [_event("Dinner")]})
    written = _writes(monkeypatch)
    real, calls = action_scanner._frozen_triggers, []

    def _fails_second_time(*args):
        calls.append(args)
        if len(calls) > 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real(*args)

    monkeypatch.setattr(action_scanner, "_frozen_triggers", _fails_second_time)

    assert action_scanner.main() == 1
    assert written == ["Dinner"]
    assert action_scanner.load_state()["last_rowid"] == 0


def test_an_unconfirmed_calendar_write_is_listed_and_can_be_resolved(mirror, monkeypatch, capsys):
    """A retry that can never succeed would otherwise fail every run, out of sight."""
    stuck = _queued_event(1, "Dinner")
    waiting = _queued_event(2, "Book club", 5)
    _queue(mirror, stuck, waiting)
    key = action_scanner._action_fingerprint(stuck)
    action_scanner._mark_action_attempting(mirror, key)

    assert action_scanner._list_action_reviews(limit=25, offset=0) == 0
    listing = capsys.readouterr().out
    assert key in listing
    assert "write not confirmed yet; retried by live runs" in listing
    assert action_scanner._action_fingerprint(waiting) not in listing

    assert action_scanner._resolve_action_review(key, "dismissed") == 0
    written = _writes(monkeypatch)
    assert action_scanner.main() == 0
    assert written == ["Book club"]
