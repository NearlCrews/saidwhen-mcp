"""Calendar event Event-resource shape and sanitization."""

from saidwhen.actions import scanner as action_scanner
from tests._helpers import action_payload, fake_calendar_service, make_action


def test_summer_event_uses_configured_timezone(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)
    ok = action_scanner.create_calendar_event(
        make_action(
            title="Picnic",
            description="School field trip",
            sender="Alice",
            date="2025-07-15",
            time="14:30",
        )
    )
    assert ok
    body = captured["body"]
    assert body["start"] == {
        "dateTime": "2025-07-15T14:30:00-04:00",
        "timeZone": "America/New_York",
    }
    assert body["end"]["timeZone"] == "America/New_York"


def test_winter_event_uses_configured_timezone(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)
    ok = action_scanner.create_calendar_event(
        make_action(
            title="Doctor",
            sender="Bram",
            date="2025-01-15",
            time="09:00",
        )
    )
    assert ok
    body = captured["body"]
    assert body["start"]["dateTime"] == "2025-01-15T09:00:00-05:00"
    assert body["start"]["timeZone"] == "America/New_York"


def test_no_control_chars_leak_into_body(monkeypatch):
    """Only the formatter may add structural newlines to the description."""
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)
    action_scanner.create_calendar_event(
        make_action(
            title="Din\tner\nplans",
            description="Here:\r\nline two",
            sender="Carol\rD",
            date="2025-07-15",
            time="18:00",
        )
    )
    body = captured["body"]
    assert body["summary"] == "Din ner plans"
    assert "\n\nDetails\nHere: line two\n\nSource\nCarol D" in body["description"]
    for field in ("summary", "description"):
        for ch in ("\r", "\t"):
            assert ch not in body[field], f"{field!r} contains {ch!r}"


def test_origin_is_in_notes_and_metadata(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)
    action_scanner.create_calendar_event(
        make_action(
            title="Pay rent",
            sender="Alice",
            date="2025-07-15",
            time="09:00",
        )
    )
    assert captured["body"]["summary"] == "Pay rent"
    assert captured["body"]["description"].startswith(action_scanner._UNTRUSTED_NOTE_PREFIX.strip())
    assert captured["body"]["extendedProperties"]["private"]["imessage_sender"] == "Alice"


def test_all_day_event_uses_date_field(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)
    ok = action_scanner.create_calendar_event(
        make_action(
            title="Birthday",
            sender="Mom",
            date="2025-08-20",
            time=None,
        )
    )
    assert ok
    body = captured["body"]
    assert body["start"] == {"date": "2025-08-20"}
    assert body["end"] == {"date": "2025-08-21"}


def test_default_hour_skips_spring_dst_gap(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)

    assert action_scanner.create_calendar_event(
        make_action(
            date="2026-03-08",
            time="01:30",
            end_time=None,
        )
    )

    assert captured["body"]["start"]["dateTime"] == "2026-03-08T01:30:00-05:00"
    assert captured["body"]["end"]["dateTime"] == "2026-03-08T03:30:00-04:00"


def test_default_hour_preserves_first_fall_fold_with_offset(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)

    assert action_scanner.create_calendar_event(
        make_action(
            date="2026-11-01",
            time="00:30",
            end_time=None,
        )
    )

    assert captured["body"]["start"]["dateTime"] == "2026-11-01T00:30:00-04:00"
    assert captured["body"]["end"]["dateTime"] == "2026-11-01T01:30:00-04:00"


def test_model_calendar_rejects_nonexistent_or_ambiguous_wall_times():
    gap = action_payload(
        type="calendar_event",
        date="2026-03-08",
        time="02:30",
    )
    fold = action_payload(
        type="calendar_event",
        date="2026-11-01",
        time="01:30",
    )

    assert action_scanner.Action.from_json(gap, source_rowids=[1]) is None
    assert action_scanner.Action.from_json(fold, source_rowids=[1]) is None
