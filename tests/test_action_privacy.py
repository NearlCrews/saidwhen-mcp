"""Action scanner output is private by default."""

from __future__ import annotations

from types import SimpleNamespace

from saidwhen import config
from saidwhen.actions import scanner as action_scanner
from saidwhen.integrations import bounded_subprocess


def _private_action(
    action_type: action_scanner.ActionType,
) -> action_scanner.Action:
    return action_scanner.Action(
        type=action_type,
        title="Private appointment title",
        description="Private description",
        sender="Private Contact",
        confidence=0.9,
        date="2026-08-01",
        time="14:00",
        priority="high",
        source_rowids=[1],
    )


def test_dry_run_outputs_redact_action_and_contact_data(monkeypatch, capsys):
    monkeypatch.setattr(config, "SHOW_MESSAGE_CONTENT", False)
    monkeypatch.setattr(config, "CALENDAR_ID", "calendar@example.test")

    assert action_scanner.create_calendar_event(
        _private_action("calendar_event"),
        dry_run=True,
    )
    assert action_scanner.create_reminder(
        _private_action("reminder"),
        dry_run=True,
    )

    output = capsys.readouterr()
    combined = output.out + output.err
    assert "Private appointment title" not in combined
    assert "Private Contact" not in combined
    assert "2026-08-01" not in combined
    assert "[redacted:" in combined


def test_content_opt_in_allows_sanitized_action_preview(monkeypatch, capsys):
    monkeypatch.setattr(config, "SHOW_MESSAGE_CONTENT", True)

    assert action_scanner.create_reminder(
        _private_action("reminder"),
        dry_run=True,
    )

    assert "Private appointment title" in capsys.readouterr().out


def test_dry_run_help_discloses_model_calls_and_state_behavior():
    help_text = " ".join(action_scanner._build_parser().format_help().split())

    assert "model calls still occur" in help_text
    assert "scanner state never advances" in help_text


def test_reminder_helper_output_is_never_echoed(monkeypatch, capsys):
    monkeypatch.setattr(config, "SHOW_MESSAGE_CONTENT", False)
    captured = {}

    def _run(*_args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(
        bounded_subprocess,
        "run",
        _run,
    )

    assert (
        action_scanner.create_reminder(
            _private_action("reminder"),
            dry_run=False,
        )
        is False
    )

    assert captured["max_output_bytes"] == action_scanner._REMINDER_TOOL_MAX_OUTPUT_BYTES
    assert "Private appointment title" not in capsys.readouterr().err
