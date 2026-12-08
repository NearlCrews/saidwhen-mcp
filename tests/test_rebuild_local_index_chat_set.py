"""``--rebuild-local-index`` rebuilds every chat that has mirrored messages.

Sync chunks a message whose chat has no ``chats`` row; the rebuild used to
enumerate ``chats`` and silently drop those chunks.
"""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import sync
from saidwhen.store import db


def test_rebuild_local_index_keeps_chats_without_a_chat_row(mirror):
    for rowid, chat_id in ((1, 1), (2, 7)):
        db.upsert_messages(
            mirror,
            [
                {
                    "rowid": rowid,
                    "guid": f"guid-{rowid}",
                    "date_unix": 1_700_000_000.0 + rowid,
                    "sender_handle": "+15551234567",
                    "is_from_me": 0,
                    "text": f"message {rowid}",
                    "chat_id": chat_id,
                }
            ],
        )
    db.upsert_chat(mirror, 1, "chat-guid", "Family", "+15551234567")
    sync._upsert_chunk_stream(mirror, sync._chat_chunk_stream(mirror, 7, {}))
    mirror.commit()
    assert db.count_unregenerable_chunks(mirror) == 0

    messages, chunks = sync.rebuild_local_index()

    assert (messages, chunks) == (2, 2)
    assert [row[0] for row in mirror.execute("SELECT chat_id FROM chunks ORDER BY chat_id")] == [
        1,
        7,
    ]


def test_failed_rebuild_rolls_back_every_step(mirror, monkeypatch):
    """A failure after the full-text rebuild must not leave half a rebuild committed."""
    db.upsert_chat(mirror, 1, "chat-guid", "Family", "+15551234567")
    db.upsert_messages(
        mirror,
        [
            {
                "rowid": 1,
                "guid": "guid-1",
                "date_unix": 1_700_000_001.0,
                "sender_handle": "+15551234567",
                "is_from_me": 0,
                "text": "message 1",
                "chat_id": 1,
            }
        ],
    )
    sync._upsert_chunk_stream(mirror, sync._chat_chunk_stream(mirror, 1, {}))
    mirror.execute("UPDATE chunks SET document='chunk text before the rebuild'")
    db.queue_chunk_rebuilds(mirror, [1], reason="test")
    mirror.commit()
    before = [tuple(row) for row in mirror.execute("SELECT chunk_id,document FROM chunks")]
    put_state = db.put_integration_state

    def failing_put(conn, key, value):
        if key == "local_index_rebuild":
            raise sqlite3.OperationalError("disk I/O error")
        put_state(conn, key, value)

    monkeypatch.setattr(db, "put_integration_state", failing_put)

    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        sync.rebuild_local_index()

    assert not mirror.in_transaction
    assert [tuple(row) for row in mirror.execute("SELECT chunk_id,document FROM chunks")] == before
    assert db.has_pending_chunk_rebuilds(mirror)
    assert sync._read_semantic_health(mirror) is None
    assert db.get_integration_state_row(mirror, "local_index_rebuild") is None
    assert db.fts_check_age(mirror) is None


def test_fts_rebuild_commits_unless_told_otherwise(mirror):
    db.rebuild_fts(mirror, commit=False)
    assert mirror.in_transaction
    mirror.rollback()
    assert db.fts_check_age(mirror) is None

    db.rebuild_fts(mirror)
    assert not mirror.in_transaction
    assert db.fts_check_age(mirror) is not None
