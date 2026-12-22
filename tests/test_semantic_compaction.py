"""Sync merges the vector table's small fragments before they pile up.

Every sync that embeds adds one small fragment, and each semantic search
reads all of them. Sync compacts once enough have accumulated, without
blocking search and without failing the run when compaction itself fails.
"""

from __future__ import annotations

import pytest

from saidwhen import config, sync
from saidwhen.store import db
from tests._helpers import FakeLanceTable

_THRESHOLD = sync._LANCE_COMPACT_MIN_SMALL_FRAGMENTS


@pytest.fixture
def table(mirror, monkeypatch) -> FakeLanceTable:
    """A ready semantic index whose table sync would open."""
    fake = FakeLanceTable(["c1"])
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(sync, "get_lance_table", lambda: fake)
    sync._set_semantic_index_health(mirror, "ready", "sync")
    mirror.commit()
    return fake


def _health(mirror) -> object:
    return db.get_integration_state(mirror, config.SEMANTIC_INDEX_HEALTH_KEY)


def test_enough_small_fragments_are_compacted_and_readers_told(mirror, table, capsys):
    table.small_fragments = _THRESHOLD

    assert sync._compact_lance_if_fragmented(mirror) is True

    # Default arguments: older versions keep their retention, so a search
    # process holding the previous version is not cut off.
    assert table.optimize_calls == [{}]
    assert _health(mirror) == {"status": "ready", "operation": "compaction"}
    assert f"({_THRESHOLD} small fragments)" in capsys.readouterr().out
    assert sync._compact_lance_if_fragmented(mirror) is False


def test_a_few_fragments_are_left_alone(mirror, table):
    table.small_fragments = _THRESHOLD - 1

    assert sync._compact_lance_if_fragmented(mirror) is False
    assert table.optimize_calls == []
    assert _health(mirror) == {"status": "ready", "operation": "sync"}


def test_a_local_only_install_never_opens_the_vector_store(mirror, monkeypatch):
    def _never():
        raise AssertionError("LanceDB must not be opened while semantic indexing is off")

    monkeypatch.setattr(sync, "get_lance_table", _never)

    assert sync._compact_lance_if_fragmented(mirror) is False


def test_a_blocked_index_is_not_compacted(mirror, table):
    table.small_fragments = _THRESHOLD
    sync._set_semantic_index_health(mirror, "blocked", "local_rebuild")
    mirror.commit()

    assert sync._compact_lance_if_fragmented(mirror) is False
    assert table.optimize_calls == []
    assert _health(mirror) == {"status": "blocked", "operation": "local_rebuild"}


def test_failed_compaction_is_reported_and_changes_nothing(mirror, table, monkeypatch, capsys):
    table.small_fragments = _THRESHOLD

    def _fail(**_kwargs):
        raise RuntimeError("private detail")

    monkeypatch.setattr(table, "optimize", _fail)

    assert sync._compact_lance_if_fragmented(mirror) is False

    err = capsys.readouterr().err
    assert "compaction failed (RuntimeError)" in err
    assert "private detail" not in err
    assert _health(mirror) == {"status": "ready", "operation": "sync"}


def test_sync_compacts_after_embedding(mirror, monkeypatch):
    order: list[str] = []
    monkeypatch.setattr(sync, "_drain_pending_vector_deletions", lambda _m: order.append("drain"))
    monkeypatch.setattr(sync, "_reset_semantic_index_if_blocked", lambda _m: order.append("reset"))
    monkeypatch.setattr(
        sync, "embed_and_upsert", lambda _m, force_fts_rebuild: order.append("embed") or 3
    )
    monkeypatch.setattr(sync, "_compact_lance_if_fragmented", lambda _m: order.append("compact"))

    assert sync._maintain_semantic_index(mirror, force_fts_rebuild=False) == 3
    assert order == ["drain", "reset", "embed", "compact"]


def test_real_table_is_merged_and_stays_readable(mirror, monkeypatch):
    pytest.importorskip("lancedb.index", reason="LanceDB has no macOS Intel wheel")
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(config, "VECTOR_DIM", 4)
    table = sync.get_lance_table()
    sync._create_fts_index(table)
    for index in range(_THRESHOLD):
        table.merge_insert(
            "chunk_id"
        ).when_matched_update_all().when_not_matched_insert_all().execute(
            [
                {
                    "chunk_id": f"chunk-{index}",
                    "chat_id": "1",
                    "chunk_index": index,
                    "start_date_unix": float(index),
                    "end_date_unix": float(index),
                    "start_date_iso": "2031-01-01T00:00:00+00:00",
                    "end_date_iso": "2031-01-01T00:00:00+00:00",
                    "participants": "Synthetic",
                    "text": f"synthetic chunk {index} about gardening",
                    "vector": [float(index), 0.0, 0.0, 1.0],
                }
            ]
        )
    earlier_reader = sync.get_lance_table()
    assert table.stats()["fragment_stats"]["num_small_fragments"] == _THRESHOLD

    assert sync._compact_lance_if_fragmented(mirror) is True

    compacted = sync.get_lance_table()
    assert compacted.stats()["fragment_stats"]["num_fragments"] == 1
    assert compacted.count_rows() == _THRESHOLD
    assert len(compacted.search("gardening", query_type="fts").limit(100).to_list()) == _THRESHOLD
    # A process that opened the table before compaction can still read it.
    assert earlier_reader.count_rows() == _THRESHOLD
    assert len(earlier_reader.search([1.0, 0.0, 0.0, 1.0]).limit(3).to_list()) == 3


def test_vector_schema_follows_the_configured_dimension(monkeypatch):
    pytest.importorskip("pyarrow")
    sizes = []
    for dimension in (4, 8, 4):
        monkeypatch.setattr(config, "VECTOR_DIM", dimension)
        schema = sync._lance_schema(config.VECTOR_DIM)
        sizes.append(schema.field("vector").type.list_size)

    assert sizes == [4, 8, 4]
