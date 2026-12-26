"""Focused regressions for actions, delivery, and integration boundaries."""

from __future__ import annotations

import os
import signal
from pathlib import Path

import httpx2
import pytest

from saidwhen import config, mcp_server
from saidwhen.actions import backlog as action_backlog
from saidwhen.actions import delivery as action_delivery
from saidwhen.actions import duplicates as action_duplicates
from saidwhen.actions import extraction as action_extraction
from saidwhen.actions import plan_changes as action_plan_changes
from saidwhen.actions import scanner as action_scanner
from saidwhen.actions import text as action_text
from saidwhen.integrations import bounded_subprocess, openai_client
from tests._helpers import action_payload, make_action


def test_tiebreak_never_calls_provider_when_actions_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def _unexpected_backend():
        nonlocal called
        called = True
        raise AssertionError("completion backend must not be queried when ACTIONS_ENABLED is False")

    monkeypatch.setattr(config, "ACTIONS_ENABLED", False)
    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-synthetic-not-real")
    monkeypatch.setattr(openai_client, "get_completion_backend", _unexpected_backend)
    candidates = [
        action_plan_changes._ChangeCandidate("a", "imsga", "Dinner", "2026-08-05"),
        action_plan_changes._ChangeCandidate("b", "imsgb", "Movie", "2026-08-07"),
    ]

    assert action_plan_changes._tiebreak_change_target(candidates, "the movie") is None
    assert called is False


def test_bounded_subprocess_timeout_does_not_sigkill_after_child_exits_during_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals_sent: list[int] = []
    real_killpg = os.killpg

    def _spy_killpg(pgid: int, sig: int) -> None:
        signals_sent.append(sig)
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _spy_killpg)
    with pytest.raises(bounded_subprocess.ProcessTimeoutError):
        bounded_subprocess.run(
            ["/bin/sh", "-c", "sleep 5"],
            timeout=0.1,
            max_output_bytes=4096,
        )
    assert signal.SIGTERM in signals_sent
    assert signal.SIGKILL not in signals_sent


def test_openai_client_handles_invalid_url_and_malformed_output_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    openai_client._reset_for_tests()
    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-synthetic")
    monkeypatch.setattr(
        openai_client,
        "_make_client",
        lambda _key: (_ for _ in ()).throw(httpx2.InvalidURL("bad url")),
    )
    assert openai_client.get_openai_client() is None

    class _BadResponse:
        status = "completed"
        error = None
        incomplete_details = None

        @property
        def output_text(self) -> str:
            raise TypeError("malformed content item")

    with pytest.raises(action_extraction.ExtractionResponseError):
        action_extraction._response_output_text(_BadResponse())


def test_time_slot_2359_and_reschedule_duration_and_noon_anchored_reminder_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "ACTION_TIME_SLOTS", {**config.ACTION_TIME_SLOTS, "night": "23:59"})
    late = action_extraction.Action.from_json(
        action_payload(type="calendar_event", date="2026-08-07", time_slot="night")
    )
    assert late is not None
    assert late.time == "23:59"
    assert late.end_time is None

    monkeypatch.setattr(
        config, "ACTION_TIME_SLOTS", {**config.ACTION_TIME_SLOTS, "evening": "19:00"}
    )
    rescheduled = action_extraction.Action.from_json(
        action_payload(
            type="calendar_event",
            date="2026-08-08",
            time_slot="evening",
            change_type="reschedule",
        )
    )
    assert rescheduled is not None
    assert rescheduled.time == "19:00"
    assert rescheduled.end_time is None

    assert "set hours of dueDate to 12" in action_delivery._ADD_REMINDER_SCRIPT
    assert "set time of " not in action_delivery._ADD_REMINDER_SCRIPT


def test_review_offset_requires_review_actions_and_scheduled_busy_lock_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = action_scanner._build_parser()
    args = parser.parse_args(["--review-offset", "5"])
    with pytest.raises(SystemExit) as exc:
        action_scanner._validate_cli_args(parser, args)
    assert exc.value.code == 2

    live_args = parser.parse_args(["--live"])
    monkeypatch.delenv("IMSG_SCHEDULED_RUN", raising=False)
    assert action_scanner._busy_lock_exit_code(live_args) == 75

    monkeypatch.setenv("IMSG_SCHEDULED_RUN", "1")
    assert action_scanner._busy_lock_exit_code(live_args) == 0


def test_backlog_validates_state_and_dedup_handles_urls_hints_and_cjk_titles(
    mirror, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_state = tmp_path / "private-data" / "scanner_state.json"
    bad_state.parent.mkdir(parents=True, exist_ok=True)
    bad_state.write_text('{"last_rowid": -5}', encoding="utf-8")
    bad_state.chmod(0o600)
    monkeypatch.setattr(config, "DATA_DIR", bad_state.parent)
    with pytest.raises(RuntimeError, match="invalid last_rowid"):
        action_backlog.scan_backlog(mirror)

    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    status = mcp_server.tool_index_status()
    assert status["healthy"] is False

    assert (
        action_text.message_references("Track at https://shop.example.com/orders/ORD482139")
        == frozenset()
    )
    assert action_text.message_references("Your order ORD482139 is ready for pickup") == frozenset(
        {"ORD482139"}
    )

    first = make_action(
        title="Cancel plan",
        date=None,
        time=None,
        change_type="cancel",
        change_target_hint="Friday dinner",
        source_rowids=[1],
    )
    second = make_action(
        title="Cancel plan",
        date=None,
        time=None,
        change_type="cancel",
        change_target_hint="Saturday movie",
        source_rowids=[1],
    )
    accepted = action_extraction._accept_extracted_actions([first, second])
    assert len(accepted) == 2

    assert action_duplicates._title_tokens("歯科 予約") == frozenset({"歯科", "予約"})
