"""One unanswerable trigger must not hold the scanner watermark forever.

A completed model answer that fails local validation (here a wall time inside
the 2026-03-08 spring-forward gap) repeats on every retry. After a bounded
number of consecutive scheduled runs the trigger is parked as a review-only
ledger row and the scan moves on. Transport failures never count.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from saidwhen import config
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import db
from tests._helpers import action_payload, make_fake_openai

_TS = 1_785_800_000.0


@pytest.fixture
def mirror(mirror, tmp_path, monkeypatch):
    monkeypatch.setattr(action_scanner, "STATE_FILE", tmp_path / "scanner_state.json")
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live"])
    conn = mirror
    conn.execute(
        "INSERT INTO chats (chat_id, guid, display_name, participants) VALUES (?, ?, ?, ?)",
        (1, "chat-1", "Test", "+15551112222"),
    )
    conn.commit()
    # An initialized cursor: these are ordinary incremental runs, not a first scan.
    action_scanner.save_state(
        {
            "last_scan_unix": _TS,
            "last_rowid": 0,
            "rowid_watermark_initialized": True,
            "revision_watermark_initialized": True,
        }
    )
    return conn


def _insert_msg(conn: sqlite3.Connection, rowid: int, text: str) -> None:
    db.upsert_messages(
        conn,
        [
            {
                "rowid": rowid,
                "guid": f"g-{rowid}",
                "date_apple": int((_TS + rowid) * 1e9),
                "date_unix": _TS + rowid,
                "sender_handle": "+15551112222",
                "is_from_me": 0,
                "text": text,
                "chat_id": 1,
                "service": "iMessage",
                "date_edited": None,
                "date_retracted": None,
                "associated_message_type": None,
            }
        ],
    )
    conn.commit()


def _trigger_of(prompt: str) -> int:
    for rowid in range(1, 10):
        if f'"rowid":{rowid},"is_context":false' in prompt:
            return rowid
    raise AssertionError("prompt has no trigger")


_DST_GAP_ITEM = {
    "type": "calendar_event",
    "title": "Meet up",
    "date": "2026-03-08",
    "time": "02:30",
}


def _provider(monkeypatch, items_by_trigger: dict[int, list[dict]]):
    """Answer each request from its trigger rowid; returns the fake client."""

    def _answer(prompt: str) -> str:
        rowid = _trigger_of(prompt)
        return json.dumps(
            {
                "items": [
                    action_payload(trigger_rowid=rowid, **item)
                    for item in items_by_trigger.get(rowid, [])
                ]
            }
        )

    client = make_fake_openai(_answer)
    action_scanner.openai_client.close_clients()
    monkeypatch.setattr("openai.OpenAI", lambda **_: client)
    return client


def _record_deliveries(monkeypatch, *, succeed: bool = True) -> list[str]:
    delivered: list[str] = []

    def _process(action, **_kwargs):
        delivered.append(action.title)
        return succeed

    monkeypatch.setattr(action_scanner, "process_action", _process)
    return delivered


def _parked_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT candidate_key, trigger_rowid, status, review_reason, payload_json "
        "FROM action_log WHERE action_type='unextracted'"
    ).fetchall()


def test_invalid_answer_is_retried_then_parked_and_the_scan_moves_on(mirror, monkeypatch, capsys):
    _insert_msg(mirror, 1, "Let's meet March 8 at 2:30am")
    _insert_msg(mirror, 2, "Pay the rent on Friday")
    _provider(
        monkeypatch,
        {1: [_DST_GAP_ITEM], 2: [{"title": "Pay rent", "date": "2026-08-07"}]},
    )
    delivered = _record_deliveries(monkeypatch)

    for expected_count in (1, 2):
        assert action_scanner.main() == 1
        state = action_scanner.load_state()
        assert state["last_rowid"] == 0
        assert state["unusable_response_counts"] == {"1:0": expected_count}
        assert delivered == []
        assert _parked_rows(mirror) == []

    assert action_scanner.main() == 0

    assert delivered == ["Pay rent"]
    state = action_scanner.load_state()
    assert state["last_rowid"] == 2
    assert state["unusable_response_counts"] == {}
    (parked,) = _parked_rows(mirror)
    assert parked["trigger_rowid"] == 1
    assert parked["status"] == "needs_review"
    assert parked["payload_json"] is None
    assert "failed local validation 3 times" in parked["review_reason"]
    assert "--review-actions" in capsys.readouterr().err

    # The parked trigger is behind the watermark: only new rows reach the model.
    _insert_msg(mirror, 3, "Call the dentist tomorrow")
    client = _provider(monkeypatch, {})
    assert action_scanner.main() == 0
    assert [_trigger_of(prompt) for prompt in client.responses.calls] == [3]

    # It is listed for review and can be resolved through the supported flow.
    assert action_scanner._list_action_reviews(limit=25, offset=0) == 0
    listing = capsys.readouterr().out
    assert parked["candidate_key"] in listing
    assert "failed local validation" in listing
    assert action_scanner._resolve_action_review(parked["candidate_key"], "dismissed") == 0


def test_transport_failures_never_count_toward_parking(mirror, monkeypatch):
    from openai import OpenAIError

    _insert_msg(mirror, 1, "Pay the rent on Friday")
    _record_deliveries(monkeypatch)

    for _ in range(action_scanner._MAX_UNUSABLE_RESPONSE_RUNS + 1):
        monkeypatch.setattr(
            "openai.OpenAI", lambda **_: make_fake_openai([OpenAIError("provider down")])
        )
        action_scanner.openai_client.close_clients()
        assert action_scanner.main() == 1

    assert _parked_rows(mirror) == []
    state = action_scanner.load_state()
    assert state["last_rowid"] == 0
    assert state["unusable_response_counts"] == {}


def test_a_valid_answer_resets_the_consecutive_count(mirror, monkeypatch):
    _insert_msg(mirror, 1, "Let's meet March 8 at 2:30am")
    delivered = _record_deliveries(monkeypatch)

    _provider(monkeypatch, {1: [_DST_GAP_ITEM]})
    assert action_scanner.main() == 1
    assert action_scanner.load_state()["unusable_response_counts"] == {"1:0": 1}

    _provider(monkeypatch, {1: [{"title": "Meet up", "date": "2026-03-08"}]})
    assert action_scanner.main() == 0

    assert delivered == ["Meet up"]
    assert action_scanner.load_state()["unusable_response_counts"] == {}
    assert _parked_rows(mirror) == []


def test_invalid_answer_for_an_already_frozen_trigger_replays_its_snapshot(mirror, monkeypatch):
    """Delivery ignores a retry's model output, so its validity cannot matter."""
    monkeypatch.setattr(config, "CALENDAR_ID", "primary")
    _insert_msg(mirror, 1, "Dinner on Wednesday at 7?")
    valid = {"type": "calendar_event", "title": "Dinner", "date": "2026-08-05", "time": "19:00"}

    _provider(monkeypatch, {1: [valid]})
    _record_deliveries(monkeypatch, succeed=False)
    assert action_scanner.main() == 1

    _provider(monkeypatch, {1: [_DST_GAP_ITEM]})
    delivered = _record_deliveries(monkeypatch)
    assert action_scanner.main() == 0

    assert delivered == ["Dinner"]
    assert _parked_rows(mirror) == []
    state = action_scanner.load_state()
    assert state["last_rowid"] == 1
    assert state["unusable_response_counts"] == {}


