"""Local-only installs never need LanceDB for maintenance commands.

LanceDB publishes no macOS x86_64 wheel, and users who never opted into
semantic indexing should not get an empty vector store created for them.
When no store exists there is nothing to scrub, so cleanup must succeed
without importing LanceDB.
"""

from __future__ import annotations

import sys

import pytest

from saidwhen import config, sync
from saidwhen.store import db
from tests._helpers import FakeLanceTable, build_chunks, mirror_message


@pytest.fixture
def lancedb_unavailable(monkeypatch):
    """Make ``import lancedb`` fail like it does on an Intel Mac."""
    monkeypatch.setitem(sys.modules, "lancedb", None)
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", False)


def _seed_chat(mirror) -> None:
    db.upsert_chat(mirror, 1, "chat-guid", "Example", "+15551234567")
    messages = [
        mirror_message(rowid, text, date_unix=date_unix)
        for rowid, date_unix, text in ((1, 100.0, "purge me"), (2, 200.0, "keep me"))
    ]
    db.upsert_messages(mirror, messages)
    db.upsert_chunks(mirror, build_chunks(messages, 1, "Example", "+15551234567", {}))
    mirror.commit()


def test_blocked_gate_recovers_without_lancedb(mirror, lancedb_unavailable):
    _seed_chat(mirror)
    mirror.execute("UPDATE chunks SET embedded=1")
    sync._set_semantic_index_health(mirror, "blocked", "source_deletion")
    mirror.commit()

    sync._reset_semantic_index_if_blocked(mirror)

    assert sync._read_semantic_health(mirror)["status"] == "ready"
    assert mirror.execute("SELECT MAX(embedded) FROM chunks").fetchone()[0] == 0
    assert not config.LANCEDB_DIR.exists()


def test_local_index_rebuild_works_without_lancedb(mirror, lancedb_unavailable):
    _seed_chat(mirror)

    messages, chunks = sync.rebuild_local_index()

    assert (messages, chunks) == (2, 1)
    assert sync._read_semantic_health(mirror)["status"] == "ready"
    assert not config.LANCEDB_DIR.exists()


def test_purge_works_without_lancedb(mirror, lancedb_unavailable):
    _seed_chat(mirror)

    assert sync.purge_before(150.0) == (1, 1, 0)

    document = mirror.execute("SELECT document FROM chunks").fetchone()[0]
    assert "keep me" in document
    assert "purge me" not in document
    assert sync._read_semantic_health(mirror)["status"] == "ready"
    assert not config.LANCEDB_DIR.exists()


def test_purge_still_scrubs_an_existing_store_when_indexing_is_disabled(
    mirror,
    monkeypatch,
):
    """Disabling semantic search later must not leave old vectors behind."""
    _seed_chat(mirror)
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", False)
    config.LANCEDB_DIR.mkdir(parents=True)
    table = FakeLanceTable()
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)

    assert sync.purge_before(150.0) == (1, 1, 1)
    assert table.delete_predicates
    assert sync._read_semantic_health(mirror)["status"] == "ready"


def test_rebuild_fts_without_a_store_does_not_create_one(lancedb_unavailable, capsys):
    sync.rebuild_fts_index()

    assert "Semantic indexing is disabled" in capsys.readouterr().out
    assert not config.LANCEDB_DIR.exists()
