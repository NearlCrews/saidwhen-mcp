"""Routine syncs rewrite only the chunks a change actually touches.

Every chat with a new message used to be rebuilt from its first chunk
because the crash-recovery queue entry written in the same run was treated
as a metadata change, so one message rewrote hundreds of chunks per run.
"""

from __future__ import annotations

from saidwhen import sync
from tests._chat_db_harness import SAME_BURST_NS, add_messages


def _rows(mirror) -> dict[str, tuple[int, int, int]]:
    """chunk_id -> (SQLite rowid, chunk_index, embedded); rowid changes on rewrite."""
    return {
        row["chunk_id"]: (row["rowid"], row["chunk_index"], row["embedded"])
        for row in mirror.execute("SELECT rowid,chunk_id,chunk_index,embedded FROM chunks")
    }


def _seed_many_chunks(mirror, chat_db, capsys) -> dict[str, tuple[int, int, int]]:
    add_messages(chat_db, list(range(1, 11)))
    sync.sync()
    mirror.execute("UPDATE chunks SET embedded=1")
    mirror.commit()
    capsys.readouterr()
    rows = _rows(mirror)
    assert len(rows) == 10
    return rows


def test_new_burst_writes_only_the_new_chunk(mirror, chat_db, capsys):
    before = _seed_many_chunks(mirror, chat_db, capsys)

    add_messages(chat_db, [11])
    sync.sync()

    out = capsys.readouterr().out
    after = _rows(mirror)
    assert "  Chunks: 1 written, 0 removed\n" in out
    assert "Created" not in out
    assert {chunk_id: after[chunk_id] for chunk_id in before} == before
    assert len(after) == 11


def test_message_joining_the_last_burst_replaces_only_the_tail_chunk(mirror, chat_db, capsys):
    before = _seed_many_chunks(mirror, chat_db, capsys)
    tail_id = max(before, key=lambda chunk_id: before[chunk_id][1])

    # One minute after message 10, inside its burst.
    add_messages(chat_db, [11], offset_ns=SAME_BURST_NS)
    sync.sync()

    out = capsys.readouterr().out
    after = _rows(mirror)
    assert "  Chunks: 1 written, 1 removed\n" in out
    assert tail_id not in after
    earlier = {chunk_id: row for chunk_id, row in before.items() if chunk_id != tail_id}
    assert {chunk_id: after[chunk_id] for chunk_id in earlier} == earlier
    new_tail = [row for chunk_id, row in after.items() if chunk_id not in before]
    assert [(index, embedded) for _rowid, index, embedded in new_tail] == [(9, 0)]


def test_sync_without_changes_rewrites_nothing(mirror, chat_db, capsys):
    before = _seed_many_chunks(mirror, chat_db, capsys)

    sync.sync()

    out = capsys.readouterr().out
    assert "No new messages — skipping chunking" in out
    # A quiet run ends with the same marker the runbooks tell operators to check.
    assert out.rstrip().endswith("Sync complete.")
    assert _rows(mirror) == before
