"""``index_status`` shows how far the action scanner is behind.

A scanner that is stuck, or was not running, falls behind without any failed
run to notice, so the status counts the messages it has not reached.
"""

from __future__ import annotations

import json

import pytest

from saidwhen import config, mcp_server
from saidwhen.actions import extraction as action_extraction
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import db
from tests._helpers import ACTION_TS, mirror_message

_HOUR = 3_600
_NOW = ACTION_TS + 100 * _HOUR


@pytest.fixture
def mirror(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(mcp_server.time, "time", lambda: _NOW)
    db.upsert_chat(mirror, 1, "chat-1", "Chat 1", "+15551112222")
    db.put_integration_state(mirror, "last_sync", {"status": "ok"})
    mirror.execute("UPDATE integration_state SET updated_unix = ?", (_NOW,))
    mirror.commit()
    return mirror


def _message(conn, rowid: int, *, hours_ago: float, text: str = "Lunch?", **overrides) -> None:
    db.upsert_messages(
        conn, [mirror_message(rowid, text, date_unix=_NOW - hours_ago * _HOUR, **overrides)]
    )
    conn.commit()


def _scanned_to(rowid: int) -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    action_scanner.save_state(
        {
            "last_scan_unix": _NOW,
            "last_rowid": rowid,
            "rowid_watermark_initialized": True,
            "revision_watermark_initialized": True,
        }
    )


def _lag(status: dict) -> tuple[int | None, float | None]:
    return status["action_scan_pending_messages"], status["action_scan_lag_seconds"]


def test_counts_only_messages_the_scanner_would_read(mirror):
    _message(mirror, 1, hours_ago=90)
    _message(mirror, 2, hours_ago=50)
    _message(mirror, 3, hours_ago=40, text="ok")
    _message(mirror, 4, hours_ago=30, is_from_me=1)
    _message(mirror, 5, hours_ago=20)
    _scanned_to(1)

    status = mcp_server._index_status_impl()

    assert _lag(status) == (2, 50 * _HOUR)
    waiting, _metadata = action_extraction.fetch_new_messages(0, 1, use_rowid_watermark=True)
    assert len(waiting) == 2


def test_nothing_waiting_is_no_lag(mirror):
    _message(mirror, 1, hours_ago=90)
    _scanned_to(1)

    status = mcp_server._index_status_impl()

    assert _lag(status) == (0, 0)
    assert status["healthy"] is True


@pytest.mark.parametrize(
    ("hours_ago", "healthy"), [(24, True), (24.1, False)], ids=["a-day", "over-a-day"]
)
def test_a_scanner_more_than_a_day_behind_is_not_healthy(mirror, hours_ago, healthy):
    _message(mirror, 1, hours_ago=90)
    _message(mirror, 2, hours_ago=hours_ago)
    _scanned_to(1)

    status = mcp_server._index_status_impl()

    assert status["action_scan_pending_messages"] == 1
    assert status["healthy"] is healthy


def test_a_clock_behind_the_message_is_no_negative_lag(mirror):
    _message(mirror, 1, hours_ago=-2)
    _scanned_to(0)

    assert _lag(mcp_server._index_status_impl()) == (1, 0)


def test_lag_is_unknown_while_actions_are_off(mirror, monkeypatch):
    _message(mirror, 1, hours_ago=90)
    _scanned_to(0)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", False)

    status = mcp_server._index_status_impl()

    assert _lag(status) == (None, None)
    assert status["healthy"] is True


def test_lag_is_unknown_before_the_first_live_scan(mirror):
    _message(mirror, 1, hours_ago=90)

    status = mcp_server._index_status_impl()

    assert _lag(status) == (None, None)
    assert status["healthy"] is True


@pytest.mark.parametrize("content", ["{", "[]", json.dumps({"last_rowid": -1})])
def test_an_unreadable_scanner_state_is_not_healthy(mirror, content):
    """The scanner refuses to run on such a file, so nothing is being scanned."""
    _message(mirror, 1, hours_ago=1)
    _scanned_to(0)
    (config.DATA_DIR / "scanner_state.json").write_text(content)

    status = mcp_server._index_status_impl()

    assert _lag(status) == (None, None)
    assert status["healthy"] is False


def test_status_never_shows_message_text_or_senders(mirror):
    _message(mirror, 1, hours_ago=50, text="Synthetic secret plan")
    _scanned_to(0)

    rendered = json.dumps(mcp_server._index_status_impl())

    assert "Synthetic secret plan" not in rendered
    assert "+1555" not in rendered
