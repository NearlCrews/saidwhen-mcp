"""Source rows the mirror does not store still move the ROWID watermark.

Content-less rows (reserved-range reactions sync cannot verbalize, blank
bodies) and rows whose date Python cannot represent are read on every sync
but never mirrored. They used to leave ``last_rowid`` behind, so the tail of
``message`` after the last mirrored row was decoded again every 15 minutes.
Undatable rows also used to be upserted and then crash chunk rebuilds.
"""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import config, sync
from tests._chat_db_harness import (
    BASE_APPLE_NS,
    DAY_NS,
    add_messages,
    make_revision_sweep_due,
    open_chat_db,
)


def _add_source_row(path, rowid: int, **columns) -> None:
    values = {
        "guid": f"guid-{rowid}",
        "date": BASE_APPLE_NS + rowid * DAY_NS,
        "is_from_me": 0,
        "service": "iMessage",
        "handle_id": 1,
    }
    values.update(columns)
    names = ",".join(values)
    with sqlite3.connect(path) as conn:
        conn.execute(
            f"INSERT INTO message(ROWID,{names}) VALUES(?,{','.join('?' * len(values))})",
            (rowid, *values.values()),
        )
        conn.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,?)", (rowid,))


def _chunk_rows(mirror) -> dict[str, int]:
    return {row[0]: row[1] for row in mirror.execute("SELECT chunk_id,rowid FROM chunks")}


def test_dropped_tail_rows_advance_the_watermark_once(mirror, chat_db, capsys):
    add_messages(chat_db, [1, 2, 3])
    _add_source_row(
        chat_db, 4, text=None, associated_message_guid="guid-3", associated_message_type=2010
    )
    _add_source_row(chat_db, 5, text="   ")
    sync.sync()
    assert sync.load_state()["last_rowid"] == 5
    assert [row[0] for row in mirror.execute("SELECT rowid FROM messages ORDER BY rowid")] == [
        1,
        2,
        3,
    ]
    chunks = _chunk_rows(mirror)
    capsys.readouterr()

    sync.sync()

    assert "No new messages — skipping chunking" in capsys.readouterr().out
    assert _chunk_rows(mirror) == chunks


def test_a_run_that_only_sees_dropped_rows_saves_the_watermark_without_rebuilding(
    mirror, chat_db, capsys
):
    add_messages(chat_db, [1, 2])
    sync.sync()
    chunks = _chunk_rows(mirror)
    _add_source_row(
        chat_db, 3, text=None, associated_message_guid="guid-2", associated_message_type=3010
    )
    capsys.readouterr()

    sync.sync()

    out = capsys.readouterr().out
    assert "  Chunks: 0 written, 0 removed\n" in out
    assert sync.load_state()["last_rowid"] == 3
    assert _chunk_rows(mirror) == chunks


def test_full_sync_folds_dropped_rows_into_its_watermark(mirror, chat_db):
    add_messages(chat_db, [1, 2])
    _add_source_row(chat_db, 3, text="\t\n")

    sync.sync(full=True)

    state = sync.load_state()
    assert state["last_rowid"] == 3
    assert state["last_message_unix"] == config.apple_to_unix(BASE_APPLE_NS + 3 * DAY_NS)


def test_rows_with_unrepresentable_dates_are_skipped_counted_and_logged(mirror, chat_db, capsys):
    add_messages(chat_db, [1, 2])
    _add_source_row(chat_db, 3, text="far future", date=1e28)
    _add_source_row(chat_db, 4, text="far past", date=-(2**63))
    _add_source_row(chat_db, 5, text="not a number", date="yesterday")
    _add_source_row(chat_db, 6, text="after them")

    sync.sync()

    err = capsys.readouterr().err
    assert "Skipped 3 source messages whose date cannot be represented" in err
    rows = [row[0] for row in mirror.execute("SELECT rowid FROM messages ORDER BY rowid")]
    assert rows == [1, 2, 6]
    state = sync.load_state()
    assert state["last_rowid"] == 6
    assert state["last_message_unix"] == config.apple_to_unix(BASE_APPLE_NS + 6 * DAY_NS)
    # An undatable row must not drag last_message_unix down to the epoch.
    assert state["last_message_unix"] > 0


