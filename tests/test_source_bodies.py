"""Message bodies that are missing, unreadable, malformed, or only a placeholder."""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import sync
from tests._chat_db_harness import (
    BASE_APPLE_NS,
    DAY_NS,
    HANDLE,
    add_messages,
    add_reaction,
    make_revision_sweep_due,
)

_EDITED_NS = BASE_APPLE_NS + 30 * DAY_NS


def _texts(mirror) -> dict[int, str]:
    return dict(mirror.execute("SELECT rowid,text FROM messages ORDER BY rowid").fetchall())


def _revise(path, rowid: int, **columns) -> None:
    assignments = ",".join(f"{column}=?" for column in columns)
    with sqlite3.connect(path) as source:
        source.execute(
            f"UPDATE message SET {assignments} WHERE ROWID=?", (*columns.values(), rowid)
        )


def _add_attachment(path, rowid: int) -> None:
    with sqlite3.connect(path) as source:
        source.execute("INSERT INTO attachment(ROWID,mime_type) VALUES(1,'image/png')")
        source.execute("INSERT INTO message_attachment_join VALUES(?,1)", (rowid,))


# --- an edit that leaves no body is an unsend ------------------------------


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("attributed_body", [None, b""])
def test_edit_that_leaves_no_body_is_an_unsend(mirror, chat_db, attributed_body, full):
    add_messages(chat_db, [1, 2])
    sync.sync()
    _revise(chat_db, 1, text=None, attributedBody=attributed_body, date_edited=_EDITED_NS)
    make_revision_sweep_due()

    sync.sync(full=full)

    assert _texts(mirror) == {1: "[unsent]", 2: "message 2"}
    # The stamp is what keeps an unsent message out of prompts and results.
    row = mirror.execute("SELECT date_retracted FROM messages WHERE rowid=1").fetchone()
    assert row[0] == _EDITED_NS
    assert (
        mirror.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH '\"message 1\"'"
        ).fetchone()[0]
        == 0
    )
    documents = [row[0] for row in mirror.execute("SELECT document FROM chunks")]
    assert not any("message 1" in document for document in documents)


def test_unreadable_edited_body_keeps_the_mirrored_text(mirror, chat_db):
    add_messages(chat_db, [1])
    sync.sync()
    _revise(chat_db, 1, text=None, attributedBody=b"\x04\x0b", date_edited=_EDITED_NS)
    make_revision_sweep_due()

    sync.sync()

    assert _texts(mirror) == {1: "message 1"}


def test_edited_message_with_an_attachment_and_no_text_is_not_an_unsend(mirror, chat_db):
    add_messages(chat_db, [1])
    _add_attachment(chat_db, 1)
    sync.sync()
    _revise(chat_db, 1, text=None, date_edited=_EDITED_NS)
    make_revision_sweep_due()

    sync.sync()

    assert _texts(mirror) == {1: "[image]"}


def test_unedited_row_without_a_body_is_still_not_mirrored(mirror, chat_db):
    add_messages(chat_db, [1, 2])
    _revise(chat_db, 1, text=None)

    sync.sync()

    assert _texts(mirror) == {2: "message 2"}


# --- attachment placeholders -----------------------------------------------


def test_attachment_placeholder_is_not_message_text(mirror, chat_db):
    add_messages(chat_db, [1, 2, 3])
    _revise(chat_db, 1, text="\ufffc")
    _revise(chat_db, 2, text="\ufffc")
    _add_attachment(chat_db, 2)
    _revise(chat_db, 3, text="\ufffcLunch menu ")

    sync.sync()

    assert _texts(mirror) == {2: "[image]", 3: "Lunch menu"}
    assert sync.load_state()["last_rowid"] == 3


# --- bytes that are not UTF-8 ----------------------------------------------


def test_one_malformed_body_does_not_stop_sync(mirror, chat_db):
    add_messages(chat_db, [1, 2])
    with sqlite3.connect(chat_db) as source:
        source.execute("UPDATE message SET text=CAST(X'6869ff' AS TEXT) WHERE ROWID=1")
    add_reaction(chat_db, 3, 1)
    sync.sync()
    # A later run reads the malformed parent through the separate lookup.
    add_reaction(chat_db, 4, 1)

    sync.sync()

    quoted = f"{HANDLE} reacted (loved) to: 'hi\ufffd'"
    assert _texts(mirror) == {1: "hi\ufffd", 2: "message 2", 3: quoted, 4: quoted}


def test_malformed_identity_still_stops_sync(mirror, chat_db):
    add_messages(chat_db, [1])
    with sqlite3.connect(chat_db) as source:
        source.execute("UPDATE message SET guid=CAST(X'6869ff' AS TEXT) WHERE ROWID=1")

    with pytest.raises(RuntimeError, match="message guid was not valid UTF-8"):
        sync.sync()

    assert _texts(mirror) == {}
