"""One-time disclosure that action extraction uploads message text.

Mirrors the semantic-index disclosure in ``sync.py``: print once, persist an
owner-only marker under ``DATA_DIR``, never block, and never follow a symlink.
"""

from __future__ import annotations

import json
import time

from saidwhen import config
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import bursts, db
from tests._helpers import enable_fake_extraction

_TS = 1_785_800_000.0


def _message(rowid: int = 10) -> dict:
    return {
        "rowid": rowid,
        "text": "Dinner on Wednesday at 7?",
        "sender": "Casey Example",
        "sender_handle": "+15550001111",
        "date_unix": _TS,
        "date_str": "2026-08-03 19:33 EDT",
        "chat": "Casey Example",
        "chat_id": 1,
        "is_context": False,
        "date_edited": None,
        "date_retracted": None,
    }


def _fake_provider(monkeypatch, items: list | None = None) -> None:
    enable_fake_extraction(monkeypatch, json.dumps({"items": items or []}))


def _extract(messages: list[dict]) -> list[action_scanner.Action]:
    return action_scanner.extract_actions(
        bursts.group_into_bursts(messages, gap_min=bursts.DEFAULT_GAP_MIN)
    )


def test_first_extraction_prints_disclosure_and_persists_marker(monkeypatch, capsys):
    _fake_provider(monkeypatch)
    marker = action_scanner._extraction_disclosure_marker()
    assert marker.parent == config.DATA_DIR
    assert not marker.exists()

    _extract([_message()])

    err = capsys.readouterr().err
    assert "NOTICE: action extraction sends message text to OpenAI." in err
    assert "is POSTed to api.openai.com via the" in err
    assert config.ACTION_EXTRACTION_MODEL in err
    assert json.loads(marker.read_text(encoding="utf-8")) == {"acknowledged": True}
    assert marker.stat().st_mode & 0o777 == 0o600


def test_subsequent_extraction_is_silent(monkeypatch, capsys):
    _fake_provider(monkeypatch)
    _extract([_message()])
    capsys.readouterr()

    _extract([_message(11)])

    assert "NOTICE" not in capsys.readouterr().err


def test_disclosure_is_not_printed_without_a_provider_call(monkeypatch, capsys):
    _fake_provider(monkeypatch)
    marker = action_scanner._extraction_disclosure_marker()

    assert _extract([]) == []
    assert _extract([{**_message(), "is_context": True}]) == []
    monkeypatch.setattr(config, "OPENAI_API_KEY", None)
    assert _extract([_message()]) == []

    assert "NOTICE" not in capsys.readouterr().err
    assert not marker.exists()


def test_disclosure_refuses_symlink_marker(tmp_path, monkeypatch, capsys):
    target = tmp_path / "unrelated.txt"
    target.write_text("keep me", encoding="utf-8")
    marker = action_scanner._extraction_disclosure_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.symlink_to(target)

    action_scanner._extraction_disclosure_if_needed()

    assert target.read_text(encoding="utf-8") == "keep me"
    assert marker.is_symlink()
    err = capsys.readouterr().err
    assert "NOTICE: action extraction sends message text" in err
    assert "could not persist" in err


def test_scheduler_path_discloses_once_without_operator_action(
    monkeypatch, mirror, tmp_path, capsys
):
    """``--live`` with IMSG_ACTIONS_ENABLED=1 (the launchd job) needs no new gate."""
    recent = time.time() - 600  # inside the first run's 24h seed window
    mirror.execute(
        "INSERT INTO chats (chat_id, guid, display_name, participants) VALUES (?, ?, ?, ?)",
        (1, "chat-1", "", "+15550001111"),
    )
    for rowid in (10, 11):
        db.upsert_messages(
            mirror,
            [
                {
                    "rowid": rowid,
                    "guid": f"g-{rowid}",
                    "date_apple": int(recent * 1e9),
                    "date_unix": recent + rowid,
                    "sender_handle": "+15550001111",
                    "is_from_me": 0,
                    "text": "Dinner on Wednesday at 7?",
                    "chat_id": 1,
                    "service": "iMessage",
                    "date_edited": None,
                    "date_retracted": None,
                    "associated_message_type": None,
                }
            ],
        )
    mirror.commit()
    _fake_provider(monkeypatch)
    monkeypatch.setattr(action_scanner, "STATE_FILE", tmp_path / "scanner-state.json")
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live"])
    marker = action_scanner._extraction_disclosure_marker()

    assert action_scanner.main() == 0
    first = capsys.readouterr().err
    assert first.count("NOTICE: action extraction sends message text") == 1
    assert marker.exists()

    db.upsert_messages(
        mirror,
        [
            {
                "rowid": 12,
                "guid": "g-12",
                "date_apple": int(recent * 1e9),
                "date_unix": recent + 12,
                "sender_handle": "+15550001111",
                "is_from_me": 0,
                "text": "Or Thursday at 8?",
                "chat_id": 1,
                "service": "iMessage",
                "date_edited": None,
                "date_retracted": None,
                "associated_message_type": None,
            }
        ],
    )
    mirror.commit()

    assert action_scanner.main() == 0
    assert "NOTICE" not in capsys.readouterr().err
