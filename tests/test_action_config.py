"""Enrichment configuration parsing."""

from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest

from saidwhen import config

_ENRICHMENT_VARS = (
    "IMSG_ACTION_EXCERPT_MAX_MESSAGES",
    "IMSG_ACTION_EXCERPT_MAX_CHARS",
    "IMSG_ACTION_PLAN_CHANGES_ENABLED",
    "IMSG_ACTION_GEOFENCE_RADIUS_METERS",
    "IMSG_ACTION_DUPLICATE_WINDOW_DAYS",
    "IMSG_ACTION_TIME_SLOTS",
    "IMSG_REMINDER_LIST_RULES",
    "IMSG_ACTION_MAX_TIMED_EVENT_HOURS",
    "IMSG_USER_NAME",
    "IMSG_KIDS",
)

_BUILTIN_SLOTS = {
    "morning": "09:00",
    "midday": "12:00",
    "afternoon": "15:00",
    "evening": "18:00",
    "night": "19:00",
}


@pytest.fixture(autouse=True)
def _pristine_config_after(monkeypatch):
    yield
    monkeypatch.undo()
    for name in _ENRICHMENT_VARS:
        os.environ.pop(name, None)
    importlib.reload(config)


def _reload_config(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return importlib.reload(config)


def test_enrichment_defaults_are_off_and_builtin(monkeypatch):
    fresh = _reload_config(monkeypatch)
    assert fresh.ACTION_EXCERPT_MAX_MESSAGES == 0
    assert fresh.ACTION_EXCERPT_MAX_CHARS == 1000
    assert fresh.PLAN_CHANGES_ENABLED is False
    assert fresh.ACTION_GEOFENCE_RADIUS_METERS == 100
    assert fresh.ACTION_DUPLICATE_WINDOW_DAYS == 14
    assert fresh.ACTION_TIME_SLOTS == _BUILTIN_SLOTS
    assert fresh.REMINDER_LIST_RULES == {}
    assert fresh.ACTION_MAX_TIMED_EVENT_HOURS == 18.0


def test_time_slot_override_merges_valid_pairs(monkeypatch):
    fresh = _reload_config(monkeypatch, IMSG_ACTION_TIME_SLOTS="night=20:00, morning=08:30")
    assert fresh.ACTION_TIME_SLOTS["night"] == "20:00"
    assert fresh.ACTION_TIME_SLOTS["morning"] == "08:30"
    assert fresh.ACTION_TIME_SLOTS["midday"] == "12:00"


def test_time_slot_override_falls_back_on_garbage(monkeypatch, capsys):
    fresh = _reload_config(monkeypatch, IMSG_ACTION_TIME_SLOTS="night=25:99,bogus=1,weird")
    assert fresh.ACTION_TIME_SLOTS == _BUILTIN_SLOTS
    assert "IMSG_ACTION_TIME_SLOTS" in capsys.readouterr().err


def test_unknown_slot_name_rejects_whole_override(monkeypatch):
    fresh = _reload_config(monkeypatch, IMSG_ACTION_TIME_SLOTS="brunch=11:00")
    assert fresh.ACTION_TIME_SLOTS == _BUILTIN_SLOTS


def test_reminder_list_rules_parse(monkeypatch):
    fresh = _reload_config(monkeypatch, IMSG_REMINDER_LIST_RULES="grocery=Errands,school=Family")
    assert fresh.REMINDER_LIST_RULES == {"grocery": "Errands", "school": "Family"}


def test_duplicate_window_accepts_zero_to_disable_undated_matching(monkeypatch):
    fresh = _reload_config(monkeypatch, IMSG_ACTION_DUPLICATE_WINDOW_DAYS="0")
    assert fresh.ACTION_DUPLICATE_WINDOW_DAYS == 0


def test_plan_changes_gate_opts_in(monkeypatch):
    fresh = _reload_config(monkeypatch, IMSG_ACTION_PLAN_CHANGES_ENABLED="1")
    assert fresh.PLAN_CHANGES_ENABLED is True


def test_prompt_identity_fields_are_sanitized_and_bounded(monkeypatch):
    fresh = _reload_config(
        monkeypatch,
        IMSG_USER_NAME="  Test\x1b[31m User  ",
        IMSG_KIDS=",".join(f"Dependent {index}" for index in range(30)),
    )

    assert fresh.USER_NAME == "Test [31m User"
    assert len(fresh.KIDS) == 20


def test_list_rules_are_bounded_and_control_safe(monkeypatch):
    raw = ",".join(f"key{index}=List\x1b {index}" for index in range(40))
    fresh = _reload_config(monkeypatch, IMSG_REMINDER_LIST_RULES=raw)

    assert len(fresh.REMINDER_LIST_RULES) == 32
    assert all("\x1b" not in value for value in fresh.REMINDER_LIST_RULES.values())


def test_time_slot_override_tolerates_spacing_and_trailing_comma(monkeypatch, capsys):
    fresh = _reload_config(
        monkeypatch,
        IMSG_ACTION_TIME_SLOTS=" night = 20:00 , morning=08:30, ",
    )
    assert fresh.ACTION_TIME_SLOTS["night"] == "20:00"
    assert fresh.ACTION_TIME_SLOTS["morning"] == "08:30"
    assert "IMSG_ACTION_TIME_SLOTS" not in capsys.readouterr().err


@pytest.mark.parametrize("source", ["IMSG_TIMEZONE", "TZ"])
@pytest.mark.parametrize(
    "tz_value",
    [":America/Chicago", "America/Chicago", " America/Chicago "],
)
def test_posix_tz_forms_resolve_to_iana_keys(monkeypatch, source, tz_value):
    # POSIX permits an implementation-defined leading colon; ZoneInfo does not,
    # and Calendar event bodies need the bare IANA name.
    monkeypatch.delenv("IMSG_TIMEZONE", raising=False)
    monkeypatch.setenv(source, tz_value)
    fresh = importlib.reload(config)
    assert fresh.TIMEZONE == "America/Chicago"
    assert fresh.TZ.key == "America/Chicago"


def test_tz_file_path_resolves_through_zoneinfo_tree(tmp_path):
    # ``TZ=:/etc/localtime`` is a common shell setting; ZoneInfo rejects
    # absolute paths, so the key must come from the zoneinfo link target.
    zone = tmp_path / "zoneinfo" / "America" / "Chicago"
    zone.parent.mkdir(parents=True)
    zone.write_bytes(b"TZif")
    link = tmp_path / "localtime"
    link.symlink_to(zone)
    name, timezone = config._load_timezone(f":{link}")
    assert name == "America/Chicago"
    assert timezone.key == "America/Chicago"


def test_relative_message_source_is_resolved_from_the_checkout(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    relative = _reload_config(monkeypatch, IMSG_CHAT_DB="copies/chat.db")

    assert relative.CHAT_DB == relative.ROOT_DIR / "copies" / "chat.db"


def test_log_directory_defaults_to_the_user_library_and_is_configurable(monkeypatch, tmp_path):
    default = _reload_config(monkeypatch, IMSG_LOG_DIR="")
    assert Path.home() / "Library" / "Logs" / "saidwhen" == default.LOG_DIR

    relative = _reload_config(monkeypatch, IMSG_LOG_DIR="logs")
    assert relative.LOG_DIR == relative.ROOT_DIR / "logs"

    absolute = _reload_config(monkeypatch, IMSG_LOG_DIR=str(tmp_path / "logs"))
    assert tmp_path / "logs" == absolute.LOG_DIR
