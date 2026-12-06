"""Shape of the commands that write a reminder.

The default is a fixed AppleScript run by ``osascript``; every value is an
argument after ``--``, never script text and never an option. ``remindctl``
is used only for a reminder with a place, and only when it is installed.
"""

from __future__ import annotations

import re

import pytest

from saidwhen.actions import delivery as action_delivery
from saidwhen.actions import scanner as action_scanner
from tests._helpers import capture_reminder_command, make_action, reminder_script_fields

# The suite replaces this with a stub that finds nothing; keep the real one.
_remindctl_available = action_delivery._remindctl_available


def _reminder(**fields) -> action_scanner.Action:
    return make_action(
        **{"type": "reminder", "title": "Call back", "date": None, "time": None, **fields}
    )


def test_script_names_one_parameter_per_argument():
    declared = re.search(r"set \{([^}]*)\} to argv", action_delivery._ADD_REMINDER_SCRIPT)

    assert declared is not None
    assert len(declared.group(1).split(",")) == len(action_delivery._ADD_REMINDER_ARGUMENTS)


def test_undated_reminder_passes_empty_due_fields(monkeypatch):
    captured = capture_reminder_command(monkeypatch)

    assert action_scanner.create_reminder(_reminder(priority="high"))

    reminder = reminder_script_fields(captured)
    assert reminder["title"].endswith("Call back")
    assert reminder["priority"] == "1"
    assert [reminder[name] for name in ("year", "month", "day", "seconds")] == ["", "", "", ""]


@pytest.mark.parametrize(
    ("time", "seconds"),
    [(None, ""), ("00:00", "0"), ("19:05", str(19 * 3600 + 5 * 60))],
    ids=["all-day", "midnight", "evening"],
)
def test_due_date_is_passed_field_by_field(monkeypatch, time, seconds):
    captured = capture_reminder_command(monkeypatch)

    assert action_scanner.create_reminder(_reminder(date="2026-08-05", time=time))

    reminder = reminder_script_fields(captured)
    assert (reminder["year"], reminder["month"], reminder["day"]) == ("2026", "8", "5")
    assert reminder["seconds"] == seconds


@pytest.mark.parametrize(
    ("priority", "expected"),
    [("high", "1"), ("medium", "5"), ("low", "9"), (None, "0"), ("urgent", "0")],
)
def test_priority_uses_the_reminders_scale(monkeypatch, priority, expected):
    captured = capture_reminder_command(monkeypatch)

    assert action_scanner.create_reminder(_reminder(priority=priority))

    assert reminder_script_fields(captured)["priority"] == expected


def test_option_like_title_stays_an_argument(monkeypatch):
    captured = capture_reminder_command(monkeypatch)

    assert action_scanner.create_reminder(_reminder(title="-e quit", sender=""))

    assert captured.index("--") == 3
    assert reminder_script_fields(captured)["title"] == "[imsg] -e quit"
    assert "-e quit" not in captured[2]


def test_invalid_date_is_refused_before_any_command(monkeypatch):
    captured = capture_reminder_command(monkeypatch)

    assert action_scanner.create_reminder(_reminder(date="2026-02-30")) is False
    assert captured == []


def test_failed_helper_reports_failure(monkeypatch):
    capture_reminder_command(monkeypatch, returncode=1)

    assert action_scanner.create_reminder(_reminder()) is False


@pytest.mark.parametrize("location", ["-rf /", "--radius 1", "-", "--", " \t-x", "   "])
def test_option_like_or_empty_location_is_never_a_geofence(monkeypatch, location):
    captured = capture_reminder_command(monkeypatch)
    monkeypatch.setattr(action_delivery, "_remindctl_available", lambda: True)

    assert action_scanner.create_reminder(_reminder(location=location))

    assert captured[0] == action_delivery._OSASCRIPT
    assert "(Place:" not in reminder_script_fields(captured)["notes"]


def test_ordinary_location_is_geofenced_by_remindctl(monkeypatch):
    captured = capture_reminder_command(monkeypatch)
    monkeypatch.setattr(action_delivery, "_remindctl_available", lambda: True)

    assert action_scanner.create_reminder(
        _reminder(location="Example Market, Testville", date="2026-08-05", time="19:05")
    )

    assert captured[:3] == ["remindctl", "add", captured[2]]
    index = captured.index("--location")
    assert captured[index + 1 : index + 4] == ["Example Market, Testville", "--radius", "100"]
    assert captured[captured.index("--due") + 1] == "2026-08-05 19:05"
    known_flags = {"--no-input", "--quiet", "--due", "--notes", "--priority", "--list"}
    assert {arg for arg in captured if arg.startswith("--")} <= known_flags | {
        "--location",
        "--radius",
    }


def test_remindctl_is_looked_up_on_the_helper_path(monkeypatch, tmp_path):
    tool = tmp_path / "remindctl"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(0o755)

    monkeypatch.setenv("PATH", "/nonexistent")
    assert _remindctl_available() is False
    monkeypatch.setenv("PATH", str(tmp_path))
    assert _remindctl_available() is True
