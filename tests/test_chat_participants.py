"""Exact-handle matching via the chat_participants junction table."""

from __future__ import annotations

import sqlite3

from saidwhen import sync
from saidwhen.store import db
from tests._chat_db_harness import add_handle, add_messages
from tests._helpers import mirror_message
from tests._provider_contacts import card, nth_address, refresh_with, use_providers

FORMER = nth_address(9)


def test_junction_populated_by_upsert_chat(mirror):
    db.upsert_chat(mirror, 1, "g1", "Group", "+15551112222,+15553334444")
    mirror.commit()
    rows = mirror.execute(
        "SELECT chat_id, handle FROM chat_participants ORDER BY handle"
    ).fetchall()
    assert [(r[0], r[1]) for r in rows] == [
        (1, "+15551112222"),
        (1, "+15553334444"),
    ]


def test_exact_handle_match_no_prefix_false_positives(mirror):
    """+15551212 must NOT match +15551212345 — the old LIKE bug."""
    db.upsert_chat(mirror, 1, "g1", "A", "+15551212")
    db.upsert_chat(mirror, 2, "g2", "B", "+15551212345")
    mirror.commit()
    assert db.chats_with_handles(mirror, ["+15551212"]) == [1]
    assert db.chats_with_handles(mirror, ["+15551212345"]) == [2]


def test_multiple_handles_union(mirror):
    db.upsert_chat(mirror, 1, "g1", "A", "+15551212")
    db.upsert_chat(mirror, 2, "g2", "B", "alice@example.com,+15559999")
    mirror.commit()
    got = db.chats_with_handles(mirror, ["alice@example.com", "+15551212"])
    assert sorted(got) == [1, 2]


def test_upsert_chat_updates_guid_and_replaces_participants(mirror):
    db.upsert_chat(mirror, 1, "old-guid", "Old", "+15551111111")
    db.upsert_chat(mirror, 1, "new-guid", "New", "+15552222222")
    chat = mirror.execute("SELECT * FROM chats WHERE chat_id=1").fetchone()
    assert dict(chat) == {
        "chat_id": 1,
        "guid": "new-guid",
        "display_name": "New",
        "participants": "+15552222222",
    }
    handles = mirror.execute("SELECT handle FROM chat_participants WHERE chat_id=1").fetchall()
    assert [row["handle"] for row in handles] == ["+15552222222"]


def test_rename_reaches_chats_a_former_participant_wrote_in(mirror, chat_db, monkeypatch):
    """Chunks name their senders, and a sender who left is no participant."""
    add_handle(chat_db, 2, FORMER)
    add_messages(chat_db, [1, 2])
    with sqlite3.connect(chat_db) as source:
        source.execute("UPDATE message SET handle_id=2 WHERE ROWID=1")
        source.execute("DELETE FROM chat_handle_join WHERE handle_id=2")
    sync.sync()
    assert db.chats_with_handles(mirror, [FORMER]) == []
    use_providers(monkeypatch, apple=[card("apple:icloud:1", "Alice Example", FORMER)])

    sync.main(["--refresh-names"])

    documents = [row[0] for row in mirror.execute("SELECT document FROM chunks ORDER BY rowid")]
    assert any(document.endswith("Alice Example: message 1") for document in documents)
    assert not any(FORMER in document for document in documents)


def test_refresh_that_dies_before_the_rebuild_leaves_that_chat_queued(mirror, monkeypatch):
    db.upsert_chat(mirror, 1, "g1", "Group", "+15551112222")
    db.upsert_contact(mirror, FORMER, FORMER)
    db.upsert_messages(mirror, [{**mirror_message(1, "hello"), "sender_handle": FORMER}])
    mirror.commit()

    refresh_with(mirror, monkeypatch, apple=[card("apple:icloud:1", "Alice Example", FORMER)])

    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]
