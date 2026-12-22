"""Unit tests for the ``bursts`` module.

Covers:
- ``group_into_bursts``: chat boundaries, gap boundaries, ordering, and
  ``has_new`` semantics for context-only vs. mixed bursts.
- ``fetch_burst_context``: real SQLite mirror happy path, lookback boundary
  semantics, bounded nearest-message selection, and sanitized DB failures.
"""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import config
from saidwhen.store import bursts, db

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _msg(
    rowid: int,
    chat_id: int | str,
    date_unix: float,
    text: str = "hello",
    *,
    chat: str | None = None,
    is_context: bool | None = None,
) -> dict:
    """Build a synthetic message dict shaped like ``fetch_new_messages``."""
    m: dict = {
        "rowid": rowid,
        "chat_id": chat_id,
        "chat": chat if chat is not None else f"chat-{chat_id}",
        "text": text,
        "sender": "Test",
        "sender_handle": "+15551112222",
        "date_unix": float(date_unix),
        "date_str": "2026-04-28 16:45 EDT",
    }
    if is_context is not None:
        m["is_context"] = is_context
    return m


# ---------------------------------------------------------------------------
# group_into_bursts — pure logic
# ---------------------------------------------------------------------------


def test_empty_input_returns_empty_list():
    assert bursts.group_into_bursts([]) == []


def test_single_message_one_burst_marked_new():
    out = bursts.group_into_bursts([_msg(1, 1, 1_700_000_000.0)])
    assert len(out) == 1
    b = out[0]
    assert len(b.messages) == 1
    assert b.has_new is True
    assert b.chat_id == 1
    assert b.oldest_ts == 1_700_000_000.0


