"""A sync with no source changes rewrites no chat, participant, or contact row.

``upsert_chat`` deleted and re-inserted every chat's participant rows on
every run, and ``upsert_contact`` rewrote every handle, even when nothing had
changed. An address reachable through two source handles (iMessage and SMS)
also flip-flopped its stored ``handle_id`` between runs.
"""

from __future__ import annotations

from saidwhen import sync
from saidwhen.store import db
from tests._chat_db_harness import HANDLE, add_chat, add_messages, open_chat_db


def test_unchanged_chats_are_not_rewritten(mirror, chat_db, monkeypatch):
    add_chat(chat_db, 2, "Work")
    with open_chat_db(chat_db) as source:
        sync._sync_chat_phase(mirror, source)
        mirror.commit()
        participants = mirror.execute(
            "SELECT chat_id,handle,rowid FROM chat_participants ORDER BY chat_id"
        ).fetchall()
        assert [(row[0], row[1]) for row in participants] == [(1, HANDLE), (2, HANDLE)]
        before = mirror.total_changes
        upserts: list[int] = []
        monkeypatch.setattr(db, "upsert_chat", lambda conn, chat_id, *rest: upserts.append(chat_id))

        chats = sync._sync_chat_phase(mirror, source)

    assert upserts == []
    assert mirror.total_changes == before
    assert [chat["_metadata_changed"] for chat in chats] == [False, False]
    assert (
        mirror.execute(
            "SELECT chat_id,handle,rowid FROM chat_participants ORDER BY chat_id"
        ).fetchall()
        == participants
    )


def test_renamed_chat_is_still_rewritten_and_queued(mirror, chat_db):
    with open_chat_db(chat_db) as source:
        sync._sync_chat_phase(mirror, source)
        mirror.commit()
        source.execute("UPDATE chat SET display_name='Renamed' WHERE ROWID=1")
        source.commit()

        chats = sync._sync_chat_phase(mirror, source)

    assert chats[0]["_metadata_changed"] is True
    assert (
        mirror.execute("SELECT display_name FROM chats WHERE chat_id=1").fetchone()[0] == "Renamed"
    )
    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]


def test_unchanged_contacts_are_not_rewritten(mirror, chat_db):
    add_messages(chat_db, [1])
    address_book = {HANDLE: "Pat Example"}
    with open_chat_db(chat_db) as source:
        sync._sync_contact_phase(mirror, address_book, source)
        mirror.commit()
        row = mirror.execute("SELECT display_name,handle_id FROM contacts").fetchone()
        assert (row[0], row[1]) == ("Pat Example", 1)
        before = mirror.total_changes

        sync._sync_contact_phase(mirror, address_book, source)

    assert mirror.total_changes == before


def test_address_with_two_source_handles_keeps_the_lowest_handle_id(mirror):
    db.upsert_contact(mirror, "+15551234567", "Pat", 7)
    db.upsert_contact(mirror, "+15551234567", "Pat", 3)
    assert mirror.execute("SELECT handle_id FROM contacts").fetchone()[0] == 3
    before = mirror.total_changes

    db.upsert_contact(mirror, "+15551234567", "Pat", 7)
    db.upsert_contact(mirror, "+15551234567", "Pat", 3)
    db.upsert_contact(mirror, "+15551234567", "Pat")

    assert mirror.execute("SELECT handle_id FROM contacts").fetchone()[0] == 3
    assert mirror.total_changes == before


def test_contact_upsert_still_fills_placeholders_and_moves_handles(mirror):
    db.upsert_contact(mirror, "+15551234567", "+15551234567")
    db.upsert_contact(mirror, "+15551234567", "Pat", 2)
    db.upsert_contact(mirror, "other@example.com", "Other", 2)

    rows = {
        row["address"]: (row["display_name"], row["handle_id"])
        for row in mirror.execute("SELECT address,display_name,handle_id FROM contacts")
    }
    assert rows == {"+15551234567": ("Pat", None), "other@example.com": ("Other", 2)}
