"""A source GUID that reappears under a new ROWID is an identity conflict.

A restored or re-downloaded Messages database re-creates messages under new
ROWIDs. The archive still holds the old row, so the upsert used to fail on the
unique GUID index with an opaque ``IntegrityError`` on every run.
"""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import config, sync
from tests._chat_db_harness import BASE_APPLE_NS, DAY_NS, add_messages, create_chat_db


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


def _replace_chat_db(path, monkeypatch, *, rowids: list[int]) -> None:
    """Put another Mac's young Messages database in the archived one's place."""
    path.unlink()
    create_chat_db(path, monkeypatch)
    add_messages(path, rowids)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE chat SET guid='other-chat',display_name='Work'")
        conn.execute("UPDATE message SET guid='other-'||ROWID")


@pytest.mark.parametrize("full", [False, True])
def test_replaced_chat_db_with_lower_rowids_stops_before_any_write(
    mirror, chat_db, monkeypatch, full
):
    add_messages(chat_db, [1, 2, 3, 4, 5])
    sync.sync()
    before = list(mirror.iterdump())
    state = sync.load_state()
    _replace_chat_db(chat_db, monkeypatch, rowids=[1, 2])

    with pytest.raises(sync.SourceIdentityConflictError):
        sync.sync(full=full)

    assert list(mirror.iterdump()) == before
    assert sync.load_state() == state


def test_rewritten_chat_guid_is_not_a_replaced_chat_db(mirror, chat_db, capsys):
    add_messages(chat_db, [1, 2])
    sync.sync()
    with sqlite3.connect(chat_db) as conn:
        conn.execute("UPDATE chat SET guid='any;-;rewritten'")

    sync.sync()

    assert mirror.execute("SELECT guid FROM chats").fetchone()[0] == "any;-;rewritten"
    assert "could not confirm" not in capsys.readouterr().err


def test_source_that_cannot_be_compared_only_warns(mirror, chat_db, monkeypatch, capsys):
    add_messages(chat_db, [4, 5])
    sync.sync()
    _replace_chat_db(chat_db, monkeypatch, rowids=[1, 2])
    capsys.readouterr()

    sync.sync()

    assert "could not confirm that chat.db is the database" in capsys.readouterr().err


def test_purged_rows_are_not_expected_in_the_archive(mirror, chat_db, capsys):
    add_messages(chat_db, [1, 2, 3])
    sync.sync()
    sync.purge_before(config.apple_to_unix(BASE_APPLE_NS + 3 * DAY_NS))
    with sqlite3.connect(chat_db) as conn:
        conn.execute("DELETE FROM message WHERE ROWID=3")
    capsys.readouterr()

    sync.sync()

    assert "could not confirm" not in capsys.readouterr().err
