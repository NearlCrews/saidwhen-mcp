"""Calendar origin metadata carries the trigger handle, not the display name.

These tests go through the live shape: mirror rows with a resolved contact
``fetch_new_messages`` -> ``extract_actions`` (mocked provider) ->
``create_calendar_event`` (mocked Calendar service).
"""

from __future__ import annotations

import json

import pytest

from saidwhen import config
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import bursts, db
from tests._helpers import (
    ACTION_TS,
    action_payload,
    capture_reminder_command,
    enable_fake_extraction,
    fake_calendar_service,
    make_action,
    mirror_message,
    new_messages,
    reminder_script_fields,
)

_HANDLE = "+15550001111"
_NAME = "Casey Example"


@pytest.fixture
def resolved_mirror(mirror):
    db.upsert_chat(mirror, 1, "chat-1", "", _HANDLE)
    db.upsert_contact(mirror, _HANDLE, _NAME)
    db.upsert_messages(
        mirror,
        [
            mirror_message(
                10,
                "Dinner at Example Pizza on Wednesday at 7?",
                date_unix=ACTION_TS,
                sender_handle=_HANDLE,
            )
        ],
    )
    mirror.commit()
    return mirror


def _provider_response() -> str:
    return json.dumps(
        {
            "items": [
                action_payload(
                    type="calendar_event",
                    trigger_rowid=10,
                    title="Dinner at Example Pizza",
                    description="Meet by the front entrance.",
                    date="2026-08-05",
                    time="19:00",
                    sender="whatever the model says",
                )
            ]
        }
    )


def _extract_live_shape(monkeypatch) -> action_scanner.Action:
    enable_fake_extraction(monkeypatch, _provider_response())
    messages = new_messages(0, 0)
    assert [m["sender"] for m in messages] == [_NAME]
    assert [m["sender_handle"] for m in messages] == [_HANDLE]
    actions = action_scanner.extract_actions(
        bursts.group_into_bursts(messages, gap_min=bursts.DEFAULT_GAP_MIN)
    )
    assert len(actions) == 1
    return actions[0]


def test_extracted_action_carries_display_name_and_trigger_handle(resolved_mirror, monkeypatch):
    action = _extract_live_shape(monkeypatch)

    assert action.sender == _NAME
    assert action.sender_handle == _HANDLE


def test_live_shape_calendar_event_stores_handle_and_named_source(resolved_mirror, monkeypatch):
    monkeypatch.setattr(config, "CALENDAR_ID", "primary")
    action = _extract_live_shape(monkeypatch)
    captured = fake_calendar_service(monkeypatch)

    assert action_scanner.create_calendar_event(action, event_id="imsg123")

    body = captured["body"]
    assert body["extendedProperties"]["private"]["imessage_sender"] == _HANDLE
    assert f"\n\nSource\n{_NAME} ({_HANDLE})\nFrom iMessage conversation on " in body["description"]
    assert body["summary"] == "Dinner at Example Pizza"


def test_unresolved_handle_renders_once_in_source(mirror, monkeypatch):
    monkeypatch.setattr(config, "CALENDAR_ID", "primary")
    captured = fake_calendar_service(monkeypatch)

    assert action_scanner.create_calendar_event(
        make_action(sender=_HANDLE, sender_handle=_HANDLE), event_id="imsg123"
    )

    body = captured["body"]
    assert body["extendedProperties"]["private"]["imessage_sender"] == _HANDLE
    assert body["description"].endswith(f"\n\nSource\n{_HANDLE}")


def test_payload_round_trips_sender_handle_and_tolerates_old_payloads():
    action = make_action(sender=_NAME, sender_handle=_HANDLE, source_rowids=[10])
    key = action_scanner._action_fingerprint(action)
    payload = action_scanner._serialize_action_payload(action)
    assert json.loads(payload)["sender_handle"] == _HANDLE

    restored = action_scanner._deserialize_action_payload(payload, expected_candidate_key=key)
    assert restored.sender == _NAME
    assert restored.sender_handle == _HANDLE

    legacy = json.loads(payload)
    del legacy["sender_handle"]
    older = action_scanner._deserialize_action_payload(
        json.dumps(legacy), expected_candidate_key=key
    )
    assert older.sender == _NAME
    assert older.sender_handle == ""


