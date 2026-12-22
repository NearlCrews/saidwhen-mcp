"""What a mirrored reaction says: who reacted, and which text it may quote.

A reaction's mirrored text names its sender and quotes its parent, and it goes
into the chunks. In a direct chat Messages stores the other person's handle on
the owner's own reactions too. A quote is a copy of its parent's text, so it
has to go when the parent is unsent or purged.
"""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import config, sync
from tests._chat_db_harness import (
    BASE_APPLE_NS,
    DAY_NS,
    HANDLE,
    add_messages,
    add_reaction,
    make_revision_sweep_due,
)


def _text(mirror, rowid: int) -> str:
    return mirror.execute("SELECT text FROM messages WHERE rowid=?", (rowid,)).fetchone()[0]


def _copies(mirror, phrase: str) -> tuple[int, int]:
    """Count the FTS rows and the chunks that contain a phrase."""
    return (
        mirror.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH ?", (f'"{phrase}"',)
        ).fetchone()[0],
        mirror.execute(
            "SELECT COUNT(*) FROM chunks WHERE instr(document,?)>0", (phrase,)
        ).fetchone()[0],
    )


def _unsend(path, rowid: int) -> None:
    with sqlite3.connect(path) as source:
        source.execute(
            "UPDATE message SET text=NULL,date_retracted=? WHERE ROWID=?",
            (BASE_APPLE_NS + 30 * DAY_NS, rowid),
        )


@pytest.mark.parametrize(
    ("reaction_type", "action"),
    [(2000, "reacted (loved)"), (3001, "removed reaction (liked)")],
)
def test_the_owners_reaction_is_not_attributed_to_the_other_person(
    mirror, chat_db, reaction_type, action
):
    add_messages(chat_db, [1])
    add_reaction(chat_db, 2, 1, reaction_type=reaction_type, is_from_me=1)
    add_reaction(chat_db, 3, 1, reaction_type=reaction_type)

    sync.sync()

    assert _text(mirror, 2) == f"Me {action} to: 'message 1'"
    assert _text(mirror, 3) == f"{HANDLE} {action} to: 'message 1'"


def test_unsending_a_message_removes_its_text_from_stored_reactions(mirror, chat_db):
    add_messages(chat_db, [1, 2])
    add_reaction(chat_db, 3, 1)
    add_reaction(chat_db, 4, 2)
    sync.sync()
    assert _copies(mirror, "message 1") == (2, 2)
    _unsend(chat_db, 1)
    make_revision_sweep_due()

    sync.sync()

    assert _text(mirror, 3) == f"{HANDLE} reacted (loved)"
    assert _text(mirror, 4) == f"{HANDLE} reacted (loved) to: 'message 2'"
    assert _copies(mirror, "message 1") == (0, 0)


@pytest.mark.parametrize("full", [False, True])
def test_reaction_to_an_unsent_message_quotes_nothing(mirror, chat_db, full):
    add_messages(chat_db, [1])
    with sqlite3.connect(chat_db) as source:
        # Messages can leave the body in place beside the unsend stamp.
        source.execute("UPDATE message SET date_retracted=? WHERE ROWID=1", (BASE_APPLE_NS,))
    sync.sync()
    add_reaction(chat_db, 2, 1)

    sync.sync(full=full)

    assert _text(mirror, 2) == f"{HANDLE} reacted (loved)"


def test_purge_removes_purged_text_from_the_reactions_it_keeps(mirror, chat_db):
    add_messages(chat_db, [1, 5])
    add_reaction(chat_db, 6, 1)
    add_reaction(chat_db, 7, 5)
    sync.sync()

    sync.purge_before(config.apple_to_unix(BASE_APPLE_NS + 3 * DAY_NS))

    assert _text(mirror, 6) == f"{HANDLE} reacted (loved)"
    assert _text(mirror, 7) == f"{HANDLE} reacted (loved) to: 'message 5'"
    assert _copies(mirror, "message 1") == (0, 0)

    # chat.db still holds the purged message; nothing may quote it again.
    add_reaction(chat_db, 8, 1)
    sync.sync()
    sync.sync(full=True)

    assert _text(mirror, 6) == _text(mirror, 8) == f"{HANDLE} reacted (loved)"
    assert _copies(mirror, "message 1") == (0, 0)


def test_quote_outlives_a_parent_that_only_left_chat_db(mirror, chat_db):
    add_messages(chat_db, [1])
    add_reaction(chat_db, 2, 1)
    sync.sync()
    with sqlite3.connect(chat_db) as source:
        source.execute("DELETE FROM message WHERE ROWID=1")
    add_messages(chat_db, [3])
    make_revision_sweep_due()

    sync.sync()

    assert _text(mirror, 2) == f"{HANDLE} reacted (loved) to: 'message 1'"


def test_reaction_to_a_bare_attachment_does_not_quote_its_placeholder(mirror, chat_db):
    add_messages(chat_db, [1])
    with sqlite3.connect(chat_db) as source:
        source.execute("UPDATE message SET text=? WHERE ROWID=1", ("\ufffc",))
        source.execute("INSERT INTO attachment(ROWID,mime_type) VALUES(1,'image/png')")
        source.execute("INSERT INTO message_attachment_join VALUES(1,1)")
    sync.sync()
    add_reaction(chat_db, 2, 1)

    sync.sync()

    assert _text(mirror, 2) == f"{HANDLE} reacted (loved)"