def test_two_messages_one_minute_apart_same_chat_one_burst():
    msgs = [
        _msg(1, 1, 1_700_000_000.0),
        _msg(2, 1, 1_700_000_000.0 + 60),  # +1 min
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    assert len(out) == 1
    assert len(out[0].messages) == 2
    assert out[0].has_new is True


def test_two_messages_six_minutes_apart_two_bursts():
    msgs = [
        _msg(1, 1, 1_700_000_000.0),
        _msg(2, 1, 1_700_000_000.0 + 6 * 60),  # +6 min
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    assert len(out) == 2
    assert [len(b.messages) for b in out] == [1, 1]


def test_different_chats_one_second_apart_two_bursts():
    msgs = [
        _msg(1, 1, 1_700_000_000.0),
        _msg(2, 2, 1_700_000_001.0),  # different chat, 1s later
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    assert len(out) == 2
    chat_ids = sorted(b.chat_id for b in out)
    assert chat_ids == [1, 2]
    for b in out:
        assert len(b.messages) == 1


def test_context_then_new_within_gap_one_burst_has_new_true():
    """A context message followed by a new message within ``gap_min`` is one
    burst whose ``has_new`` is ``True`` (the new message is the trigger)."""
    msgs = [
        _msg(1, 1, 1_700_000_000.0, is_context=True),
        _msg(2, 1, 1_700_000_000.0 + 60, is_context=False),
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    assert len(out) == 1
    assert len(out[0].messages) == 2
    assert out[0].has_new is True


def test_all_context_burst_has_new_false():
    """A burst with only context messages has ``has_new=False`` so the
    caller knows to skip emitting any action."""
    msgs = [
        _msg(1, 1, 1_700_000_000.0, is_context=True),
        _msg(2, 1, 1_700_000_000.0 + 60, is_context=True),
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    assert len(out) == 1
    assert out[0].has_new is False
    assert len(out[0].messages) == 2


def test_gap_exactly_equal_to_gap_min_starts_new_burst():
    """The boundary is treated as ``>=``: a 5-minute gap with gap_min=5
    starts a new burst, not the same one."""
    msgs = [
        _msg(1, 1, 1_700_000_000.0),
        _msg(2, 1, 1_700_000_000.0 + 5 * 60),  # exactly 5 minutes
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    assert len(out) == 2


def test_messages_out_of_order_are_sorted_internally():
    """Even shuffled input groups correctly because the function sorts."""
    msgs = [
        _msg(3, 1, 1_700_000_000.0 + 120),  # latest
        _msg(1, 1, 1_700_000_000.0),  # earliest
        _msg(2, 1, 1_700_000_000.0 + 60),  # middle
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    assert len(out) == 1
    rowids = [m["rowid"] for m in out[0].messages]
    assert rowids == [1, 2, 3]
    assert out[0].oldest_ts == 1_700_000_000.0


def test_grouping_falls_back_to_chat_name_when_chat_id_absent():
    """Messages without ``chat_id`` group by ``chat`` display name."""
    msgs = [
        {
            "rowid": 1,
            "chat": "Contact A",
            "text": "hi",
            "date_unix": 1_700_000_000.0,
        },
        {
            "rowid": 2,
            "chat": "Contact A",
            "text": "again",
            "date_unix": 1_700_000_001.0,
        },
        {
            "rowid": 3,
            "chat": "Contact B",
            "text": "hello",
            "date_unix": 1_700_000_002.0,
        },
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    chats = sorted(b.chat for b in out)
    assert chats == ["Contact A", "Contact B"]
    contact_a = next(b for b in out if b.chat == "Contact A")
    assert len(contact_a.messages) == 2


def test_three_chats_interleaved_grouped_correctly():
    """Multiple chats with interleaved timestamps still group per-chat."""
    msgs = [
        _msg(1, 1, 1_700_000_000.0),
        _msg(2, 2, 1_700_000_001.0),
        _msg(3, 1, 1_700_000_002.0),
        _msg(4, 3, 1_700_000_003.0),
        _msg(5, 2, 1_700_000_004.0),
    ]
    out = bursts.group_into_bursts(msgs, gap_min=5)
    by_chat = {b.chat_id: b for b in out}
    assert sorted(by_chat) == [1, 2, 3]
    assert sorted(m["rowid"] for m in by_chat[1].messages) == [1, 3]
    assert sorted(m["rowid"] for m in by_chat[2].messages) == [2, 5]
    assert [m["rowid"] for m in by_chat[3].messages] == [4]


def test_messages_without_chat_identifiers_are_isolated():
    """Unknown chat keys must not leak text between unrelated messages."""
    msgs = [
        {"rowid": 1, "text": "secret A", "date_unix": 1_700_000_000.0},
        {"rowid": 2, "text": "secret B", "date_unix": 1_700_000_001.0},
    ]
    out = bursts.group_into_bursts(msgs)
    assert len(out) == 2
    assert [[m["rowid"] for m in b.messages] for b in out] == [[1], [2]]
    assert all(b.chat_id is None for b in out)


@pytest.mark.parametrize("gap", [-1, float("nan"), float("inf"), True])
def test_invalid_gap_rejected(gap):
    with pytest.raises(ValueError, match="gap_min"):
        bursts.group_into_bursts([_msg(1, 1, 1_700_000_000.0)], gap_min=gap)


@pytest.mark.parametrize(
    "message",
    [
        {"rowid": 1, "chat_id": 1},
        {"rowid": 1, "chat_id": 1, "date_unix": None},
        {"rowid": 1, "chat_id": 1, "date_unix": float("nan")},
        {"rowid": 1, "chat_id": 1, "date_unix": float("inf")},
    ],
)
def test_invalid_message_timestamp_rejected(message):
    with pytest.raises(ValueError, match="date_unix"):
        bursts.group_into_bursts([message])


# ---------------------------------------------------------------------------
# fetch_burst_context — DB-backed
# ---------------------------------------------------------------------------


@pytest.fixture
def mirror(mirror):
    """The shared empty mirror with two chats."""
    conn = mirror
    conn.execute(
        "INSERT INTO chats (chat_id, guid, display_name, participants) VALUES (?, ?, ?, ?)",
        (1, "chat-1", "Contact A", "+15551112222"),
    )
    conn.execute(
        "INSERT INTO chats (chat_id, guid, display_name, participants) VALUES (?, ?, ?, ?)",
        (2, "chat-2", "Contact B", "+15553334444"),
    )
    conn.commit()
    return conn


def _insert_msg(
    conn: sqlite3.Connection,
    rowid: int,
    text: str,
    date_unix: float,
    *,
    chat_id: int = 1,
    is_from_me: int = 0,
    sender: str = "+15551112222",
    **extra: object,
) -> None:
    db.upsert_messages(
        conn,
        [
            {
                "rowid": rowid,
                "guid": f"g-{rowid}",
                "date_apple": int(date_unix * 1e9),
                "date_unix": date_unix,
                "sender_handle": sender,
                "is_from_me": is_from_me,
                "text": text,
                "chat_id": chat_id,
                "service": "iMessage",
                **extra,
            }
        ],
    )


def test_fetch_burst_context_returns_messages_in_window(mirror):
    base = 1_700_000_000.0
    # Inside the 15-minute lookback window
    _insert_msg(mirror, 1, "ten min ago", base - 10 * 60)
    _insert_msg(mirror, 2, "five min ago", base - 5 * 60)
    # Outside (too old)
    _insert_msg(mirror, 3, "twenty min ago", base - 20 * 60)
    # At/after before_ts (excluded by upper bound)
    _insert_msg(mirror, 4, "right at trigger", base)
    _insert_msg(mirror, 5, "after trigger", base + 30)
    mirror.commit()

    out = bursts.fetch_burst_context(1, before_ts=base, lookback_min=15)

    rowids = sorted(m["rowid"] for m in out)
    assert rowids == [1, 2]
    for m in out:
        assert m["is_context"] is True
        assert m["chat_id"] == 1
        # Same shape as fetch_new_messages output.
        assert {
            "rowid",
            "text",
            "sender",
            "sender_handle",
            "date_unix",
            "date_str",
            "chat",
        }.issubset(m)


def test_fetch_burst_context_only_returns_target_chat(mirror):
    """Messages from other chats in the same time window are excluded."""
    base = 1_700_000_000.0
    _insert_msg(mirror, 1, "first chat", base - 60, chat_id=1)
    _insert_msg(mirror, 2, "second chat", base - 60, chat_id=2)
    mirror.commit()

    out = bursts.fetch_burst_context(1, before_ts=base, lookback_min=15)
    assert [m["rowid"] for m in out] == [1]
    assert out[0]["chat_id"] == 1


def test_fetch_burst_context_lookback_boundary(mirror):
    """The lower bound is INCLUSIVE; the upper bound is EXCLUSIVE."""
    base = 1_700_000_000.0
    lookback_min = 15
    # Exactly at the lower bound — INCLUDED.
    _insert_msg(mirror, 1, "lower bound", base - lookback_min * 60)
    # One second after the lower bound — INCLUDED.
    _insert_msg(mirror, 2, "just inside", base - lookback_min * 60 + 1)
    # Exactly at before_ts — EXCLUDED.
    _insert_msg(mirror, 3, "upper bound", base)
    # One second before the lower bound — EXCLUDED.
    _insert_msg(mirror, 4, "just outside", base - lookback_min * 60 - 1)
    mirror.commit()

    out = bursts.fetch_burst_context(1, before_ts=base, lookback_min=lookback_min)
    rowids = sorted(m["rowid"] for m in out)
    assert rowids == [1, 2]


def test_fetch_burst_context_includes_outbound_messages_as_context(mirror):
    """Both sides ground extraction, but outgoing rows can never trigger."""
    base = 1_700_000_000.0
    _insert_msg(mirror, 1, "from contact", base - 60, is_from_me=0)
    _insert_msg(mirror, 2, "from me", base - 30, is_from_me=1)
    mirror.commit()

    out = bursts.fetch_burst_context(1, before_ts=base, lookback_min=15)
    assert [m["rowid"] for m in out] == [1, 2]
    assert all(m["is_context"] is True for m in out)
    assert out[1]["sender"] == "Me"


def test_fetch_burst_context_empty_when_chat_id_none(mirror):
    """A None chat_id short-circuits without raising."""
    out = bursts.fetch_burst_context(None, before_ts=1_700_000_000.0)
    assert out == []


@pytest.mark.parametrize("lookback", [-1, float("nan"), float("inf"), True])
def test_fetch_burst_context_rejects_invalid_lookback(mirror, lookback):
    with pytest.raises(ValueError, match="lookback_min"):
        bursts.fetch_burst_context(1, before_ts=1_700_000_000.0, lookback_min=lookback)


@pytest.mark.parametrize("before", [float("nan"), float("inf"), True])
def test_fetch_burst_context_rejects_invalid_before_timestamp(mirror, before):
    with pytest.raises(ValueError, match="before_ts"):
        bursts.fetch_burst_context(1, before_ts=before)


def test_fetch_burst_context_returns_empty_when_no_matches(mirror):
    """Nothing in the window → empty list (no error)."""
    out = bursts.fetch_burst_context(1, before_ts=1_700_000_000.0)
    assert out == []


def test_fetch_burst_context_propagates_sanitized_db_errors(monkeypatch):
    """A DB error aborts the scan without exposing the provider message."""

    class _BoomConn:
        def execute(self, *_a, **_k):
            raise sqlite3.OperationalError("simulated lock failure")

    monkeypatch.setattr(db, "get_conn", lambda *a, **k: _BoomConn())

    with pytest.raises(RuntimeError, match="burst context read failed") as exc:
        bursts.fetch_burst_context(1, before_ts=1_700_000_000.0)

    assert "simulated lock failure" not in str(exc.value)


def test_fetch_burst_context_propagates_contact_lookup_failure(mirror, monkeypatch):
    """Identity read errors cannot silently produce incomplete context."""
    base = 1_700_000_000.0
    _insert_msg(mirror, 1, "hi", base - 60, sender="+15551112222")
    mirror.commit()

    def _broken(_conn, _rows):
        raise sqlite3.OperationalError("no contacts table")

    monkeypatch.setattr(bursts, "contact_names_for_rows", _broken)
    with pytest.raises(
        RuntimeError,
        match="burst context identity read failed",
    ) as exc:
        bursts.fetch_burst_context(1, before_ts=base, lookback_min=15)

    assert "no contacts table" not in str(exc.value)


def test_fetch_burst_context_keeps_nearest_bounded_window(
    mirror,
    monkeypatch,
):
    base = 1_700_000_000.0
    for rowid in range(1, 6):
        _insert_msg(
            mirror,
            rowid,
            f"context {rowid}",
            base - (6 - rowid) * 60,
        )
    mirror.commit()
    monkeypatch.setattr(config, "ACTION_CONTEXT_MAX_MESSAGES", 2)

    out = bursts.fetch_burst_context(1, before_ts=base, lookback_min=15)

    assert [message["rowid"] for message in out] == [4, 5]
    assert all(message["context_truncated"] is True for message in out)


def test_fetch_burst_context_leaves_out_tapbacks_and_unsent_messages(mirror):
    """Neither is something a person said; both stay out of prompts and excerpts."""
    base = 1_700_000_000.0
    _insert_msg(mirror, 1, "dinner at 7?", base - 300)
    _insert_msg(
        mirror,
        2,
        "Contact A reacted (loved) to: 'dinner at 7?'",
        base - 240,
        associated_message_guid="g-1",
        associated_message_type=2000,
    )
    _insert_msg(
        mirror,
        3,
        "Contact A removed reaction (loved) from: 'dinner at 7?'",
        base - 200,
        associated_message_guid="g-1",
        associated_message_type=3000,
    )
    _insert_msg(mirror, 4, "[unsent]", base - 180, date_retracted=700_000_000_000_000_000)
    # A threaded reply carries a parent GUID but is ordinary conversation.
    _insert_msg(
        mirror, 5, "yes, see you then", base - 120, associated_message_guid="g-1", is_from_me=1
    )
    _insert_msg(mirror, 6, "edited but kept", base - 60, date_edited=700_000_000_000_000_000)
    mirror.commit()

    out = bursts.fetch_burst_context(1, before_ts=base, lookback_min=15)

    assert [m["rowid"] for m in out] == [1, 5, 6]


def test_filtered_rows_do_not_use_up_the_context_limit(mirror, monkeypatch):
    base = 1_700_000_000.0
    monkeypatch.setattr(config, "ACTION_CONTEXT_MAX_MESSAGES", 2)
    _insert_msg(mirror, 1, "first", base - 300)
    _insert_msg(mirror, 2, "second", base - 240)
    for rowid in (3, 4, 5):
        _insert_msg(
            mirror,
            rowid,
            "Contact A reacted (liked) to: 'second'",
            base - 100 + rowid,
            associated_message_guid="g-2",
            associated_message_type=2001,
        )
    mirror.commit()

    out = bursts.fetch_burst_context(1, before_ts=base, lookback_min=15)

    assert [m["rowid"] for m in out] == [1, 2]
    assert "context_truncated" not in out[0]


def test_through_ts_adds_the_messages_inside_and_after_the_burst(mirror):
    base = 1_700_000_000.0
    _insert_msg(mirror, 1, "before", base - 60)
    _insert_msg(mirror, 2, "first trigger", base)
    _insert_msg(mirror, 3, "my reply between them", base + 60, is_from_me=1)
    _insert_msg(mirror, 4, "last trigger", base + 120)
    _insert_msg(mirror, 5, "my reply after them", base + 180, is_from_me=1)
    _insert_msg(mirror, 6, "last moment inside", base + 120 + 15 * 60 - 1)
    _insert_msg(mirror, 7, "first moment outside", base + 120 + 15 * 60)
    _insert_msg(mirror, 8, "another chat", base + 60, chat_id=2)
    mirror.commit()

    out = bursts.fetch_burst_context(
        1, before_ts=base, lookback_min=15, through_ts=base + 120, exclude_rowids=[2, 4]
    )

    assert [m["rowid"] for m in out] == [1, 3, 5, 6]
    assert all(m["is_context"] for m in out)


def test_through_ts_keeps_the_messages_nearest_to_the_burst(mirror, monkeypatch):
    base = 1_700_000_000.0
    monkeypatch.setattr(config, "ACTION_CONTEXT_MAX_MESSAGES", 3)
    _insert_msg(mirror, 1, "far before", base - 200)
    _insert_msg(mirror, 2, "near before", base - 50)
    _insert_msg(mirror, 3, "inside", base + 60)
    _insert_msg(mirror, 4, "near after", base + 120 + 40)
    _insert_msg(mirror, 5, "far after", base + 120 + 100)
    mirror.commit()

    out = bursts.fetch_burst_context(1, before_ts=base, through_ts=base + 120)

    assert [m["rowid"] for m in out] == [2, 3, 4]
    assert all(m["context_truncated"] for m in out)


@pytest.mark.parametrize("through", [float("nan"), float("inf"), "soon", True])
def test_fetch_burst_context_rejects_invalid_through_timestamp(mirror, through):
    with pytest.raises(ValueError, match="through_ts"):
        bursts.fetch_burst_context(1, before_ts=1_700_000_000.0, through_ts=through)
