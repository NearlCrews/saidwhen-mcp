"""``--rebuild-local-index`` rebuilds every chat that has mirrored messages.

Sync chunks a message whose chat has no ``chats`` row; the rebuild used to
enumerate ``chats`` and silently drop those chunks.
"""

from __future__ import annotations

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
