"""Replaced chunks' vectors are queued, not wiped, while indexing is off.

A dormant LanceDB store (semantic indexing turned off after an earlier
opt-in) used to be dropped entirely on source deletions and rebuilds, so
re-enabling re-uploaded every chunk. Removed chunk IDs are now queued in
SQLite without importing LanceDB; the queue itself keeps semantic reads
blocked, and the next run that uses LanceDB deletes exactly those vectors.
"""

from __future__ import annotations

import sqlite3
import sys

import pytest

from saidwhen import config, search, sync
from saidwhen.store import db
from tests._chat_db_harness import SAME_BURST_NS, add_messages
from tests._helpers import FakeLanceTable, make_lance_store, pending_vector_deletions


@pytest.fixture
def dormant_store(mirror, chat_db, monkeypatch):
    """Five embedded chunks, then indexing turned off with the store kept."""
    add_messages(chat_db, [1, 2, 3, 4, 5])
    sync.sync()
    mirror.execute("UPDATE chunks SET embedded=1")
    mirror.commit()
    make_lance_store()
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", False)
    monkeypatch.setitem(sys.modules, "lancedb", None)
    return {
        row["chunk_id"]: row["chunk_index"]
        for row in mirror.execute("SELECT chunk_id,chunk_index FROM chunks")
    }


def _tail(chunks: dict[str, int]) -> str:
    return max(chunks, key=chunks.__getitem__)


def _search_blocked(mirror) -> bool:
    return search._semantic_index_health(mirror)[0]


def _refuse(*_args, **_kwargs):
    raise AssertionError("the semantic store must not be reset")


def _enable_with(monkeypatch, table: FakeLanceTable) -> None:
    monkeypatch.delitem(sys.modules, "lancedb")
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)
    monkeypatch.setattr(sync, "get_lance_db", _refuse)
    monkeypatch.setattr(sync, "embed_and_upsert", lambda *_args, **_kwargs: 0)


def test_disabled_sync_queues_replaced_vectors_then_enabled_run_drains_them(
    mirror, chat_db, dormant_store, monkeypatch
):
    tail_id = _tail(dormant_store)
    add_messages(chat_db, [6], offset_ns=SAME_BURST_NS)

    sync.sync()  # LanceDB import is blocked; a reset or drain would fail here.

    assert pending_vector_deletions(mirror) == [tail_id]
    assert _search_blocked(mirror)
    assert config.LANCEDB_DIR.is_dir()

    table = FakeLanceTable(dormant_store)
    _enable_with(monkeypatch, table)
    sync.sync()

    assert table.deleted == [tail_id]
    assert set(table.vectors) == set(dormant_store) - {tail_id}
    assert pending_vector_deletions(mirror) == []
    assert not sync._semantic_index_is_blocked(mirror)


def test_disabled_source_deletion_queues_vectors_instead_of_resetting(
    mirror, chat_db, dormant_store, monkeypatch
):
    with sqlite3.connect(chat_db) as conn:
        conn.execute("DELETE FROM message WHERE ROWID=5")
    monkeypatch.setattr(config, "MAX_SOURCE_DELETE_FRACTION", 1.0)
    removed = _tail(dormant_store)

    assert sync.main(["--reconcile-source", "--apply-source-deletions"]) == 0

    assert pending_vector_deletions(mirror) == [removed]
    assert _search_blocked(mirror)

    table = FakeLanceTable(dormant_store)
    _enable_with(monkeypatch, table)
    sync.sync()

    assert table.deleted == [removed]
    assert not sync._semantic_index_is_blocked(mirror)


def test_drain_deletes_only_ids_still_stored_and_skips_recreated_chunks(
    mirror, chat_db, dormant_store, monkeypatch
):
    tail_id = _tail(dormant_store)
    add_messages(chat_db, [6], offset_ns=SAME_BURST_NS)
    sync.sync()
    live_id = next(iter(set(dormant_store) - {tail_id}))
    db.queue_vector_deletions(mirror, ["1_99_gone", live_id])
    mirror.commit()
    table = FakeLanceTable(dormant_store)
    deletes: list[str] = []
    real_delete = table.delete
    monkeypatch.setattr(
        table, "delete", lambda predicate: deletes.append(predicate) or real_delete(predicate)
    )
    _enable_with(monkeypatch, table)

    sync._drain_pending_vector_deletions(mirror)

    # One batched delete of the only queued ID that is stored and not live.
    assert table.deleted == [tail_id]
    assert len(deletes) == 1
    assert live_id in table.vectors
    assert pending_vector_deletions(mirror) == []
    assert db.get_integration_state(mirror, "lance_cleanup") == {
        "deleted": 1,
        "status": "ok",
        "targeted": 1,
    }


