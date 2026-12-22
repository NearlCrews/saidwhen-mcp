"""Chunks older than every mirrored message are irreplaceable history.

Older mirrors pruned ``messages`` to a rolling window while ``chunks`` kept the
full history, and chat.db keeps only recent rows. Rebuilding such a chat from
``messages`` alone silently destroyed years of searchable history. Rebuilds
must preserve those chunks; only the explicit, opted-in local-index rebuild
may drop them.
"""

from __future__ import annotations

import sqlite3
import sys

import pytest

from saidwhen import config, sync
from saidwhen.store import db
from tests._chat_db_harness import (
    BASE_APPLE_NS,
    DAY_NS,
    add_chat,
    add_messages,
    make_revision_sweep_due,
)
from tests._helpers import (
    build_chunks,
    make_lance_store,
    mirror_message,
    pending_vector_deletions,
)

_DAY = 86_400.0
_PARTICIPANTS = "+15551234567"


def _message(rowid: int, date_unix: float, text: str, *, chat_id: int = 1) -> dict:
    return mirror_message(rowid, text, chat_id=chat_id, date_unix=date_unix)


HISTORY = [
    _message(1, 1_000.0, "history one"),
    _message(2, 1_000.0 + 10 * _DAY, "history two"),
]
CURRENT = [
    _message(3, 1_000.0 + 100 * _DAY, "current three"),
    _message(4, 1_000.0 + 101 * _DAY, "current four"),
]


def _seed(mirror, *, chat_id: int = 1, history=HISTORY, current=CURRENT) -> None:
    """Chunk the full history, then keep only the recent rows as messages."""
    history = [dict(message, chat_id=chat_id) for message in history]
    current = [dict(message, chat_id=chat_id) for message in current]
    db.upsert_chat(mirror, chat_id, f"guid-{chat_id}", "Family", _PARTICIPANTS)
    db.upsert_chunks(
        mirror,
        build_chunks([*history, *current], chat_id, "Family", _PARTICIPANTS, {}),
    )
    db.upsert_messages(mirror, current)
    mirror.execute("UPDATE chunks SET embedded=1")
    mirror.commit()


def _chunks(mirror, chat_id: int = 1) -> list[tuple[int, str, str, int]]:
    return [
        (row["chunk_index"], row["chunk_id"], row["document"].rsplit(": ", 1)[-1], row["embedded"])
        for row in mirror.execute(
            "SELECT chunk_index,chunk_id,document,embedded FROM chunks "
            "WHERE chat_id=? ORDER BY chunk_index",
            (chat_id,),
        )
    ]


def _history_rows(mirror, chat_id: int = 1) -> list[tuple[int, str, str, int]]:
    return [row for row in _chunks(mirror, chat_id) if row[2].startswith("history")]


def _assert_unique_indexes(mirror) -> None:
    duplicates = mirror.execute(
        "SELECT chat_id,chunk_index FROM chunks GROUP BY chat_id,chunk_index HAVING COUNT(*)>1"
    ).fetchall()
    assert duplicates == []


# --- --rebuild-local-index -------------------------------------------------


def test_local_index_rebuild_refuses_to_drop_history(mirror):
    _seed(mirror)
    before = _chunks(mirror)

    with pytest.raises(sync.ChunkHistoryLossError) as caught:
        sync.rebuild_local_index()

    assert caught.value.chunk_count == 2
    assert _chunks(mirror) == before


def test_local_index_rebuild_cli_reports_stable_error(mirror, monkeypatch, capsys):
    _seed(mirror)
    monkeypatch.setattr(sys, "argv", ["saidwhen-sync", "--rebuild-local-index"])

    assert sync._entrypoint() == 1

    captured = capsys.readouterr()
    assert "ERROR [chunk_history_loss]: 2 indexed chunks" in captured.err
    assert "--allow-chunk-history-loss" in captured.err
    assert "history one" not in captured.err + captured.out
    assert str(config.DATA_DIR) not in captured.err


def test_local_index_rebuild_drops_history_only_when_explicitly_allowed(mirror):
    _seed(mirror)

    assert sync.main(["--rebuild-local-index", "--allow-chunk-history-loss"]) == 0

    assert [row[2] for row in _chunks(mirror)] == ["current three", "current four"]


def test_history_loss_flag_requires_local_index_rebuild():
    with pytest.raises(SystemExit) as caught:
        sync._parse_cli(["--full", "--allow-chunk-history-loss"])

    assert caught.value.code == 2


