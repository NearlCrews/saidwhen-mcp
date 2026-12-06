"""``action_scanner.create_calendar_event`` — error-path branches."""

from typing import get_args

import httplib2
import pytest
from google.auth.exceptions import RefreshError

from saidwhen.actions import delivery as action_delivery
from saidwhen.actions import scanner as action_scanner
from tests._helpers import failing_calendar_service, fake_calendar_service, make_action


def test_dry_run_skips_api_call_without_calendar_configuration(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "")
    captured = fake_calendar_service(monkeypatch)
    ok = action_scanner.create_calendar_event(make_action(), dry_run=True)
    assert ok is True
    assert "body" not in captured  # API wasn't called
    assert captured["interactive"] == []


def test_missing_calendar_email_returns_false(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "")
    ok = action_scanner.create_calendar_event(make_action())
    assert ok is False


def test_missing_date_returns_false(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    ok = action_scanner.create_calendar_event(make_action(date=None, time=None))
    assert ok is False


def test_invalid_date_returns_false(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    ok = action_scanner.create_calendar_event(make_action(date="not-a-date"))
    assert ok is False


def test_source_notes_use_display_name_and_keep_handle(monkeypatch):
    from saidwhen.store import db

    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    conn = db.get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO contacts(address, display_name) VALUES(?, ?)",
        ("+15550001111", "Casey Example"),
    )
    conn.commit()
    captured = fake_calendar_service(monkeypatch)

    ok = action_scanner.create_calendar_event(make_action(sender="+15550001111"))

    assert ok is True
    assert captured["body"]["summary"] == "T"
    assert "Casey Example (+15550001111)" in captured["body"]["description"]


def test_unresolved_handle_stays_in_source_notes(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)

    ok = action_scanner.create_calendar_event(make_action(sender="+15559998888"))

    assert ok is True
    assert captured["body"]["summary"] == "T"
    assert captured["body"]["description"].endswith("Source\n+15559998888")


def test_timed_event_gets_location_and_hour_lead_time(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)

    ok = action_scanner.create_calendar_event(
        make_action(date="2026-08-07", time="18:00", location="Example Pizza, Testville")
    )

    assert ok is True
    assert captured["body"]["location"] == "Example Pizza, Testville"
    assert captured["body"]["reminders"] == {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": 60}],
    }


def test_all_day_event_gets_evening_before_lead_time(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)

    ok = action_scanner.create_calendar_event(make_action(date="2026-08-07", time=None))

    assert ok is True
    assert "location" not in captured["body"]
    assert captured["body"]["reminders"]["overrides"] == [{"method": "popup", "minutes": 360}]


def test_invalid_time_is_rejected_by_action_parser():
    raw = {
        "type": "calendar_event",
        "title": "Event",
        "sender": "Alice",
        "confidence": 0.9,
        "date": "2026-05-01",
        "time": "25:99",
    }
    assert action_scanner.Action.from_json(raw) is None


def test_end_time_before_start_rolls_to_next_day(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)
    assert action_scanner.create_calendar_event(
        make_action(time="23:30", end_time="01:00"),
    )
    assert captured["interactive"] == [False]
    assert captured["body"]["end"]["dateTime"] == "2025-07-16T01:00:00-04:00"


def test_http_error_returns_false(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    fake_calendar_service(monkeypatch, raise_http_error=True)
    ok = action_scanner.create_calendar_event(make_action())
    assert ok is False


def test_late_evening_event_does_not_invert(monkeypatch):
    """``time=23:30`` with no end_time must produce end ON THE NEXT DAY."""
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = fake_calendar_service(monkeypatch)
    ok = action_scanner.create_calendar_event(
        make_action(title="Late", time="23:30"),
    )
    assert ok
    body = captured["body"]
    assert body["start"]["dateTime"] == "2025-07-15T23:30:00-04:00"
    # Must roll over to next day, not stay on 2025-07-15.
    assert body["end"]["dateTime"] == "2025-07-16T00:30:00-04:00"


def test_every_action_type_has_handler(monkeypatch):
    """If a new ``ActionType`` literal is added, ``process_action`` must
    grow a handler. Otherwise this exhaustiveness check fails — catching
    the regression at test time instead of silently dropping the action.
    """
    monkeypatch.setattr(
        action_delivery,
        "create_calendar_event",
        lambda action, dry_run=False, event_id=None: True,
    )
    monkeypatch.setattr(action_delivery, "create_reminder", lambda action, dry_run=False: True)
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")

    for action_type in get_args(action_scanner.ActionType):
        ok = action_scanner.process_action(make_action(type=action_type))
        assert ok is True, f"process_action returned False for {action_type!r}"


@pytest.mark.parametrize(
    "error",
    [
        httplib2.ServerNotFoundError("offline: private host detail"),
        RefreshError("revoked: private token detail"),
    ],
    ids=["offline", "refresh-revoked"],
)
def test_transport_failure_returns_false_without_leaking_detail(monkeypatch, capsys, error):
    """Offline DNS and mid-call refresh failures are ordinary write failures."""
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "calendar@example.com")
    captured = failing_calendar_service(monkeypatch, error)

    assert action_scanner.create_calendar_event(make_action()) is False
    assert captured["interactive"] == [False]
    err = capsys.readouterr().err
    assert type(error).__name__ in err
    assert "private" not in err
