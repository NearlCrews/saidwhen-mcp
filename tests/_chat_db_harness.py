"""A minimal synthetic read-only chat.db for driving the real ``sync.sync()``."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from saidwhen import config, sync
from saidwhen.store import db

BASE_APPLE_NS = 700_000_000 * 10**9
DAY_NS = 86_400 * 10**9
# Offset that puts the next ROWID one minute after the previous message, in
# the same burst (and chunk) instead of a day later.
SAME_BURST_NS = -DAY_NS + 60 * 10**9
HANDLE = "+15551234567"


def create_chat_db(path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create one chat with one participant and point sync at it."""
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE chat (guid TEXT, display_name TEXT);
            CREATE TABLE handle (id TEXT);
            CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
            CREATE TABLE message (
                guid TEXT, date INTEGER, is_from_me INTEGER, text TEXT,
                service TEXT, date_edited INTEGER, date_retracted INTEGER,
                associated_message_guid TEXT, associated_message_type INTEGER,
                expressive_send_style_id TEXT, handle_id INTEGER,
                attributedBody BLOB
            );
            CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
            CREATE TABLE message_attachment_join (message_id INTEGER, attachment_id INTEGER);
            CREATE TABLE attachment (mime_type TEXT);
            INSERT INTO chat(ROWID,guid,display_name) VALUES(1,'chat-guid','Family');
            """
        )
    add_handle(path, 1, HANDLE)
    monkeypatch.setattr(config, "CHAT_DB", path)
    monkeypatch.setattr(db, "_load_apple_contacts", db.ProviderSnapshot)
    monkeypatch.setattr(db, "_load_google_contacts", db.ProviderSnapshot)
    return path


def open_chat_db(path: Path) -> sqlite3.Connection:
    """Open the synthetic chat.db with name-addressable rows, as sync does."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def add_messages(path: Path, rowids: list[int], *, offset_ns: int = 0) -> None:
    """Add one message per ROWID, a day apart unless ``offset_ns`` shifts it."""
    with sqlite3.connect(path) as conn:
        for rowid in rowids:
            conn.execute(
                "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id) "
                "VALUES(?,?,?,0,?,'iMessage',1)",
                (
                    rowid,
                    f"guid-{rowid}",
                    BASE_APPLE_NS + rowid * DAY_NS + offset_ns,
                    f"message {rowid}",
                ),
            )
            conn.execute(
                "INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,?)",
                (rowid,),
            )


def add_chat(
    path: Path, chat_id: int, display_name: str, *, handle_ids: tuple[int, ...] = (1,)
) -> None:
    """Add another chat sharing the default participant."""
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO chat(ROWID,guid,display_name) VALUES(?,?,?)",
            (chat_id, f"chat-guid-{chat_id}", display_name),
        )
        conn.executemany(
            "INSERT INTO chat_handle_join(chat_id,handle_id) VALUES(?,?)",
            ((chat_id, handle_id) for handle_id in handle_ids),
        )


def add_handle(path: Path, rowid: int, address: str, *, chat_id: int = 1) -> None:
    """Add a handle and make it a participant of one chat."""
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO handle(ROWID,id) VALUES(?,?)", (rowid, address))
        conn.execute(
            "INSERT INTO chat_handle_join(chat_id,handle_id) VALUES(?,?)", (chat_id, rowid)
        )


def join_message(path: Path, chat_id: int, rowid: int) -> None:
    """Add a second ``chat_message_join`` row for an existing message."""
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO chat_message_join(chat_id,message_id) VALUES(?,?)",
            (chat_id, rowid),
        )


def add_reaction(
    path: Path,
    rowid: int,
    parent_rowid: int,
    *,
    reaction_type: int = 2000,
    is_from_me: int = 0,
    text: str | None = None,
) -> None:
    """Add a tapback on one message, stored under the chat's other participant."""
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id,"
            "associated_message_guid,associated_message_type) VALUES(?,?,?,?,?,'iMessage',1,?,?)",
            (
                rowid,
                f"guid-{rowid}",
                BASE_APPLE_NS + rowid * DAY_NS,
                is_from_me,
                text,
                f"p:0/guid-{parent_rowid}",
                reaction_type,
            ),
        )
        conn.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,?)", (rowid,))


def make_revision_sweep_due() -> None:
    """Let the next routine sync recheck every row, not only recent ones."""
    sync.save_state(sync.load_state() | {"last_revision_sweep_unix": 0.0})


def stamp_edit(path: Path, rowid: int, *, date_edited_ns: int) -> None:
    """Record a native edit stamp on one source message."""
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE message SET date_edited=? WHERE ROWID=?", (date_edited_ns, rowid))
