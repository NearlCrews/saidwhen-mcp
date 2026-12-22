"""Duplicate ``(chat_id, chunk_index)`` chunks: prevention and v17 repair.

Before the fix, a chat rename synced together with a new message rebuilt the
chat from index 0 while deleting only the tail, leaving old-header copies of
earlier chunks beside their new-header replacements. These tests drive the
real ``sync.sync()`` path against a synthetic read-only chat.db.
"""

from __future__ import annotations

import sqlite3

from saidwhen import sync
from saidwhen.store import db
from tests._chat_db_harness import HANDLE, add_messages
from tests._helpers import build_chunks


def _duplicate_groups(mirror) -> list[tuple[int, int]]:
    return [
        (row[0], row[1])
        for row in mirror.execute(
            "SELECT chat_id,chunk_index FROM chunks GROUP BY chat_id,chunk_index HAVING COUNT(*)>1"
        )
    ]


def _chunk_state(mirror) -> dict[str, tuple[int, str, int]]:
    return {
        row["chunk_id"]: (row["chunk_index"], row["document"], row["embedded"])
        for row in mirror.execute("SELECT chunk_id,chunk_index,document,embedded FROM chunks")
    }


def test_rename_with_new_message_in_one_sync_never_duplicates_chunks(mirror, chat_db):
    add_messages(chat_db, [1, 2, 3])
    sync.sync()
    assert len(_chunk_state(mirror)) == 3

    with sqlite3.connect(chat_db) as conn:
        conn.execute("UPDATE chat SET display_name='Family Renamed' WHERE ROWID=1")
    add_messages(chat_db, [4])
    sync.sync()

    documents = [state[1] for state in _chunk_state(mirror).values()]
    assert _duplicate_groups(mirror) == []
    assert len(documents) == 4
    assert all(document.startswith("[Chat: Family Renamed |") for document in documents)


def test_v17_repair_removes_existing_duplicates_on_the_next_sync(mirror, chat_db):
    # History (rows 1-2) is chunked, then pruned from both the mirror and
    # chat.db, so only chunks remember it.
    add_messages(chat_db, [1, 2, 3, 4, 5])
    sync.sync()
    with sqlite3.connect(chat_db) as conn:
        conn.execute("DELETE FROM message WHERE ROWID IN (1,2)")
        conn.execute("DELETE FROM chat_message_join WHERE message_id IN (1,2)")
    mirror.execute("DELETE FROM messages WHERE rowid IN (1,2)")
    mirror.execute("UPDATE chunks SET embedded=1")
    history = {
        chunk_id: state
        for chunk_id, state in _chunk_state(mirror).items()
        if "message 1" in state[1] or "message 2" in state[1]
    }
    current = {
        chunk_id: state
        for chunk_id, state in _chunk_state(mirror).items()
        if chunk_id not in history
    }
    assert len(history) == 2
    assert len(current) == 3

    # Leftovers of the old bug: an old-header copy of each current chunk.
    current_messages = [
        dict(row)
        for row in mirror.execute(
            "SELECT rowid,date_unix,is_from_me,sender_handle,text FROM messages ORDER BY rowid"
        )
    ]
    stale_copies = build_chunks(
        current_messages,
        1,
        "Old Family Name",
        HANDLE,
        {},
        start_chunk_index=min(state[0] for state in current.values()),
    )
    db.upsert_chunks(mirror, stale_copies)
    mirror.execute("UPDATE chunks SET embedded=1")
    mirror.execute("PRAGMA user_version=16")
    mirror.commit()
    assert len(_duplicate_groups(mirror)) == 3

    db._run_migrations(mirror)

    assert mirror.execute("PRAGMA user_version").fetchone()[0] >= 17
    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]
    assert db.chunk_rebuild_deletion_floors(mirror) == {}

    sync.sync()

    state = _chunk_state(mirror)
    assert _duplicate_groups(mirror) == []
    assert not db.has_pending_chunk_rebuilds(mirror)
    # Current chunks keep their IDs and embedded flags; history survives.
    assert state == {**history, **current}


def test_v17_is_idempotent_and_keeps_existing_queue_floors(mirror):
    db.upsert_chat(mirror, 1, "guid-1", "Family", HANDLE)
    duplicate = {
        "chat_id": 1,
        "chunk_index": 0,
        "start_date_unix": 1.0,
        "end_date_unix": 1.0,
        "participants": HANDLE,
    }
    db.upsert_chunks(
        mirror,
        [
            {**duplicate, "chunk_id": "1_0_a", "document": "a"},
            {**duplicate, "chunk_id": "1_0_b", "document": "b"},
        ],
    )
    mirror.execute(
        "INSERT INTO chunk_rebuild_queue(chat_id,reason,queued_unix,deleted_from_unix) "
        "VALUES(1,'source_deletion',1.0,5.0)"
    )

    db._migrate_v17_queue_duplicate_chunk_chats(mirror)
    db._migrate_v17_queue_duplicate_chunk_chats(mirror)

    rows = mirror.execute("SELECT chat_id,reason,deleted_from_unix FROM chunk_rebuild_queue")
    assert [tuple(row) for row in rows] == [(1, "source_deletion", 5.0)]
