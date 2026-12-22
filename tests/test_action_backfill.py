"""Fail-closed Calendar backfill matching."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from saidwhen import config
from saidwhen.actions import plan_changes as action_plan_changes
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import bursts, db
from tests._helpers import failing_calendar_service
from tests._provider_contacts import add_alias


def _calendar_action(
    *,
    date: str,
    time: str | None = None,
    title: str = "Event",
) -> action_scanner.Action:
    return action_scanner.Action(
        type="calendar_event",
        title=title,
        description="Updated context",
        sender="Contact",
        confidence=0.9,
        date=date,
        time=time,
        source_rowids=[1],
    )


def _setup_backfill(monkeypatch, event: dict, actions: list[action_scanner.Action]):
    monkeypatch.setattr(action_plan_changes, "_get_calendar_event", lambda _: event)
    monkeypatch.setattr(
        action_plan_changes,
        "_find_chat_for_contact",
        lambda _: (1, "Contact"),
    )
    monkeypatch.setattr(
        action_plan_changes,
        "_fetch_messages_around",
        lambda *_args, **_kwargs: [{"rowid": 1}],
    )
    monkeypatch.setattr(
        bursts,
        "group_into_bursts",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(action_plan_changes, "extract_actions", lambda _: actions)


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        ("[imsg from Contact] Arbitrary generated title", "Contact"),
        ("[cancelled?] [imsg from Contact] Arbitrary generated title", "Contact"),
        ("[imsg] Event with Legacy Contact", "Legacy Contact"),
        ("Event with Legacy Contact", "Legacy Contact"),
        ("Unrelated event", None),
    ],
)
def test_parse_event_summary_contact_supports_current_and_legacy_titles(
    summary,
    expected,
):
    assert action_scanner._parse_event_summary_contact(summary) == expected


@pytest.mark.parametrize(
    ("extended", "expected"),
    [
        ({"private": {"imessage_search": "1", "imessage_sender": "+15550001111"}}, "+15550001111"),
        ({"private": {"imessage_search": "1", "imessage_sender": "bad\nsender"}}, None),
        ({"private": {"imessage_search": "1", "imessage_sender": "x" * 81}}, None),
        ({"private": {"imessage_search": "1"}}, None),
        ({"private": {"imessage_search": "2", "imessage_sender": "Casey"}}, None),
        ({"private": []}, None),
        ([], None),
        (None, None),
    ],
)
def test_clean_title_contact_requires_valid_origin_metadata(extended, expected):
    assert (
        action_scanner._calendar_source_contact(
            {"summary": "Dinner", "extendedProperties": extended}
        )
        == expected
    )


def test_clean_title_backfill_uses_source_metadata_and_structured_notes(monkeypatch):
    event = {
        "id": "imsg123",
        "summary": "Dinner",
        "description": "Old",
        "start": {"date": "2026-08-01"},
        "created": "2026-07-30T12:00:00Z",
        "extendedProperties": {
            "private": {"imessage_search": "1", "imessage_sender": "+15550001111"}
        },
    }
    _setup_backfill(monkeypatch, event, [_calendar_action(date="2026-08-01")])
    contacts = []
    monkeypatch.setattr(
        action_plan_changes,
        "_find_chat_for_contact",
        lambda contact: contacts.append(contact) or (1, "Contact"),
    )
    captured = {}
    monkeypatch.setattr(
        action_plan_changes,
        "_patch_event_description",
        lambda event_id, description: (
            captured.update(event_id=event_id, description=description) or True
        ),
    )

    assert action_scanner.backfill_event("imsg123") == 0
    assert contacts == ["+15550001111"]
    assert "\n\nDetails\nUpdated context\n\nSource\nContact" in captured["description"]


def test_all_day_backfill_uses_local_aware_datetime(monkeypatch, capsys):
    event = {
        "summary": "Event with Sensitive Person",
        "description": "Old",
        "start": {"date": "2026-08-01"},
        "created": "2026-07-30T12:00:00Z",
    }
    _setup_backfill(
        monkeypatch,
        event,
        [_calendar_action(date="2026-08-01")],
    )
    captured = {}
    monkeypatch.setattr(action_scanner.config, "SHOW_MESSAGE_CONTENT", False)
    monkeypatch.setattr(
        action_plan_changes,
        "_patch_event_description",
        lambda event_id, description: (
            captured.update(
                event_id=event_id,
                description=description,
            )
            or True
        ),
    )

    assert action_scanner.backfill_event("event-id") == 0
    assert captured["event_id"] == "event-id"
    output = capsys.readouterr()
    combined = output.out + output.err
    assert "Sensitive Person" not in combined
    assert "event-id" not in combined
    assert "2026-08-01" not in combined


@pytest.mark.parametrize(
    "actions",
    [
        [_calendar_action(date="2026-08-02")],
        [
            _calendar_action(date="2026-08-01", title="One"),
            _calendar_action(date="2026-08-01", title="Two"),
        ],
        [_calendar_action(date="2026-08-01", time="09:00")],
    ],
)
def test_backfill_never_falls_back_to_unmatched_or_ambiguous_action(
    monkeypatch,
    actions,
):
    event = {
        "summary": "Event with Contact",
        "description": "Old",
        "start": {"date": "2026-08-01"},
        "created": "2026-07-30T12:00:00Z",
    }
    _setup_backfill(monkeypatch, event, actions)
    monkeypatch.setattr(
        action_plan_changes,
        "_patch_event_description",
        lambda *_: pytest.fail("unmatched event must not be patched"),
    )

    assert action_scanner.backfill_event("event-id") == 8


def test_timed_backfill_normalizes_offset_to_configured_timezone():
    event_start = action_scanner._parse_local_datetime("2026-08-01T14:00:00Z")
    actions = [_calendar_action(date="2026-08-01", time="10:00")]

    assert (
        action_scanner._matching_actions_for_event(
            actions,
            event_start=event_start,
            event_all_day=False,
        )
        == actions
    )


def test_backfill_calendar_api_calls_never_start_interactive_oauth(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "x@example.com")
    captured: dict[str, object] = {"interactive": [], "patch": None}
    event = {
        "id": "event-id",
        "summary": "Event",
        "start": {"date": "2026-08-01"},
    }

    class _Operation:
        def __init__(self, result):
            self.result = result

        def execute(self):
            return self.result

    class _Events:
        def get(self, *, calendarId, eventId):
            assert calendarId == "x@example.com"
            assert eventId == "event-id"
            return _Operation(event)

        def patch(self, *, calendarId, eventId, body):
            captured["patch"] = (calendarId, eventId, body)
            return _Operation({})

    class _Service:
        def events(self):
            return _Events()

    def _get_calendar_service(*, interactive: bool = True):
        interactive_values = captured["interactive"]
        assert isinstance(interactive_values, list)
        interactive_values.append(interactive)
        return _Service()

    monkeypatch.setattr(
        action_scanner.google_api,
        "get_calendar_service",
        _get_calendar_service,
    )

    assert action_scanner._get_calendar_event("event-id") == event
    assert action_scanner._patch_event_description("event-id", "updated")
    assert captured["interactive"] == [False, False]
    assert captured["patch"] == (
        "x@example.com",
        "event-id",
        {"description": "updated"},
    )


def _add_contact(
    mirror,
    *,
    address: str,
    name: str,
) -> None:
    db.upsert_contact(mirror, address, name)


def _add_chat(
    mirror,
    *,
    chat_id: int,
    participants: str,
    name: str = "",
) -> None:
    db.upsert_chat(
        mirror,
        chat_id,
        f"chat-{chat_id}",
        name,
        participants,
    )


def test_backfill_contact_name_must_resolve_to_one_identity(mirror):
    _add_contact(mirror, address="+15550000001", name="Duplicate Name")
    _add_contact(mirror, address="+15550000002", name="Duplicate Name")
    _add_chat(mirror, chat_id=1, participants="+15550000001")
    mirror.commit()

    assert action_scanner._find_chat_for_contact("Duplicate Name") == (
        None,
        None,
    )


def test_backfill_refuses_multiple_direct_chats_for_identity(mirror):
    address = "+15550000003"
    _add_contact(mirror, address=address, name="One Person")
    _add_chat(mirror, chat_id=1, participants=address)
    _add_chat(mirror, chat_id=2, participants=address)
    mirror.commit()

    assert action_scanner._find_chat_for_contact("One Person") == (None, None)


def test_backfill_needs_the_whole_current_name(mirror):
    address = "+15550000014"
    _add_contact(mirror, address=address, name="José Example")
    _add_chat(mirror, chat_id=1, participants=address, name="Direct")
    add_alias(mirror, address, "Former Example", person_key="apple:icloud:1", current=False)
    mirror.commit()

    assert action_scanner._find_chat_for_contact("Jose Example") == (1, "Direct")
    # One word of the name, or a name the card no longer carries, is a guess.
    assert action_scanner._find_chat_for_contact("José") == (None, None)
    assert action_scanner._find_chat_for_contact("Former Example") == (None, None)


def test_backfill_never_selects_group_chat(mirror):
    address = "+15550000004"
    _add_contact(mirror, address=address, name="Group Person")
    _add_chat(
        mirror,
        chat_id=1,
        participants=f"{address},+15559999999",
        name="A Group",
    )
    mirror.commit()

    assert action_scanner._find_chat_for_contact("Group Person") == (None, None)


def test_backfill_chooses_only_direct_chat_when_group_also_exists(mirror):
    address = "+15550000005"
    _add_contact(mirror, address=address, name="Direct Person")
    _add_chat(mirror, chat_id=1, participants=address, name="Direct")
    _add_chat(
        mirror,
        chat_id=2,
        participants=f"{address},+15559999999",
        name="Group",
    )
    mirror.commit()

    assert action_scanner._find_chat_for_contact("Direct Person") == (
        1,
        "Direct",
    )


def test_backfill_uses_full_operational_identity_addresses(mirror, monkeypatch):
    _add_chat(mirror, chat_id=7, participants="direct@example.com", name="Direct")
    mirror.commit()
    monkeypatch.setattr(
        action_plan_changes.contact_store,
        "resolve_identity",
        lambda *_args, **_kwargs: {
            "status": "unique",
            "match": "exact",
            "former_name": False,
            "candidates": [
                {
                    "identity_key": "person:1",
                    "name": "Many Addresses",
                    "aliases": [],
                    "addresses": ["presentation-only@example.com"],
                    "addresses_truncated": True,
                }
            ],
        },
    )
    monkeypatch.setattr(
        action_plan_changes.contact_store,
        "addresses_for_identity",
        lambda *_args, **_kwargs: ["direct@example.com"],
    )

    assert action_scanner._find_chat_for_contact("Many Addresses") == (7, "Direct")


def test_backfill_refuses_oversized_operational_identity(mirror, monkeypatch):
    monkeypatch.setattr(
        action_plan_changes.contact_store,
        "resolve_identity",
        lambda *_args, **_kwargs: {
            "status": "unique",
            "match": "exact",
            "former_name": False,
            "candidates": [
                {
                    "identity_key": "person:1",
                    "name": "Many Addresses",
                    "aliases": [],
                    "addresses": [],
                    "addresses_truncated": True,
                }
            ],
        },
    )
    monkeypatch.setattr(
        action_plan_changes.contact_store,
        "addresses_for_identity",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("too many")),
    )

    assert action_scanner._find_chat_for_contact("Many Addresses") == (None, None)


def _insert_context_message(
    mirror,
    *,
    rowid: int,
    timestamp: float,
    chat_id: int = 1,
    **extra: object,
) -> None:
    db.upsert_messages(
        mirror,
        [
            {
                "rowid": rowid,
                "guid": f"message-{rowid}",
                "date_apple": rowid,
                "date_unix": timestamp,
                "sender_handle": "+15550000006",
                "is_from_me": 0,
                "text": f"message {rowid}",
                "chat_id": chat_id,
                "service": "iMessage",
                **extra,
            }
        ],
    )


def test_backfill_context_keeps_deterministic_nearest_messages(
    mirror,
    monkeypatch,
):
    base = 1_700_000_000.0
    _add_chat(mirror, chat_id=1, participants="+15550000006")
    for rowid, offset in enumerate((-500, -100, -10, 20, 200), start=1):
        _insert_context_message(
            mirror,
            rowid=rowid,
            timestamp=base + offset,
        )
    mirror.commit()
    monkeypatch.setattr(config, "ACTION_CONTEXT_MAX_MESSAGES", 2)

    messages = action_scanner._fetch_messages_around(
        1,
        base,
        window_min=15,
    )

    assert [message["rowid"] for message in messages] == [3, 4]
    assert messages[0]["context_truncated"] is True


def test_backfill_never_reads_tapbacks_or_unsent_messages(mirror):
    """Inbound rows here are triggers, so a reaction must not become one."""
    base = 1_700_000_000.0
    _add_chat(mirror, chat_id=1, participants="+15550000006")
    _insert_context_message(mirror, rowid=1, timestamp=base - 60)
    _insert_context_message(
        mirror,
        rowid=2,
        timestamp=base - 30,
        associated_message_guid="message-1",
        associated_message_type=2001,
    )
    _insert_context_message(mirror, rowid=3, timestamp=base, date_retracted=700_000_000_000_000_000)
    _insert_context_message(
        mirror, rowid=4, timestamp=base + 30, associated_message_guid="message-1"
    )
    mirror.commit()

    messages = action_scanner._fetch_messages_around(1, base, window_min=15)

    assert [message["rowid"] for message in messages] == [1, 4]
    assert [message["is_context"] for message in messages] == [False, False]


def test_backfill_context_db_error_is_sanitized(monkeypatch):
    class _BrokenConnection:
        def execute(self, *_args, **_kwargs):
            raise sqlite3.OperationalError("SECRET DB DETAIL")

    monkeypatch.setattr(db, "get_conn", _BrokenConnection)

    with pytest.raises(RuntimeError, match="backfill context read failed") as exc:
        action_scanner._fetch_messages_around(1, 1_700_000_000.0)

    assert "SECRET DB DETAIL" not in str(exc.value)


def test_backfill_calendar_transport_failures_are_contained(monkeypatch, capsys):
    """Offline/refresh failures map to the documented exit codes, not a crash."""
    import httplib2
    from google.auth.exceptions import RefreshError

    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "x@example.com")
    for error in (
        httplib2.ServerNotFoundError("offline: private host"),
        RefreshError("revoked: private token"),
        TimeoutError("slow: private socket"),
    ):
        captured = failing_calendar_service(monkeypatch, error)
        with pytest.raises(RuntimeError, match=type(error).__name__):
            action_scanner._get_calendar_event("event-id")
        assert action_scanner._patch_event_description("event-id", "updated") is False
        assert action_scanner.backfill_event("event-id", dry_run=True) == 2
        assert captured["interactive"] == [False, False, False]
    assert "private" not in capsys.readouterr().err


@pytest.mark.parametrize("body", [b"<html>private page</html>", b"[]", b"\xff"])
def test_backfill_contains_a_calendar_reply_that_is_no_event(monkeypatch, capsys, body):
    """The Google client hands back a body it cannot parse as it came."""
    from googleapiclient.model import JsonModel

    class _Operation:
        def execute(self):
            return JsonModel().deserialize(body)

    events = SimpleNamespace(get=lambda **_: _Operation())
    monkeypatch.setattr(config, "CALENDAR_ID", "x@example.com")
    monkeypatch.setattr(
        action_scanner.google_api,
        "get_calendar_service",
        lambda **_: SimpleNamespace(events=lambda: events),
    )

    with pytest.raises(RuntimeError, match="Calendar API get failed"):
        action_scanner._get_calendar_event("event-id")
    assert action_scanner.backfill_event("event-id") == 2
    assert "private" not in capsys.readouterr().err


def test_backfill_calendar_helpers_require_calendar_id_before_api(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "")
    captured = failing_calendar_service(monkeypatch, AssertionError("API must not be called"))

    with pytest.raises(RuntimeError, match="CALENDAR_ID not configured"):
        action_scanner._get_calendar_event("event-id")
    with pytest.raises(RuntimeError, match="CALENDAR_ID not configured"):
        action_scanner._patch_event_description("event-id", "updated")
    assert action_scanner.backfill_event("event-id", dry_run=True) == 2
    assert captured["interactive"] == []


@pytest.fixture
def santiago(monkeypatch):
    """Chile springs forward at 00:00 on 2026-09-06: that day has no local midnight."""
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(config, "TIMEZONE", "America/Santiago")
    monkeypatch.setattr(config, "TZ", ZoneInfo("America/Santiago"))


@pytest.mark.parametrize("value", ["2026-09-06", "20260906"])
def test_all_day_start_on_a_midnight_gap_day_is_the_first_real_instant(santiago, value):
    parsed = action_scanner._parse_local_datetime(value)

    assert parsed.isoformat() == "2026-09-06T01:00:00-03:00"


def test_timed_start_in_a_gap_is_still_rejected(santiago):
    with pytest.raises(ValueError, match="not a real local time"):
        action_scanner._parse_local_datetime("2026-09-06T00:30:00")
    assert (
        action_scanner._parse_local_datetime("2026-09-06T00:30:00-04:00").isoformat()
        == "2026-09-06T01:30:00-03:00"
    )


def test_all_day_backfill_matches_on_a_midnight_gap_day(santiago, monkeypatch):
    event = {
        "summary": "Event with Contact",
        "description": "Old",
        "start": {"date": "2026-09-06"},
        "created": "2026-09-01T12:00:00Z",
    }
    _setup_backfill(
        monkeypatch,
        event,
        [_calendar_action(date="2026-09-06"), _calendar_action(date="2026-09-07")],
    )
    patched = []
    monkeypatch.setattr(
        action_plan_changes,
        "_patch_event_description",
        lambda event_id, _description: patched.append(event_id) or True,
    )

    assert action_scanner.backfill_event("event-id") == 0
    assert patched == ["event-id"]


# ---------------------------------------------------------------------------
# An event the ledger knows
# ---------------------------------------------------------------------------

_SENT = 1_785_800_000.0  # 2026-08-03 local


@pytest.fixture
def recorded_event(mirror, monkeypatch) -> dict:
    """An event made from message 2 of a group chat, an hour after it was sent."""
    _add_chat(mirror, chat_id=1, participants="+15550000006,+15550000007", name="A Group")
    for rowid, offset in ((1, -60), (2, 0), (3, 60)):
        _insert_context_message(mirror, rowid=rowid, timestamp=_SENT + offset)
    mirror.commit()
    action = action_scanner.Action(
        type="calendar_event",
        title="Dinner",
        sender="+15550000006",
        confidence=0.9,
        date="2026-08-05",
        time="19:00",
        source_rowids=[2],
        source_revision=0,
    )
    action_scanner._reserve_action_batches(mirror, [action], [2], trigger_revisions={2: 0})
    key = action_scanner._action_fingerprint(action)
    event_id = action_scanner._calendar_event_id(key)
    action_scanner._mark_action_created(mirror, key, event_id)
    event = {
        "id": event_id,
        "status": "confirmed",
        "summary": "Dinner",
        "description": "Old",
        "start": {"dateTime": "2026-08-05T19:00:00-04:00"},
        "created": "2026-08-04T00:33:20Z",
        "extendedProperties": {
            "private": {"imessage_search": "1", "imessage_sender": "+15550000006"}
        },
    }
    monkeypatch.setattr(action_plan_changes, "_get_calendar_event", lambda _event_id: event)
    return event


def _record_extraction(monkeypatch, actions: list[action_scanner.Action]) -> list[bursts.Burst]:
    seen: list[bursts.Burst] = []

    def _extract(burst_list):
        seen.extend(burst_list)
        return actions

    monkeypatch.setattr(action_plan_changes, "extract_actions", _extract)
    return seen


def test_backfill_reads_the_message_the_ledger_recorded(recorded_event, monkeypatch):
    """No search by contact and creation time: a group, or a late run, defeats it."""
    seen = _record_extraction(monkeypatch, [_calendar_action(date="2026-08-05", time="19:00")])
    monkeypatch.setattr(
        action_plan_changes,
        "_find_chat_for_contact",
        lambda _name: pytest.fail("a recorded event needs no chat search"),
    )
    patched = []
    monkeypatch.setattr(
        action_plan_changes,
        "_patch_event_description",
        lambda event_id, _description: patched.append(event_id) or True,
    )

    assert action_scanner.backfill_event(recorded_event["id"]) == 0

    assert patched == [recorded_event["id"]]
    assert [(m["rowid"], m["is_context"]) for burst in seen for m in burst.messages] == [
        (1, True),
        (2, False),
        (3, True),
    ]


def test_backfill_stops_when_the_recorded_message_was_unsent(mirror, recorded_event, monkeypatch):
    mirror.execute("UPDATE messages SET date_retracted = 80 WHERE rowid = 2")
    mirror.commit()
    monkeypatch.setattr(
        action_plan_changes,
        "extract_actions",
        lambda _bursts: pytest.fail("the neighbours are not what the event was made from"),
    )

    assert action_scanner.backfill_event(recorded_event["id"]) == 6


def test_backfill_refuses_a_deleted_event(recorded_event, monkeypatch):
    """Calendar answers for a deleted event, and a PATCH would touch it."""
    recorded_event["status"] = "cancelled"
    monkeypatch.setattr(
        action_plan_changes,
        "extract_actions",
        lambda _bursts: pytest.fail("a deleted event must not upload anything"),
    )
    monkeypatch.setattr(
        action_plan_changes,
        "_patch_event_description",
        lambda *_: pytest.fail("a deleted event must not be patched"),
    )

    assert action_scanner.backfill_event(recorded_event["id"]) == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["--backfill", ""],
        ["--backfill", "  "],
        ["--backfill", "", "--live"],
        ["--resolve-action", "", "--resolution", "dismissed"],
        ["--resolve-action", ""],
    ],
)
def test_an_empty_argument_is_an_error_not_a_scan(monkeypatch, argv):
    """An unset shell variable must not start a run that uploads messages."""
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(
        action_scanner, "_acquire_run_lock", lambda: pytest.fail("nothing may start")
    )
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", *argv])

    with pytest.raises(SystemExit) as raised:
        action_scanner.main()

    assert raised.value.code == 2