def test_local_index_rebuild_without_history_needs_no_flag(mirror):
    _seed(mirror, history=[])

    assert sync.rebuild_local_index() == (2, 2)


# --- per-chat rebuilds -----------------------------------------------------


def test_full_chat_rebuild_keeps_history_and_its_embeddings(mirror):
    _seed(mirror)
    history = _history_rows(mirror)
    # A header change (rename) replaces every regenerable chunk.
    mirror.execute("UPDATE chats SET display_name='Renamed' WHERE chat_id=1")
    mirror.commit()

    sync._rebuild_synced_chunks(mirror, [], {}, full=False, metadata_changed_chat_ids=[1])

    assert _history_rows(mirror) == history
    rebuilt = [row for row in _chunks(mirror) if row[2].startswith("current")]
    assert [row[2] for row in rebuilt] == ["current three", "current four"]
    assert min(row[0] for row in rebuilt) > max(row[0] for row in history)
    assert all(row[3] == 0 for row in rebuilt)
    _assert_unique_indexes(mirror)


def test_rename_with_new_message_replaces_every_regenerable_chunk(mirror):
    """A header change plus a new message must not leave old-header duplicates."""
    _seed(mirror, history=[])
    mirror.execute("UPDATE chats SET display_name='Renamed' WHERE chat_id=1")
    newest = _message(5, 1_000.0 + 102 * _DAY, "current five")
    db.upsert_messages(mirror, [newest])
    mirror.commit()

    sync._rebuild_synced_chunks(
        mirror,
        [{"chat_id": 1, "date_unix": newest["date_unix"]}],
        {},
        full=False,
        metadata_changed_chat_ids=[1],
    )

    documents = [row["document"] for row in mirror.execute("SELECT document FROM chunks")]
    assert len(documents) == 3
    assert all(document.startswith("[Chat: Renamed") for document in documents)
    _assert_unique_indexes(mirror)


def test_message_older_than_every_chunk_keeps_history(mirror):
    _seed(mirror)
    history = _history_rows(mirror)
    delayed = _message(6, 1_000.0 + 50 * _DAY, "delayed six")
    db.upsert_messages(mirror, [delayed])
    mirror.commit()

    sync._rebuild_synced_chunks(
        mirror,
        [{"chat_id": 1, "date_unix": 0.0}],
        {},
        full=False,
    )

    assert _history_rows(mirror) == history
    assert [row[2] for row in _chunks(mirror)][2:] == [
        "delayed six",
        "current three",
        "current four",
    ]
    _assert_unique_indexes(mirror)


def test_full_sync_rebuild_keeps_history_including_chats_without_messages(mirror):
    _seed(mirror)
    _seed(mirror, chat_id=2, current=[])
    history = {1: _history_rows(mirror, 1), 2: _history_rows(mirror, 2)}

    sync._rebuild_synced_chunks(mirror, [], {}, full=True)

    assert _history_rows(mirror, 1) == history[1]
    assert _history_rows(mirror, 2) == history[2]
    assert len(_chunks(mirror, 2)) == 2
    assert [row[2] for row in _chunks(mirror, 1)][2:] == ["current three", "current four"]
    _assert_unique_indexes(mirror)


# --- deletions still remove deleted text -----------------------------------


def test_source_deletion_of_earliest_message_still_replaces_its_chunk(
    mirror, tmp_path, monkeypatch
):
    _seed(mirror)
    history = _history_rows(mirror)
    source_path = tmp_path / "chat.db"
    with sqlite3.connect(source_path) as source:
        source.execute("CREATE TABLE message (date INTEGER)")
        source.execute("INSERT INTO message(ROWID,date) VALUES(4,0)")
    monkeypatch.setattr(config, "CHAT_DB", source_path)
    monkeypatch.setattr(config, "MAX_SOURCE_DELETE_FRACTION", 1.0)

    assert sync.main(["--reconcile-source", "--apply-source-deletions"]) == 0

    documents = [row[2] for row in _chunks(mirror)]
    assert "current three" not in documents
    assert documents == ["history one", "history two", "current four"]
    # Semantic indexing is off with no store, so only content and IDs matter.
    assert [row[:3] for row in _history_rows(mirror)] == [row[:3] for row in history]
    _assert_unique_indexes(mirror)


def _bodies(mirror, chat_id: int = 1) -> list[str]:
    return [row[2] for row in _chunks(mirror, chat_id)]


