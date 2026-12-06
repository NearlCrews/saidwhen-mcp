"""``--reconcile-source --apply-source-deletions`` rebuilds only affected chats.

Deleting one source message must remove every chunk and vector that held its
text, but it must not wipe the semantic index. Unchanged content-addressed
chunks keep their verified vectors so the next sync re-embeds (and uploads)
only chunks whose text actually changed.
"""

from __future__ import annotations

import sqlite3
import sys

import pytest

from saidwhen import config, sync
from saidwhen.store import db
from tests._helpers import FakeLanceTable, mirror_message

_DAY = 86_400.0


@pytest.fixture
def archive(mirror, tmp_path, monkeypatch):
    """Two chats of embedded chunks plus a source that lost one message."""
    db.upsert_chat(mirror, 1, "chat-1", "One", "+15551234567")
    db.upsert_chat(mirror, 2, "chat-2", "Two", "+15551234567")
    messages = [
        mirror_message(1, "alpha kept", chat_id=1, date_unix=1_000.0),
        # A separate chunk that shares a burst with the deleted message.
        mirror_message(2, "beta kept", chat_id=1, date_unix=1_000.0 + _DAY),
        mirror_message(3, "private deleted text", chat_id=1, date_unix=1_000.0 + _DAY + 60),
        mirror_message(4, "gamma kept", chat_id=2, date_unix=1_000.0),
    ]
    db.upsert_messages(mirror, messages)
    sync._rebuild_mirror_chunks_for_chats(mirror, [1, 2])
    mirror.execute("UPDATE chunks SET embedded=1")
    mirror.commit()

    source_path = tmp_path / "chat.db"
    with sqlite3.connect(source_path) as source:
        source.execute("CREATE TABLE message (date INTEGER)")
        source.executemany(
            "INSERT INTO message(ROWID,date) VALUES(?,0)",
            [(1,), (2,), (4,)],
        )
    monkeypatch.setattr(config, "CHAT_DB", source_path)
    monkeypatch.setattr(config, "MAX_SOURCE_DELETE_FRACTION", 0.5)

    chunks = {
        row["document"].rsplit(": ", 1)[-1]: row["chunk_id"]
        for row in mirror.execute("SELECT chunk_id,document FROM chunks")
    }
    assert set(chunks) == {"alpha kept", "private deleted text", "gamma kept"}
    return chunks


def _refuse(name: str):
    def refuse(*_args, **_kwargs):
        raise AssertionError(f"{name} must not run during source reconciliation")

    return refuse


def test_source_deletion_keeps_unchanged_vectors(mirror, archive, monkeypatch):
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    config.LANCEDB_DIR.mkdir(parents=True)
    table = FakeLanceTable(list(archive.values()))
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)
    # Wiping or recreating the store, or embedding, would re-upload text.
    monkeypatch.setattr(sync, "get_lance_db", _refuse("semantic index reset"))
    monkeypatch.setattr(sync.openai_client, "embed_texts", _refuse("embedding"))

    assert sync.main(["--reconcile-source", "--apply-source-deletions"]) == 0

    # The deleted source row and every derived copy of its text are gone.
    assert mirror.execute("SELECT COUNT(*) FROM messages WHERE rowid=3").fetchone()[0] == 0
    documents = [row["document"] for row in mirror.execute("SELECT document FROM chunks")]
    assert not any("private deleted text" in document for document in documents)
    old_burst_id = archive["private deleted text"]
    assert table.deleted == [old_burst_id]
    assert old_burst_id not in table.vectors

    # Unchanged chunks, including chat 2 and chat 1's first chunk, keep both
    # their vectors and their embedded flag.
    kept = [archive["alpha kept"], archive["gamma kept"]]
    assert set(table.vectors) == set(kept)
    embedded = dict(mirror.execute("SELECT chunk_id,embedded FROM chunks").fetchall())
    assert {chunk_id: embedded[chunk_id] for chunk_id in kept} == dict.fromkeys(kept, 1)

    # Only the rewritten burst waits for re-embedding.
    pending = db.get_unembedded_chunks(mirror, limit=10)
    assert len(pending) == 1
    assert pending[0]["chat_id"] == 1
    assert pending[0]["document"].endswith("beta kept")
    assert not db.has_pending_chunk_rebuilds(mirror)
    assert not sync._semantic_index_is_blocked(mirror)


def test_deletion_outside_any_chunk_reopens_the_gate_without_reset(mirror, archive, monkeypatch):
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    config.LANCEDB_DIR.mkdir(parents=True)
    table = FakeLanceTable(list(archive.values()))
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)
    monkeypatch.setattr(sync, "get_lance_db", _refuse("semantic index reset"))
    # A chatless message is mirrored but never chunked or embedded.
    db.upsert_messages(mirror, [mirror_message(5, "orphan", chat_id=0, date_unix=5_000.0)])
    mirror.execute("UPDATE messages SET chat_id=NULL WHERE rowid=5")
    mirror.commit()
    with sqlite3.connect(config.CHAT_DB) as source:
        source.execute("INSERT INTO message(ROWID,date) VALUES(3,0)")

    assert sync.main(["--reconcile-source", "--apply-source-deletions"]) == 0

    assert mirror.execute("SELECT COUNT(*) FROM messages WHERE rowid=5").fetchone()[0] == 0
    assert table.deleted == []
    assert set(table.vectors) == set(archive.values())
    assert db.get_unembedded_chunks(mirror, limit=10) == []
    assert not sync._semantic_index_is_blocked(mirror)


def test_local_only_source_deletion_needs_no_lancedb(mirror, archive, monkeypatch):
    monkeypatch.setitem(sys.modules, "lancedb", None)
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", False)

    assert sync.main(["--reconcile-source", "--apply-source-deletions"]) == 0

    documents = [row["document"] for row in mirror.execute("SELECT document FROM chunks")]
    assert len(documents) == 3
    assert not any("private deleted text" in document for document in documents)
    assert not sync._semantic_index_is_blocked(mirror)
    assert not config.LANCEDB_DIR.exists()


def test_report_only_reconciliation_changes_nothing(mirror, archive, monkeypatch):
    before = mirror.execute("SELECT chunk_id,embedded FROM chunks ORDER BY chunk_id").fetchall()
    monkeypatch.setattr(sync, "get_lance_table", _refuse("semantic cleanup"))

    assert sync.main(["--reconcile-source"]) == 0

    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4
    after = mirror.execute("SELECT chunk_id,embedded FROM chunks ORDER BY chunk_id").fetchall()
    assert [tuple(row) for row in after] == [tuple(row) for row in before]
    assert not db.has_pending_chunk_rebuilds(mirror)


def test_mass_deletion_is_still_refused_without_override(mirror, archive, monkeypatch):
    monkeypatch.setattr(config, "MAX_SOURCE_DELETE_FRACTION", 0.1)
    monkeypatch.setattr(sync, "get_lance_table", _refuse("semantic cleanup"))

    with pytest.raises(RuntimeError, match="refusing mass source deletion"):
        sync.main(["--reconcile-source", "--apply-source-deletions"])

    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4
    assert not db.has_pending_chunk_rebuilds(mirror)
