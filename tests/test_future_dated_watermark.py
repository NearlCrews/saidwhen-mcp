"""A future-dated message cannot move sync's revision overlap window past "now".

``last_message_unix`` anchors the revision scan. Left unclamped, one message
dated years ahead would hide edits of older rows until the periodic sweep.
"""

from __future__ import annotations

import sqlite3
import time

from saidwhen import config, sync
from tests._chat_db_harness import add_messages


def _apple_ns(unix_seconds: float) -> int:
    return int((unix_seconds - config.APPLE_EPOCH_OFFSET) * 10**9)


def test_future_dated_message_does_not_hide_later_edits_of_older_rows(mirror, chat_db):
    now = time.time()
    dates = {1: now - 3600, 2: now + 10 * 365 * 86_400, 3: now - 60}
    with sqlite3.connect(chat_db) as conn:
        for rowid, date_unix in dates.items():
            conn.execute(
                "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id) "
                "VALUES(?,?,?,0,?,'iMessage',1)",
                (rowid, f"guid-{rowid}", _apple_ns(date_unix), f"message {rowid}"),
            )
            conn.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,?)", (rowid,))
    sync.sync()
    with sqlite3.connect(chat_db) as conn:
        conn.execute(
            "UPDATE message SET text='edited',date_edited=? WHERE ROWID=1",
            (_apple_ns(now),),
        )

    sync.sync()

    assert mirror.execute("SELECT text FROM messages WHERE rowid=1").fetchone()[0] == "edited"


def test_edit_stamped_in_the_future_does_not_hide_later_edits(mirror, chat_db):
    now = time.time()
    with sqlite3.connect(chat_db) as conn:
        for rowid in (1, 2):
            conn.execute(
                "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id) "
                "VALUES(?,?,?,0,?,'iMessage',1)",
                (rowid, f"guid-{rowid}", _apple_ns(now - 3600), f"message {rowid}"),
            )
            conn.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,?)", (rowid,))
        conn.execute(
            "UPDATE message SET date_edited=? WHERE ROWID=1", (_apple_ns(now + 400 * 86_400),)
        )
    sync.sync()
    with sqlite3.connect(chat_db) as conn:
        conn.execute(
            "UPDATE message SET text='edited',date_edited=? WHERE ROWID=2", (_apple_ns(now),)
        )

    sync.sync()

    assert mirror.execute("SELECT text FROM messages WHERE rowid=2").fetchone()[0] == "edited"


def test_sweep_stamped_in_the_future_does_not_postpone_the_next_one(mirror, chat_db):
    """The clock was ahead when the last sweep ran and has been corrected since."""
    add_messages(chat_db, [1])
    sync.sync()
    ahead = time.time() + 90 * 86_400
    sync.save_state(sync.load_state() | {"last_revision_sweep_unix": ahead})
    with sqlite3.connect(chat_db) as conn:
        conn.execute("UPDATE message SET text='edited',date_edited=1 WHERE ROWID=1")

    sync.sync()

    assert mirror.execute("SELECT text FROM messages WHERE rowid=1").fetchone()[0] == "edited"
    assert sync.load_state()["last_revision_sweep_unix"] < ahead