def test_drain_streams_stored_ids_in_batches_without_loading_the_queue(
    mirror, chat_db, dormant_store, monkeypatch
):
    """Each Lance ID batch is matched against the queue in SQLite and deleted on its own."""
    queued = [f"1_{index}_gone{index}" for index in range(5)]
    db.queue_vector_deletions(mirror, queued)
    mirror.commit()
    monkeypatch.setattr(config, "DELETE_BATCH_SIZE", 2)
    table = FakeLanceTable([*dormant_store, *queued])
    deletes: list[str] = []
    real_delete = table.delete
    monkeypatch.setattr(
        table, "delete", lambda predicate: deletes.append(predicate) or real_delete(predicate)
    )
    _enable_with(monkeypatch, table)

    sync._drain_pending_vector_deletions(mirror)

    assert sorted(table.deleted) == queued
    assert set(table.vectors) == set(dormant_store)
    assert 2 <= len(deletes) <= 5  # per stored-ID batch, never one call holding every ID
    assert db.has_pending_vector_deletions(mirror) is False
    assert db.get_integration_state(mirror, "lance_cleanup") == {
        "deleted": 5,
        "status": "ok",
        "targeted": 5,
    }


def test_doomed_vector_deletions_filters_to_queued_and_absent(mirror, chat_db):
    add_messages(chat_db, [1])
    sync.sync()
    (live_id,) = [row[0] for row in mirror.execute("SELECT chunk_id FROM chunks")]
    db.queue_vector_deletions(mirror, [live_id, "1_7_gone", "1_8_gone"])
    mirror.commit()

    assert db.doomed_vector_deletions(mirror, [live_id, "1_8_gone", "1_9_never"]) == ["1_8_gone"]
    assert db.doomed_vector_deletions(mirror, []) == []


def test_failed_drain_keeps_the_queue_and_the_gate_closed(
    mirror, chat_db, dormant_store, monkeypatch
):
    tail_id = _tail(dormant_store)
    add_messages(chat_db, [6], offset_ns=SAME_BURST_NS)
    sync.sync()
    table = FakeLanceTable(dormant_store)
    _enable_with(monkeypatch, table)
    monkeypatch.setattr(table, "count_rows", lambda predicate=None: 1)

    with pytest.raises(RuntimeError, match="queued vector deletions keep search blocked"):
        sync._drain_pending_vector_deletions(mirror)

    assert pending_vector_deletions(mirror) == [tail_id]
    assert _search_blocked(mirror)
    assert db.get_integration_state(mirror, "lance_cleanup")["status"] == "error"


def test_purge_drains_queued_vectors_before_reopening_semantic_reads(
    mirror, chat_db, dormant_store, monkeypatch
):
    tail_id = _tail(dormant_store)
    add_messages(chat_db, [6], offset_ns=SAME_BURST_NS)
    sync.sync()
    assert pending_vector_deletions(mirror) == [tail_id]
    table = FakeLanceTable(dormant_store)
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)

    oldest = min(
        row["start_date_unix"] for row in mirror.execute("SELECT start_date_unix FROM chunks")
    )
    sync.purge_before(oldest + 1)

    assert tail_id in table.deleted
    assert pending_vector_deletions(mirror) == []
    assert sync._read_semantic_health(mirror)["status"] == "ready"