@pytest.mark.parametrize(
    ("date_apple", "expected"),
    [
        (None, 0.0),
        (0, 0.0),
        (BASE_APPLE_NS, config.apple_to_unix(BASE_APPLE_NS)),
        (-100, config.APPLE_EPOCH_OFFSET - 100),  # renderable pre-1970 Unix time
        (True, None),
        ("1", None),
        (float("inf"), None),
        (10**21, None),
        (-(10**19), None),
    ],
)
def test_source_date_unix_range(date_apple, expected):
    assert sync._source_date_unix(date_apple) == expected


def test_whole_chat_rebuilds_include_rows_dated_before_the_epoch(mirror):
    from saidwhen.store import db

    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    db.upsert_messages(
        mirror,
        [
            {"rowid": 1, "guid": "a", "date_unix": -86_400.0, "chat_id": 1, "text": "before"},
            {"rowid": 2, "guid": "b", "date_unix": 100.0, "chat_id": 1, "text": "after"},
        ],
    )
    sync._rebuild_synced_chunks(mirror, [], {}, full=True)
    mirror.commit()

    documents = "\n".join(row[0] for row in mirror.execute("SELECT document FROM chunks"))

    assert "[1969-12-31 00:00] Unknown: before" in documents
    assert "[1970-01-01 00:01] Unknown: after" in documents


def test_builder_tolerates_an_archived_row_with_an_unrepresentable_date(mirror):
    from saidwhen.store import db

    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    db.upsert_messages(
        mirror,
        [
            {"rowid": 1, "guid": "a", "date_unix": 100.0, "chat_id": 1, "text": "fine"},
            {"rowid": 2, "guid": "b", "date_unix": 1e18, "chat_id": 1, "text": "undatable"},
        ],
    )

    messages, chunks = sync.rebuild_local_index()

    assert (messages, chunks) == (2, 1)
    (document,) = [row[0] for row in mirror.execute("SELECT document FROM chunks")]
    assert "fine" in document
    assert "undatable" not in document


def test_sweep_finds_a_row_completed_after_the_watermark_passed_it(mirror, chat_db):
    add_messages(chat_db, [1, 2, 3, 4])
    with sqlite3.connect(chat_db) as source:
        source.execute("UPDATE message SET text=NULL WHERE ROWID=2")
        source.execute("DELETE FROM chat_message_join WHERE message_id=3")
    sync.sync()
    # Messages fills both in without an edit stamp.
    with sqlite3.connect(chat_db) as source:
        source.execute("UPDATE message SET text='late body' WHERE ROWID=2")
        source.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,3)")
    make_revision_sweep_due()

    sync.sync()

    rows = mirror.execute("SELECT rowid,text,chat_id FROM messages ORDER BY rowid").fetchall()
    assert [tuple(row) for row in rows] == [
        (1, "message 1", 1),
        (2, "late body", 1),
        (3, "message 3", 1),
        (4, "message 4", 1),
    ]
    documents = [
        row[0] for row in mirror.execute("SELECT document FROM chunks ORDER BY chunk_index")
    ]
    assert [document.rsplit(": ", 1)[-1] for document in documents] == [row[1] for row in rows]
    assert sync.load_state()["last_rowid"] == 4


def test_sweep_recheck_skips_settled_and_purged_rows(mirror, chat_db, capsys):
    add_messages(chat_db, [1, 2, 5])
    _add_source_row(chat_db, 4, text="   ")
    sync.sync()
    cutoff = config.apple_to_unix(BASE_APPLE_NS + 3 * DAY_NS)
    sync.purge_before(cutoff)
    with open_chat_db(chat_db) as source:
        unsettled = sync._iter_unsettled_rowids(
            source, mirror, from_rowid=1, through_rowid=5, purge_cutoff=cutoff
        )
        assert list(unsettled) == [[4]]
    make_revision_sweep_due()
    capsys.readouterr()

    sync.sync()

    assert [row[0] for row in mirror.execute("SELECT rowid FROM messages")] == [5]
    assert "No new messages" in capsys.readouterr().out


def test_sweep_does_not_reimport_old_rows_into_kept_history(mirror, chat_db):
    """Old rows the mirror lacks may cover only part of a history chunk."""
    add_messages(chat_db, [1, 20])
    sync.sync()
    mirror.execute("DELETE FROM messages WHERE rowid=1")
    mirror.commit()
    chunks = _chunk_rows(mirror)
    make_revision_sweep_due()

    sync.sync()

    assert [row[0] for row in mirror.execute("SELECT rowid FROM messages")] == [20]
    assert _chunk_rows(mirror) == chunks
