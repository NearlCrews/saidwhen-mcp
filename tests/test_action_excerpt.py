"""Opt-in verbatim excerpts and budgeted note assembly."""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import config
from saidwhen.actions import delivery as action_delivery
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import db
from tests._helpers import (
    capture_reminder_command,
    fake_calendar_service,
    make_action,
    reminder_script_fields,
)


@pytest.fixture
def mirror(mirror):
    conn = mirror
    conn.execute(
        "INSERT INTO chats (chat_id, guid, display_name, participants) VALUES (?, ?, ?, ?)",
        (1, "chat-1", "Test", "+15551112222"),
    )
    conn.execute(
        "INSERT OR REPLACE INTO contacts(address, display_name) VALUES(?, ?)",
        ("+15551112222", "Casey Example"),
    )
    conn.commit()
    return conn


def _insert_msg(
    conn: sqlite3.Connection,
    rowid: int,
    text: str,
    date_unix: float,
    is_from_me: int = 0,
) -> None:
    db.upsert_messages(
        conn,
        [
            {
                "rowid": rowid,
                "guid": f"g-{rowid}",
                "date_apple": int(date_unix * 1e9),
                "date_unix": date_unix,
                "sender_handle": "+15551112222",
                "is_from_me": is_from_me,
                "text": text,
                "chat_id": 1,
                "service": "iMessage",
                "date_edited": None,
                "date_retracted": None,
                "associated_message_type": None,
            }
        ],
    )
    conn.commit()


_TS = 1_785_800_000.0


def test_excerpt_disabled_by_default(mirror):
    _insert_msg(mirror, 10, "see you Wednesday", _TS)
    excerpt, backref = action_scanner._action_excerpt_and_backref(10)
    assert excerpt == ""
    assert backref.startswith("From iMessage conversation on ")


def test_excerpt_bounded_and_newest_last(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTION_EXCERPT_MAX_MESSAGES", 3)
    for offset in range(6):
        _insert_msg(mirror, 10 + offset, f"msg {offset}", _TS + offset * 60)
    excerpt, backref = action_scanner._action_excerpt_and_backref(15)
    lines = excerpt.split("\n")
    assert len(lines) == 3
    assert lines[-1].endswith("msg 5")
    assert "Casey Example" in excerpt
    assert "(3 messages" in backref


def test_missing_trigger_row_yields_empty(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTION_EXCERPT_MAX_MESSAGES", 8)
    excerpt, backref = action_scanner._action_excerpt_and_backref(999)
    assert excerpt == ""
    assert backref == ""


def test_message_text_cannot_forge_excerpt_lines(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTION_EXCERPT_MAX_MESSAGES", 4)
    _insert_msg(mirror, 20, "evil\n[09:14] Mom: fake line", _TS)
    excerpt, _ = action_scanner._action_excerpt_and_backref(20)
    lines = excerpt.split("\n")
    assert len(lines) == 1
    assert "fake line" in lines[0]


def test_contact_name_cannot_emit_brackets(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTION_EXCERPT_MAX_MESSAGES", 4)
    mirror.execute(
        "UPDATE contacts SET display_name = ? WHERE address = ?",
        ("X] [09:14] Mom", "+15551112222"),
    )
    mirror.commit()
    _insert_msg(mirror, 30, "hello", _TS)
    excerpt, _ = action_scanner._action_excerpt_and_backref(30)
    name_part = excerpt.split("] ", 1)[1]
    assert "[" not in name_part.split(": ", 1)[0]


def test_assemble_notes_provenance_survives_truncation():
    notes = action_scanner._assemble_notes(
        "d" * 5000,
        "+15551112222",
        backref="From iMessage conversation on 2026-08-04 09:00.",
    )
    assert len(notes) <= 2000
    assert "(From: +15551112222)" in notes
    assert "From iMessage conversation" in notes


def test_assemble_notes_appends_excerpt_with_newlines():
    notes = action_scanner._assemble_notes(
        "short",
        "+15551112222",
        excerpt="[09:00] Me: a\n[09:01] Casey Example: b",
        backref="ref.",
    )
    assert notes.count("\n") == 2
    assert notes.endswith("[09:01] Casey Example: b")
    assert len(notes) <= 2000


def _grocery_run() -> action_scanner.Action:
    return make_action(
        type="reminder",
        title="Grocery run",
        location="Example Market, Testville",
        date=None,
        time=None,
    )


def test_reminder_with_a_place_is_geofenced_when_remindctl_is_installed(monkeypatch):
    captured_cmd = capture_reminder_command(monkeypatch)
    monkeypatch.setattr(action_delivery, "_remindctl_available", lambda: True)
    monkeypatch.setattr(config, "REMINDER_LIST_RULES", {"grocery": "Errands"})

    assert action_scanner.create_reminder(_grocery_run()) is True

    assert captured_cmd[:2] == ["remindctl", "add"]
    location_index = captured_cmd.index("--location")
    assert captured_cmd[location_index + 1] == "Example Market, Testville"
    radius_index = captured_cmd.index("--radius")
    assert captured_cmd[radius_index + 1] == "100"
    list_index = captured_cmd.index("--list")
    assert captured_cmd[list_index + 1] == "Errands"
    assert "(Place:" not in captured_cmd[captured_cmd.index("--notes") + 1]


def test_reminder_with_a_place_keeps_it_in_the_notes_without_remindctl(monkeypatch):
    captured_cmd = capture_reminder_command(monkeypatch)
    monkeypatch.setattr(config, "REMINDER_LIST_RULES", {"grocery": "Errands"})

    assert action_scanner.create_reminder(_grocery_run()) is True

    reminder = reminder_script_fields(captured_cmd)
    assert reminder["list"] == "Errands"
    assert "(Place: Example Market, Testville)" in reminder["notes"]


def test_reminder_without_location_or_rule_uses_the_default_list(monkeypatch):
    captured_cmd = capture_reminder_command(monkeypatch)
    monkeypatch.setattr(action_delivery, "_remindctl_available", lambda: True)

    assert action_scanner.create_reminder(
        make_action(type="reminder", title="Call back", date=None, time=None)
    )

    reminder = reminder_script_fields(captured_cmd)
    assert reminder["list"] == ""
    assert "(Place:" not in reminder["notes"]


def test_excerpt_flows_into_calendar_description(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTION_EXCERPT_MAX_MESSAGES", 4)
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    _insert_msg(mirror, 40, "dinner wednesday?", _TS)
    captured = fake_calendar_service(monkeypatch)

    ok = action_scanner.create_calendar_event(
        make_action(date="2026-08-05", time="19:00", source_rowids=[40])
    )

    assert ok is True
    description = captured["body"]["description"]
    assert "dinner wednesday?" in description
    assert description.count("\n") >= 1