@pytest.mark.parametrize("failing_step", ["sqlite", "delete", "optimize"])
def test_rerun_finishes_a_purge_that_failed_after_its_commit(
    mirror, dormant_store, monkeypatch, failing_step
):
    table = FakeLanceTable(dormant_store)
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)
    starts = [row[0] for row in mirror.execute("SELECT start_date_unix FROM chunks ORDER BY 1")]
    cutoff = starts[2] + 1

    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic failure")

    with monkeypatch.context() as failing:
        if failing_step == "sqlite":
            failing.setattr(sync, "_compact_sqlite_after_purge", fail)
        else:
            failing.setattr(table, failing_step, fail)
        with pytest.raises(RuntimeError):
            sync.purge_before(cutoff)
    assert _search_blocked(mirror)

    assert sync.purge_before(cutoff)[:2] == (0, 0)

    live = {row[0] for row in mirror.execute("SELECT chunk_id FROM chunks")}
    assert len(live) == 2
    assert set(table.vectors) <= live
    # Deleted rows stay readable in older table versions until compaction.
    assert table.optimize_calls == [
        {"cleanup_older_than": sync.timedelta(0), "delete_unverified": True}
    ]
    assert pending_vector_deletions(mirror) == []
    assert sync._read_semantic_health(mirror)["status"] == "ready"


def test_purge_leaves_a_gate_closed_by_another_operation_closed(mirror, dormant_store, monkeypatch):
    table = FakeLanceTable([*dormant_store, "1_9_gone"])
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)
    db.queue_vector_deletions(mirror, ["1_9_gone"])
    sync._set_semantic_index_health(mirror, "blocked", "sync_recovery", error="OSError")
    mirror.commit()

    # Nothing is old enough to purge.
    assert sync.purge_before(1.0) == (0, 0, 1)

    assert set(table.vectors) == set(dormant_store)
    assert len(table.optimize_calls) == 1
    assert sync._read_semantic_health(mirror)["operation"] == "sync_recovery"
    assert _search_blocked(mirror)


def test_local_only_install_queues_nothing(mirror, chat_db, monkeypatch):
    monkeypatch.setitem(sys.modules, "lancedb", None)
    add_messages(chat_db, [1, 2])
    sync.sync()
    add_messages(chat_db, [3], offset_ns=SAME_BURST_NS)

    sync.sync()

    assert pending_vector_deletions(mirror) == []
    assert not config.LANCEDB_DIR.exists()


def test_failed_purge_compaction_block_survives_routine_rebuilds(mirror, chat_db, monkeypatch):
    """A compaction failure must still end in a reset, not be relabelled and reopened."""
    add_messages(chat_db, [1, 2, 3])
    sync.sync()
    make_lance_store()
    chunk_ids = [row[0] for row in mirror.execute("SELECT chunk_id FROM chunks")]
    table = FakeLanceTable(chunk_ids)
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)
    monkeypatch.setattr(sync, "embed_and_upsert", lambda *_args, **_kwargs: 0)
    resets: list[str] = []
    monkeypatch.setattr(
        sync, "_reset_semantic_index", lambda _conn, *, operation: resets.append(operation)
    )
    sync._set_semantic_index_health(mirror, "blocked", "purge_compaction", error="OSError")
    mirror.commit()

    add_messages(chat_db, [4], offset_ns=SAME_BURST_NS)
    sync.sync()

    assert len(table.deleted) == 1
    assert resets == ["sync_recovery"]
    assert sync._read_semantic_health(mirror)["operation"] == "purge_compaction"


@pytest.mark.parametrize(
    "operation", ["chunk_rebuild", "source_deletion", "pending_vector_deletion"]
)
def test_legacy_queue_backed_block_reconciles_instead_of_resetting(
    mirror, chat_db, monkeypatch, operation
):
    """Labels older versions wrote while deletions were pending avoid a re-upload."""
    add_messages(chat_db, [1, 2])
    sync.sync()
    make_lance_store()
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(sync, "_reset_semantic_index", _refuse)
    sync._set_semantic_index_health(mirror, "blocked", operation)
    mirror.commit()

    sync._reset_semantic_index_if_blocked(mirror)

    sync._set_semantic_index_health(mirror, "blocked", operation, error="OSError")
    mirror.commit()
    resets: list[str] = []
    monkeypatch.setattr(
        sync, "_reset_semantic_index", lambda _conn, *, operation: resets.append(operation)
    )
    sync._reset_semantic_index_if_blocked(mirror)
    assert resets == ["sync_recovery"]


def test_v18_migration_is_idempotent():
    conn = sqlite3.connect(":memory:")

    db._migrate_v18_pending_vector_deletions(conn)
    db._migrate_v18_pending_vector_deletions(conn)

    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE name='semantic_pending_deletions'"
    ).fetchone()