def _prune_to_history(mirror, chat_db, rowids: list[int]) -> None:
    """Forget messages everywhere but in chunks, as an older version's pruning did."""
    placeholders = ",".join("?" * len(rowids))
    with sqlite3.connect(chat_db) as source:
        source.execute(f"DELETE FROM message WHERE ROWID IN ({placeholders})", rowids)
        source.execute(
            f"DELETE FROM chat_message_join WHERE message_id IN ({placeholders})", rowids
        )
    mirror.execute(f"DELETE FROM messages WHERE rowid IN ({placeholders})", rowids)
    mirror.commit()


@pytest.fixture
def interleaved(mirror, chat_db):
    """History (rows 10 and 11) between mirrored messages, all a day apart."""
    add_chat(chat_db, 2, "Work")
    add_messages(chat_db, [1, 10, 11, 20])
    sync.sync()
    _prune_to_history(mirror, chat_db, [10, 11])
    assert db.count_unregenerable_chunks(mirror) == 2
    return chat_db


@pytest.mark.parametrize("full", [False, True])
def test_moved_message_takes_only_its_own_chunk_along(mirror, interleaved, full):
    with sqlite3.connect(interleaved) as source:
        source.execute("UPDATE chat_message_join SET chat_id=2 WHERE message_id=1")
        source.execute(
            "UPDATE message SET date_edited=? WHERE ROWID=1", (BASE_APPLE_NS + 30 * DAY_NS,)
        )
    make_revision_sweep_due()

    sync.sync(full=full)

    assert _bodies(mirror) == ["message 10", "message 11", "message 20"]
    assert _bodies(mirror, 2) == ["message 1"]
    _assert_unique_indexes(mirror)


def test_deleted_message_takes_only_its_own_chunk_along(mirror, interleaved, monkeypatch):
    monkeypatch.setattr(config, "MAX_SOURCE_DELETE_FRACTION", 1.0)
    with sqlite3.connect(interleaved) as source:
        source.execute("DELETE FROM message WHERE ROWID=1")

    assert sync.main(["--reconcile-source", "--apply-source-deletions"]) == 0

    assert _bodies(mirror) == ["message 10", "message 11", "message 20"]


@pytest.mark.parametrize("full", [False, True])
def test_redated_message_leaves_no_text_at_its_old_time(mirror, interleaved, full):
    with sqlite3.connect(interleaved) as source:
        source.execute(
            "UPDATE message SET date=?,text='edited body',date_edited=? WHERE ROWID=1",
            (BASE_APPLE_NS + 25 * DAY_NS, BASE_APPLE_NS + 30 * DAY_NS),
        )
    make_revision_sweep_due()

    sync.sync(full=full)

    assert _bodies(mirror) == ["message 10", "message 11", "message 20", "edited body"]
    _assert_unique_indexes(mirror)


def test_late_message_inside_history_keeps_older_messages_indexed(mirror, interleaved):
    """Rebuilt chunks follow history by index, so index order is not time order."""
    with sqlite3.connect(interleaved) as source:
        source.execute("UPDATE chat SET display_name='Renamed' WHERE ROWID=1")
    sync.sync()
    assert _bodies(mirror) == ["message 10", "message 11", "message 1", "message 20"]
    add_messages(interleaved, [30], offset_ns=-19 * DAY_NS)

    sync.sync()

    assert _bodies(mirror) == ["message 10", "message 1", "message 30", "message 20"]


def test_redated_message_keeps_the_older_rest_of_its_chunk_indexed(mirror, chat_db):
    minute_ns = 60 * 10**9
    add_messages(chat_db, [1], offset_ns=-DAY_NS + 10 * minute_ns)
    sync.sync()
    _prune_to_history(mirror, chat_db, [1])
    add_messages(chat_db, [2], offset_ns=-2 * DAY_NS + 2 * minute_ns)
    add_messages(chat_db, [3], offset_ns=-3 * DAY_NS + 20 * minute_ns)
    sync.sync()
    # Messages 2 and 3 share a chunk numbered after the history it spans.
    assert _bodies(mirror) == ["message 1", "message 3"]
    with sqlite3.connect(chat_db) as source:
        source.execute(
            "UPDATE message SET date=?,date_edited=? WHERE ROWID=3",
            (BASE_APPLE_NS + 10 * minute_ns, BASE_APPLE_NS + DAY_NS),
        )

    sync.sync()

    documents = [row[0] for row in mirror.execute("SELECT document FROM chunks")]
    assert len(documents) == 1
    assert "message 2" in documents[0]
    assert "message 3" in documents[0]