def test_legacy_payload_without_handle_still_resolves_name_from_mirror(mirror, monkeypatch):
    """Pre-handle ledger rows carry the handle in ``sender``; keep resolving it."""
    monkeypatch.setattr(config, "CALENDAR_ID", "primary")
    db.upsert_contact(mirror, _HANDLE, _NAME)
    mirror.commit()
    captured = fake_calendar_service(monkeypatch)

    assert action_scanner.create_calendar_event(make_action(sender=_HANDLE), event_id="imsg123")

    body = captured["body"]
    assert body["extendedProperties"]["private"]["imessage_sender"] == _HANDLE
    assert body["description"].endswith(f"\n\nSource\n{_NAME} ({_HANDLE})")


def test_live_shape_reminder_names_the_person_and_keeps_the_handle(mirror, monkeypatch):
    """Extracted actions carry the name in ``sender``; the notes must keep the handle."""
    captured = capture_reminder_command(monkeypatch)

    assert action_scanner.create_reminder(
        make_action(
            type="reminder",
            title="Call back",
            sender=_NAME,
            sender_handle=_HANDLE,
            date=None,
            time=None,
        )
    )

    reminder = reminder_script_fields(captured)
    assert reminder["title"] == f"[imsg from {_NAME}] Call back"
    assert reminder["notes"].endswith(f"(From: {_HANDLE})")
    assert _NAME not in reminder["notes"]


def test_legacy_reminder_without_handle_still_resolves_name_from_mirror(mirror, monkeypatch):
    db.upsert_contact(mirror, _HANDLE, _NAME)
    mirror.commit()
    captured = capture_reminder_command(monkeypatch)

    assert action_scanner.create_reminder(
        make_action(type="reminder", title="Call back", sender=_HANDLE, date=None, time=None)
    )

    reminder = reminder_script_fields(captured)
    assert reminder["title"] == f"[imsg from {_NAME}] Call back"
    assert reminder["notes"].endswith(f"(From: {_HANDLE})")


def test_model_cannot_choose_sender_handle(resolved_mirror, monkeypatch):
    forged = json.loads(_provider_response())
    forged["items"][0]["sender_handle"] = "+15559998877"
    enable_fake_extraction(monkeypatch, json.dumps(forged))
    messages = new_messages(0, 0)
    actions = action_scanner.extract_actions(
        bursts.group_into_bursts(messages, gap_min=bursts.DEFAULT_GAP_MIN)
    )

    assert [a.sender_handle for a in actions] == [_HANDLE]


def test_backfill_resolves_direct_chat_from_handle(mirror):
    db.upsert_contact(mirror, _HANDLE, _NAME)
    db.upsert_chat(mirror, 1, "chat-1", "Direct", _HANDLE)
    db.upsert_chat(mirror, 2, "chat-2", "Group", f"{_HANDLE},+15559999999")
    mirror.commit()

    assert action_scanner._find_chat_for_contact(_HANDLE) == (1, "Direct")


def test_backfill_handle_lookup_refuses_ambiguous_direct_chats(mirror):
    db.upsert_chat(mirror, 1, "chat-1", "", _HANDLE)
    db.upsert_chat(mirror, 2, "chat-2", "", _HANDLE)
    mirror.commit()

    assert action_scanner._find_chat_for_contact(_HANDLE) == (None, None)


def test_backfill_handle_lookup_falls_back_to_name_resolution(mirror):
    db.upsert_contact(mirror, _HANDLE, _NAME)
    db.upsert_chat(mirror, 1, "chat-1", "Direct", _HANDLE)
    mirror.commit()

    assert action_scanner._find_chat_for_contact(_NAME) == (1, "Direct")
    assert action_scanner._find_chat_for_contact("+15550009999") == (None, None)