def test_dry_run_and_lookback_never_count_or_park(mirror, monkeypatch):
    _insert_msg(mirror, 1, "Let's meet March 8 at 2:30am")
    _provider(monkeypatch, {1: [_DST_GAP_ITEM]})
    _record_deliveries(monkeypatch)
    monkeypatch.setattr(action_scanner.time, "time", lambda: _TS + 60)

    for argv in (["--dry-run"], ["--live", "--lookback", "1"]):
        monkeypatch.setattr("sys.argv", ["saidwhen-actions", *argv])
        for _ in range(action_scanner._MAX_UNUSABLE_RESPONSE_RUNS + 1):
            assert action_scanner.main() == 1

    assert _parked_rows(mirror) == []
    assert action_scanner.load_state()["unusable_response_counts"] == {}


def test_edit_of_a_parked_trigger_retires_the_placeholder_and_delivers_normally(mirror):
    from tests._helpers import make_action

    assert action_scanner._park_unextracted_triggers(mirror, {5: 0}, {5: "why"}) == [5]
    # Parking again is a no-op: the trigger already has its frozen snapshot.
    assert action_scanner._park_unextracted_triggers(mirror, {5: 0}, {5: "why"}) == []
    (parked,) = _parked_rows(mirror)
    assert parked["review_reason"] == "why"

    action_scanner._invalidate_action_triggers(mirror, [5])
    assert _parked_rows(mirror)[0]["status"] == "superseded"

    edited = make_action(source_rowids=[5], source_revision=7)
    reservation = action_scanner._reserve_action_batches(mirror, [edited], [5], [5], {5: 7})

    assert [record.status for record in reservation.records] == ["reserved"]


def test_state_keeps_only_well_formed_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(action_scanner, "STATE_FILE", tmp_path / "state.json")
    action_scanner.save_state(
        {
            "last_rowid": 4,
            "rowid_watermark_initialized": True,
            "unusable_response_counts": {
                "7:0": 2,
                "8:5": 1,
                "9:0": action_scanner._MAX_UNUSABLE_RESPONSE_RUNS,
                "bad": 1,
                "10:0": True,
                "11:0": 0,
            },
        }
    )

    assert action_scanner.load_state()["unusable_response_counts"] == {"7:0": 2, "8:5": 1}
