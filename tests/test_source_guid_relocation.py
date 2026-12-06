"""A source GUID that reappears under a new ROWID is an identity conflict.

A restored or re-downloaded Messages database re-creates messages under new
ROWIDs. The archive still holds the old row, so the upsert used to fail on the
unique GUID index with an opaque ``IntegrityError`` on every run.
"""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import sync
from tests._chat_db_harness import BASE_APPLE_NS, DAY_NS, add_messages


def _relocate_source_message(path, *, old_rowid: int, new_rowid: int) -> None:
    """Re-create one source message under a new ROWID, keeping its GUID."""
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM message WHERE ROWID=?", (old_rowid,))
        conn.execute("DELETE FROM chat_message_join WHERE message_id=?", (old_rowid,))
        conn.execute(
            "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id) "
            "VALUES(?,?,?,0,?,'iMessage',1)",
            (
                new_rowid,
                f"guid-{old_rowid}",
                BASE_APPLE_NS + old_rowid * DAY_NS,
                f"message {old_rowid}",
            ),
        )
        conn.execute(
            "INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,?)",
            (new_rowid,),
        )


@pytest.mark.parametrize("full", [False, True])
def test_guid_reappearing_under_a_new_rowid_is_an_identity_conflict(mirror, chat_db, full):
    add_messages(chat_db, [1, 2])
    sync.sync()
    before = mirror.execute("SELECT rowid,guid,text FROM messages ORDER BY rowid").fetchall()
    state = sync.load_state()
    _relocate_source_message(chat_db, old_rowid=2, new_rowid=3)

    with pytest.raises(sync.SourceIdentityConflictError, match="different ROWID"):
        sync.sync(full=full)

    after = mirror.execute("SELECT rowid,guid,text FROM messages ORDER BY rowid").fetchall()
    assert [tuple(row) for row in after] == [tuple(row) for row in before]
    assert sync.load_state() == state