def test_deletion_commits_without_its_chunk_or_vector(mirror, interleaved):
    """A run that dies before the rebuild must not leave deleted text indexed."""
    make_lance_store()
    chunk_id = next(row[1] for row in _chunks(mirror) if row[2] == "message 1")
    with sqlite3.connect(interleaved) as source:
        source.execute("DELETE FROM message WHERE ROWID=1")
        sync.reconcile_source_rows(source, mirror, apply_deletions=True, allow_mass_delete=True)

    mirror.rollback()

    assert _bodies(mirror) == ["message 10", "message 11", "message 20"]
    assert pending_vector_deletions(mirror) == [chunk_id]
    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]


def test_queued_floor_of_an_older_version_replaces_only_its_own_chunk(mirror, interleaved):
    """Older versions queued a deletion's time and left its chunk for the rebuild."""
    deleted_at = mirror.execute("SELECT date_unix FROM messages WHERE rowid=1").fetchone()[0]
    _prune_to_history(mirror, interleaved, [1])
    mirror.execute(
        "INSERT INTO chunk_rebuild_queue(chat_id,reason,queued_unix,deleted_from_unix) "
        "VALUES(1,'source_deletion',1.0,?)",
        (deleted_at,),
    )
    # A later queue entry for the same chat must not hide the deletion.
    db.queue_chunk_rebuilds(mirror, [1], reason="contact_rename")
    mirror.commit()
    assert db.chunk_rebuild_deletion_floors(mirror) == {1: deleted_at}

    sync.sync()

    assert _bodies(mirror) == ["message 10", "message 11", "message 20"]
    assert not db.has_pending_chunk_rebuilds(mirror)


def test_queue_migration_adds_deletion_floor_idempotently():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE chunk_rebuild_queue "
        "(chat_id INTEGER PRIMARY KEY, reason TEXT NOT NULL, queued_unix REAL NOT NULL)"
    )

    db._migrate_v16_chunk_rebuild_deletion_floor(conn)
    db._migrate_v16_chunk_rebuild_deletion_floor(conn)

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(chunk_rebuild_queue)")}
    assert "deleted_from_unix" in columns


def test_purge_keeps_history_newer_than_the_cutoff(mirror):
    _seed(mirror)
    kept = [row for row in _history_rows(mirror) if row[2] == "history two"]

    sync.purge_before(1_000.0 + 5 * _DAY)

    assert [row[2] for row in _chunks(mirror)] == ["history two", "current three", "current four"]
    assert [row for row in _chunks(mirror) if row[2] == "history two"] == kept
    _assert_unique_indexes(mirror)


def test_message_moved_out_of_chat_is_removed_from_its_old_chunk(mirror, chat_db):
    """The old chat may have no mirrored message left; its chunk is not history."""
    add_chat(chat_db, 2, "Other")
    add_messages(chat_db, [1])
    sync.sync()
    with sqlite3.connect(chat_db) as source:
        source.execute("UPDATE chat_message_join SET chat_id=2 WHERE message_id=1")

    sync.sync(full=True)

    assert _chunks(mirror, 1) == []
    assert _bodies(mirror, 2) == ["message 1"]


def test_late_message_older_than_history_keeps_that_history(mirror):
    _seed(mirror)
    history = _history_rows(mirror)
    late = _message(7, 500.0, "late seven")
    db.upsert_messages(mirror, [late])
    mirror.commit()

    sync._rebuild_synced_chunks(mirror, [late], {}, full=False, metadata_changed_chat_ids=[1])

    assert _history_rows(mirror) == history
    assert sorted(row[2] for row in _chunks(mirror)) == sorted(
        ["history one", "history two", "late seven", "current three", "current four"]
    )
    _assert_unique_indexes(mirror)


def test_local_index_guard_counts_exactly_the_chunks_rebuilds_keep(mirror):
    _seed(mirror)
    # Chat 2: one chunk whose first message was pruned but whose second is
    # still mirrored. Rebuilds regenerate it, so the guard must not count it.
    pruned, retained = _message(10, 5_000.0, "pruned"), _message(11, 5_060.0, "retained")
    _seed(mirror, chat_id=2, history=[], current=[pruned, retained])
    mirror.execute("DELETE FROM messages WHERE rowid=10")
    mirror.commit()

    assert db.count_unregenerable_chunks(mirror) == 2
    sync._rebuild_synced_chunks(mirror, [], {}, full=False, metadata_changed_chat_ids=[1, 2])
    assert db.count_unregenerable_chunks(mirror) == 2
    assert [row[2] for row in _chunks(mirror, 2)] == ["retained"]
