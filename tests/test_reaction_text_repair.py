"""Migration v24 repairs reaction text that earlier syncs stored.

In a direct chat the owner's reactions named the other person, and a reaction
kept quoting a message after it was unsent.
"""

from __future__ import annotations

import pytest

from saidwhen import sync
from saidwhen.store import db
from tests._helpers import mirror_message, mirror_texts

_HANDLE = "+15551234567"
_KEPT, _UNSENT, _MISSING = "guid-1", "guid-2", "guid-gone"

# rowid: (chat, from the owner, sender handle, parent, stored text, expected text)
_REACTIONS: dict[int, tuple[int, int, str | None, str, str, str]] = {
    10: (1, 1, _HANDLE, _KEPT, "{h} reacted (loved) to: 'plan'", "Me reacted (loved) to: 'plan'"),
    11: (1, 1, _HANDLE, _KEPT, "{h} removed reaction (liked)", "Me removed reaction (liked)"),
    12: (1, 0, _HANDLE, f"p:0/{_UNSENT}", "{h} reacted (loved) to: 'oops'", "{h} reacted (loved)"),
    13: (
        1,
        1,
        _HANDLE,
        f"p:1/{_UNSENT}",
        "{h} reacted (liked) to: 'a) to: b'",
        "Me reacted (liked)",
    ),
    14: (1, 1, None, _UNSENT, "Me reacted (🎉) to: 'oops'", "Me reacted (🎉)"),
    # Chat 2 holds only reactions that are already right.
    20: (2, 0, _HANDLE, _KEPT, "{h} reacted (loved) to: 'plan'", "{h} reacted (loved) to: 'plan'"),
    21: (2, 1, _HANDLE, _KEPT, "Me reacted (loved) to: 'plan'", "Me reacted (loved) to: 'plan'"),
    22: (2, 0, _HANDLE, _MISSING, "{h} reacted (loved) to: 'old'", "{h} reacted (loved) to: 'old'"),
    23: (2, 0, _HANDLE, _UNSENT, "Loved (it) to: 'oops'", "Loved (it) to: 'oops'"),
}


@pytest.fixture
def stored(mirror):
    for chat_id in (1, 2, 3):
        db.upsert_chat(mirror, chat_id, f"chat-{chat_id}", "", _HANDLE)
    messages = [
        mirror_message(1, "plan", guid=_KEPT),
        mirror_message(2, "[unsent]", guid=_UNSENT, date_retracted=1),
        # Ordinary text that only looks like a reaction.
        mirror_message(
            3, f"{_HANDLE} reacted (loved) to: 'x'", chat_id=3, is_from_me=1, sender_handle=_HANDLE
        ),
    ]
    for rowid, (chat_id, is_from_me, handle, parent, text, _expected) in _REACTIONS.items():
        messages.append(
            mirror_message(
                rowid,
                text.format(h=_HANDLE),
                guid=f"guid-{rowid}",
                chat_id=chat_id,
                is_from_me=is_from_me,
                sender_handle=handle,
                associated_message_guid=parent,
                associated_message_type=3001 if "removed" in text else 2000,
            )
        )
    db.upsert_messages(mirror, messages)
    sync._rebuild_mirror_chunks_for_chats(mirror, [1, 2, 3])
    mirror.execute("DELETE FROM chunk_rebuild_queue")
    mirror.execute("PRAGMA user_version=23")
    mirror.commit()
    return mirror


def test_v24_repairs_only_wrong_senders_and_unsent_quotes(stored):
    before = mirror_texts(stored)

    db._run_migrations(stored)

    assert stored.execute("PRAGMA user_version").fetchone()[0] >= 24
    expected = {rowid: row[5].format(h=_HANDLE) for rowid, row in _REACTIONS.items()}
    assert mirror_texts(stored) == before | expected


def test_v24_updates_fts_and_queues_only_changed_chats(stored):
    db._run_migrations(stored)

    found = stored.execute(
        "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'oops' ORDER BY rowid"
    ).fetchall()
    assert [row[0] for row in found] == [23]
    stored.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
    assert db.pending_chunk_rebuild_chat_ids(stored) == [1]
    # A migration touches no chunk; the queued rebuild rewrites them.
    sync._rebuild_chats_and_clean_vectors(stored, [])
    documents = [row[0] for row in stored.execute("SELECT document FROM chunks WHERE chat_id=1")]
    assert documents
    assert not any("oops" in document for document in documents)


def test_v24_is_idempotent(stored):
    db._migrate_v24_repair_reaction_text(stored)
    repaired = mirror_texts(stored)
    stored.execute("DELETE FROM chunk_rebuild_queue")

    db._migrate_v24_repair_reaction_text(stored)

    assert mirror_texts(stored) == repaired
    assert db.pending_chunk_rebuild_chat_ids(stored) == []
