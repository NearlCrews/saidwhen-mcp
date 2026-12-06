"""Direct chat.db reads stay on the ROWID index and map each message once.

- A message joined to two chats used to yield one row per chat; the last row
  won, so ``chat_id`` could flip between syncs and rebuild both chats' chunks
  every run. It now maps to its lowest chat ROWID.
- The incremental query OR-ed the ROWID range with the edit/unsend predicate,
  which forced a full scan of ``message`` every run. New rows and revised rows
  are now two ROWID-range queries.
- Attachment metadata was one query per message; it is now batched.
"""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import config, sync
from tests._chat_db_harness import (
    BASE_APPLE_NS,
    DAY_NS,
    add_chat,
    add_messages,
    join_message,
    open_chat_db,
    stamp_edit,
)
from tests._helpers import fetch_messages_direct


def _plan(conn: sqlite3.Connection, query: str) -> list[str]:
    params = {
        "metadata_limit": 1,
        "text_limit": 1,
        "body_limit": 1,
        "since_rowid": 5,
        "since_edited": 1,
        "revision_scan_from_rowid": 3,
    }
    return [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {query}", params)]


class _CountingConnection:
    """Delegate to a connection while counting ``execute`` calls."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.executed = 0

    def execute(self, *args, **kwargs):
        self.executed += 1
        return self._conn.execute(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_message_in_two_chats_is_read_once_with_lowest_chat(chat_db):
    add_chat(chat_db, 2, "Work")
    add_messages(chat_db, [1, 2, 3])
    join_message(chat_db, chat_id=2, rowid=2)

    with open_chat_db(chat_db) as conn:
        rows = fetch_messages_direct(conn)

    assert [(row["rowid"], row["chat_id"]) for row in rows] == [(1, 1), (2, 1), (3, 1)]


def test_shared_message_does_not_churn_chunks_between_syncs(mirror, chat_db, capsys):
    add_chat(chat_db, 2, "Work")
    add_messages(chat_db, [1, 2, 3])
    join_message(chat_db, chat_id=2, rowid=2)
    # An edit stamp keeps row 2 inside the revision window of every sync.
    stamp_edit(chat_db, 2, date_edited_ns=BASE_APPLE_NS + 3 * DAY_NS)
    sync.sync()
    before = {row[0]: row[1] for row in mirror.execute("SELECT chunk_id,rowid FROM chunks")}
    assert mirror.execute("SELECT chat_id FROM messages WHERE rowid=2").fetchone()[0] == 1
    capsys.readouterr()

    sync.sync()

    assert "No new messages — skipping chunking" in capsys.readouterr().out
    assert mirror.execute("SELECT chat_id FROM messages WHERE rowid=2").fetchone()[0] == 1
    assert {row[0]: row[1] for row in mirror.execute("SELECT chunk_id,rowid FROM chunks")} == before


def test_new_rows_query_uses_the_rowid_index(chat_db):
    (new_rows_query,) = sync._direct_message_queries(0, 0)
    revised_query, _ = sync._direct_message_queries(5, 3)
    with open_chat_db(chat_db) as conn:
        new_plan = _plan(conn, new_rows_query)
        revised_plan = _plan(conn, revised_query)

    assert not any(step.split()[:2] == ["SCAN", "m"] for step in new_plan), new_plan
    assert any("SEARCH m USING INTEGER PRIMARY KEY (rowid>?)" in step for step in new_plan)
    assert not any(step.split()[:2] == ["SCAN", "m"] for step in revised_plan), revised_plan
    assert any(
        "SEARCH m USING INTEGER PRIMARY KEY (rowid>? AND rowid<?)" in step for step in revised_plan
    )


def test_full_and_sweep_runs_issue_only_the_queries_they_need():
    assert len(sync._direct_message_queries(0, 0)) == 1  # first/full sync
    assert len(sync._direct_message_queries(5, 0)) == 2  # sweep: every synced row
    assert len(sync._direct_message_queries(5, 6)) == 1  # nothing recent to recheck


@pytest.mark.parametrize(
    ("since_edited", "scan_from", "expected"),
    [
        (0, 0, [2, 4, 6, 7]),  # sweep: every edited row plus the new ones
        (BASE_APPLE_NS, 0, [4, 6, 7]),  # routine: only stamps past the watermark
        (BASE_APPLE_NS, 4, [4, 6, 7]),  # floor at the edited row keeps it
        (BASE_APPLE_NS, 5, [6, 7]),  # floor above it skips it until the sweep
    ],
)
def test_split_queries_return_the_combined_result_in_rowid_order(
    chat_db, since_edited, scan_from, expected
):
    add_messages(chat_db, [1, 2, 3, 4, 5, 6, 7])
    stamp_edit(chat_db, 2, date_edited_ns=BASE_APPLE_NS - 1)
    stamp_edit(chat_db, 4, date_edited_ns=BASE_APPLE_NS + 1)

    with open_chat_db(chat_db) as conn:
        batches = list(
            sync._iter_messages_direct(conn, 5, since_edited, revision_scan_from_rowid=scan_from)
        )

    assert [row["rowid"] for batch in batches for row in batch] == expected


def test_revision_floor_is_the_oldest_mirrored_message_in_the_window(mirror, monkeypatch):
    from saidwhen.store import db

    monkeypatch.setattr(config, "IMSG_REVISION_OVERLAP_HOURS", 1)
    db.upsert_messages(
        mirror,
        [
            {"rowid": 1, "guid": "a", "date_unix": 1_000.0, "chat_id": 1, "text": "x"},
            {"rowid": 2, "guid": "b", "date_unix": 2_000.0, "chat_id": 1, "text": "y"},
            {"rowid": 3, "guid": "c", "date_unix": 9_000.0, "chat_id": 1, "text": "z"},
        ],
    )

    floor = sync._revision_scan_floor_rowid(mirror, since_rowid=3, since_message_unix=5_000.0)

    assert floor == 2  # 5000 - 3600 = 1400: row 2 is the oldest inside the window
    assert sync._revision_scan_floor_rowid(mirror, since_rowid=3, since_message_unix=20_000.0) == 4
    assert sync._revision_scan_floor_rowid(mirror, since_rowid=0, since_message_unix=5_000.0) == 0


def _attachmentopen_chat_db(path) -> None:
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "INSERT INTO attachment(ROWID,mime_type) VALUES(?,?)",
            [(1, "image/png"), (2, "image/jpeg"), (3, None), (4, " "), (5, "video/mp4")],
        )
        conn.executemany(
            "INSERT INTO message_attachment_join(message_id,attachment_id) VALUES(?,?)",
            [(1, 1), (1, 2), (2, 3), (2, 4), (3, 5)],
        )


def test_attachment_metadata_is_batched_per_message_batch(chat_db, monkeypatch):
    add_messages(chat_db, [1, 2, 3, 4])
    _attachmentopen_chat_db(chat_db)
    monkeypatch.setattr(config, "CHAT_DB_READ_BATCH_SIZE", 2)
    with open_chat_db(chat_db) as raw:
        conn = _CountingConnection(raw)

        metadata = sync._fetch_direct_attachment_metadata(conn, {1, 2, 3})

    assert metadata == {
        1: (["image/jpeg", "image/png"], False),
        2: ([], True),
        3: (["video/mp4"], False),
    }
    assert conn.executed == 2  # ceil(3 / 2) lookups, not one per message


def test_attachment_metadata_fails_closed_on_missing_rows_and_item_limits(chat_db, monkeypatch):
    add_messages(chat_db, [1, 2, 3, 4])
    _attachmentopen_chat_db(chat_db)
    with open_chat_db(chat_db) as conn:
        with pytest.raises(RuntimeError, match="changed during the read"):
            sync._fetch_direct_attachment_metadata(conn, {1, 4})
        monkeypatch.setattr(sync, "_DIRECT_ATTACHMENT_MAX_ITEMS", 1)
        with pytest.raises(RuntimeError, match="item limit"):
            sync._fetch_direct_attachment_metadata(conn, {1})
        assert sync._fetch_direct_attachment_metadata(conn, {3}) == {3: (["video/mp4"], False)}


def test_attachment_markers_survive_the_batched_lookup(chat_db):
    add_messages(chat_db, [1, 2, 3])
    _attachmentopen_chat_db(chat_db)

    with open_chat_db(chat_db) as conn:
        rows = {row["rowid"]: row for row in fetch_messages_direct(conn)}

    assert rows[1]["text"] == "message 1 [image]"
    assert rows[2]["text"] == "message 2 [attachment]"
    assert rows[3]["text"] == "message 3 [video]"
