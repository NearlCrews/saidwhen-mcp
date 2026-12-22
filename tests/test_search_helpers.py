"""Direct tests for vector and hybrid LanceDB helpers.

A ``_FakeTable`` records LanceDB method calls so tests can assert on the
call sequence and arguments the helpers pass through. Like LanceDB once score
auto-projection ends, it returns ``_distance`` (vector search) and ``_score``
(text search) only when the query selects them, and rejects a score column
the query kind does not produce.
"""

from __future__ import annotations

import pytest

from saidwhen import search


class _FakeQuery:
    """Records ``.limit() / .where() / .to_list()`` on the parent table."""

    def __init__(self, parent: _FakeTable, entry: dict):
        self.parent = parent
        self.entry = entry

    def limit(self, n: int) -> _FakeQuery:
        self.entry["limit"] = n
        return self

    def where(self, clause: str) -> _FakeQuery:
        self.entry["where"] = clause
        return self

    def select(self, columns: list[str]) -> _FakeQuery:
        self.entry["select"] = columns
        return self

    def metric(self, m: str) -> _FakeQuery:
        self.entry["metric"] = m
        return self

    def distance_type(self, m: str) -> _FakeQuery:
        self.entry["distance_type"] = m
        return self

    def vector(self, vec: list[float]) -> _FakeQuery:
        self.entry["vector"] = vec
        return self

    def text(self, s: str) -> _FakeQuery:
        self.entry["text"] = s
        return self

    def to_list(self, *, timeout=None) -> list[dict]:
        self.entry["timeout"] = timeout
        self.parent.calls.append(self.entry)
        selected = self.entry.get("select") or []
        kind = self.entry["kwargs"].get("query_type", "vector")
        produced = {"vector": "_distance", "fts": "_score"}.get(kind)
        for column in selected:
            if column in _SCORE_COLUMNS and column != produced:
                raise ValueError(f"No field named {column}.")
        rows = self.parent.results.pop(0) if self.parent.results else []
        return [
            {k: v for k, v in row.items() if k not in _SCORE_COLUMNS or k in selected}
            if isinstance(row, dict)
            else row
            for row in rows
        ]


_SCORE_COLUMNS = frozenset({"_distance", "_score", "_relevance_score"})


class _FakeTable:
    def __init__(
        self, results: list[list[dict]] | None = None, raise_on_search: Exception | None = None
    ):
        self.calls: list[dict] = []
        self.results = results or []
        self.raise_on_search = raise_on_search

    def search(self, *args, **kwargs):
        if self.raise_on_search is not None:
            raise self.raise_on_search
        entry: dict = {"args": args, "kwargs": kwargs}
        return _FakeQuery(self, entry)


class _FakeMirror:
    """Minimal sqlite-shaped object satisfying the post-search code path."""

    def execute(self, *args, **kwargs):
        class _Cur:
            def fetchall(self):
                return []

            def fetchone(self):
                return None

        return _Cur()


def test_search_vector_uses_cosine_distance_type():
    table = _FakeTable(results=[[{"chunk_id": "v1", "_distance": 0.25}]])
    out = search._search_vector(table, [0.1, 0.2], None, 7)
    # The distance is selected explicitly, so it survives without auto-projection.
    assert out == [{"chunk_id": "v1", "_distance": 0.25}]
    call = table.calls[0]
    assert call["args"] == ([0.1, 0.2],)
    assert call["distance_type"] == "cosine"
    assert call["limit"] == 7
    assert call["select"] == [*search._LANCE_RESULT_COLUMNS, "_distance"]
    assert call["timeout"] == search._LANCE_QUERY_TIMEOUT


def _hybrid_row(chunk_id: str, **scores: float) -> dict:
    return {
        "chunk_id": chunk_id,
        "chat_id": "1",
        "start_date_unix": 1.0,
        "end_date_unix": 2.0,
        "text": f"text {chunk_id}",
        **scores,
    }


def test_search_hybrid_runs_vector_and_text_queries_with_explicit_scores():
    table = _FakeTable(
        results=[
            [_hybrid_row("a", _distance=0.1), _hybrid_row("b", _distance=0.2)],
            [_hybrid_row("b", _score=9.0), _hybrid_row("c", _score=3.0)],
        ]
    )

    search._search_hybrid(table, "dinner", [0.1, 0.2], "chat_id IN ('1')", 9)

    vector_call, text_call = table.calls
    assert vector_call["args"] == ([0.1, 0.2],)
    assert vector_call["kwargs"] == {}
    assert vector_call["select"] == [*search._LANCE_RESULT_COLUMNS, "_distance"]
    assert vector_call["distance_type"] == "cosine"
    assert "distance_type" not in text_call
    assert text_call["args"] == ("dinner",)
    assert text_call["kwargs"] == {"query_type": "fts"}
    assert text_call["select"] == [*search._LANCE_RESULT_COLUMNS, "_score"]
    for call in table.calls:
        assert call["limit"] == 9
        assert call["where"] == "chat_id IN ('1')"
        assert call["timeout"] == search._LANCE_QUERY_TIMEOUT


def test_search_hybrid_fuses_by_reciprocal_rank():
    table = _FakeTable(
        results=[
            [_hybrid_row("a", _distance=0.1), _hybrid_row("b", _distance=0.2)],
            [_hybrid_row("b", _score=9.0), _hybrid_row("c", _score=3.0)],
        ]
    )

    out = search._search_hybrid(table, "dinner", [0.1, 0.2], None, 9)

    # "b" is in both rankings; "a" (first seen) wins its tie with "c".
    assert [row["chunk_id"] for row in out] == ["b", "a", "c"]
    assert out[0]["_relevance_score"] == pytest.approx(1 / 62 + 1 / 61)
    assert out[1]["_relevance_score"] == pytest.approx(1 / 61)
    # Rows keep the shape the built-in hybrid query returned: no raw scores.
    assert set(out[0]) == {*search._LANCE_RESULT_COLUMNS, "_relevance_score"}
    assert search._result_score(out[0]) == "0.992"


def test_search_hybrid_truncates_the_fused_list_to_the_fetch_limit():
    table = _FakeTable(
        results=[
            [_hybrid_row("a", _distance=0.1), _hybrid_row("b", _distance=0.2)],
            [_hybrid_row("c", _score=9.0), _hybrid_row("d", _score=3.0)],
        ]
    )

    out = search._search_hybrid(table, "dinner", [0.1], None, 2)

    assert [row["chunk_id"] for row in out] == ["a", "c"]


@pytest.mark.parametrize("bad_row", ["not a row", {"chat_id": "1"}, {"chunk_id": 7}])
def test_search_hybrid_refuses_rows_it_cannot_identify(bad_row):
    table = _FakeTable(results=[[bad_row], []])

    with pytest.raises(ValueError, match="invalid row"):
        search._search_hybrid(table, "dinner", [0.1], None, 5)


def test_real_lancedb_queries_name_their_score_columns(tmp_path, capfd):
    """LanceDB warns on stderr when a query leans on score auto-projection."""
    lancedb = pytest.importorskip("lancedb")
    from lancedb.index import FTS

    def row(index: int, text: str, vector: list[float]) -> dict:
        return {
            "chunk_id": f"chunk-{index}",
            "chat_id": "1",
            "start_date_unix": 1_000.0 + index,
            "end_date_unix": 1_001.0 + index,
            "text": text,
            "vector": vector,
        }

    table = lancedb.connect(str(tmp_path / "lance")).create_table(
        "messages",
        data=[
            row(0, "pizza dinner on friday", [1.0, 0.0]),
            row(1, "beach trip photos", [0.9, 0.1]),
            row(2, "pizza leftovers", [0.0, 1.0]),
            row(3, "movie night", [-1.0, 0.0]),
        ],
    )
    table.create_index("text", config=FTS())
    capfd.readouterr()

    vector_rows = search._search_vector(table, [1.0, 0.0], None, 3)
    hybrid_rows = search._search_hybrid(table, "pizza dinner", [1.0, 0.0], None, 3)

    assert "Deprecation warning" not in capfd.readouterr().err
    assert [r["chunk_id"] for r in vector_rows] == ["chunk-0", "chunk-1", "chunk-2"]
    assert all(isinstance(r["_distance"], float) for r in vector_rows)
    # Nearest by vector and best by text: first in both rankings.
    assert hybrid_rows[0]["chunk_id"] == "chunk-0"
    assert hybrid_rows[0]["_relevance_score"] == pytest.approx(search._RRF_MAX_SCORE)
    assert len(search._validate_lance_results(hybrid_rows)) == 3


def test_hybrid_ranks_vectors_by_cosine_like_semantic_mode(tmp_path):
    """Vectors that are not unit length order differently under L2 and cosine."""
    lancedb = pytest.importorskip("lancedb")
    from lancedb.index import FTS

    def row(name: str, vector: list[float]) -> dict:
        return {
            "chunk_id": name,
            "chat_id": "1",
            "start_date_unix": 1_000.0,
            "end_date_unix": 1_001.0,
            "text": f"unrelated words {name}",
            "vector": vector,
        }

    table = lancedb.connect(str(tmp_path / "lance")).create_table(
        "messages",
        data=[
            # Same direction as the query but far away: best by cosine, worst by L2.
            row("aligned-far", [10.0, 0.0]),
            row("near-askew", [0.9, 0.5]),
            row("orthogonal", [0.0, 0.2]),
        ],
    )
    table.create_index("text", config=FTS())
    cosine_order = ["aligned-far", "near-askew", "orthogonal"]

    vector_rows = search._search_vector(table, [1.0, 0.0], None, 3)
    # The text query matches nothing, so the fused order is the vector order.
    hybrid_rows = search._search_hybrid(table, "zebra", [1.0, 0.0], None, 3)

    assert [r["chunk_id"] for r in vector_rows] == cosine_order
    assert [r["chunk_id"] for r in hybrid_rows] == cosine_order


@pytest.mark.parametrize("error", [ValueError("unsupported"), RuntimeError("failed")])
def test_search_hybrid_never_silently_changes_modes(error):
    table = _FakeTable(raise_on_search=error)

    with pytest.raises(type(error)):
        search._search_hybrid(table, "q", [0.1], None, 3)


def test_search_messages_hybrid_requires_explicit_semantic_opt_in(monkeypatch):
    """A global API key cannot implicitly enable semantic message upload."""
    table = _FakeTable(results=[[{"chunk_id": "fts_only"}]])
    monkeypatch.setattr(search, "_get_lance_table", lambda: table)
    monkeypatch.setattr(search, "_get_query_embedding", lambda q: None)
    monkeypatch.setattr(search.openai_client, "get_openai_client", lambda: None)
    monkeypatch.setattr(search.db, "get_conn", _FakeMirror)

    out = search.search_messages("any topic", mode="hybrid")
    assert "Semantic search is disabled" in out[0]["error"]
    assert table.calls == []


def test_hybrid_without_embedding_returns_explicit_error(monkeypatch):
    table = _FakeTable()
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_get_lance_table", lambda: table)
    monkeypatch.setattr(search, "_get_query_embedding", lambda q: None)
    monkeypatch.setattr(search.db, "get_conn", _FakeMirror)

    out = search.search_messages("any topic", mode="hybrid")
    assert "requires OPENAI_API_KEY" in out[0]["error"]
    assert table.calls == []


def test_semantic_rows_are_validated_and_normalized():
    rows = search._validate_lance_results(
        [
            {
                "chunk_id": "chat-1:0",
                "chat_id": "1",
                "start_date_unix": 1_700_000_000.0,
                "end_date_unix": 1_700_000_001.0,
                "text": "synthetic text",
                "_distance": 0.2,
            }
        ]
    )

    assert rows[0]["chat_id"] == "1"


def test_semantic_rows_written_under_a_larger_chunk_setting_stay_valid(monkeypatch):
    """Lowering ``IMSG_CHUNK_MAX_CHARS`` leaves the stored chunks as they were."""
    monkeypatch.setattr(search.config, "CHUNK_MAX_CHARS", 1_000)
    row = {
        "chunk_id": "chat-1:0",
        "chat_id": "1",
        "start_date_unix": 1.0,
        "end_date_unix": 2.0,
        "text": "x" * 1_001,
    }

    assert search._validate_lance_results([row])[0]["text"] == row["text"]
    with pytest.raises(search._SearchBackendError, match="rebuild"):
        search._validate_lance_results([{**row, "text": "x" * 1_000_001}])


@pytest.mark.parametrize(
    "change",
    [
        {"chat_id": "not-an-id"},
        {"start_date_unix": float("nan")},
        {"start_date_unix": 2.0, "end_date_unix": 1.0},
        {"text": None},
        {"_distance": float("inf")},
    ],
)
def test_semantic_rows_fail_closed_on_corrupt_fields(change):
    row = {
        "chunk_id": "chat-1:0",
        "chat_id": "1",
        "start_date_unix": 1.0,
        "end_date_unix": 2.0,
        "text": "synthetic text",
    }
    row.update(change)

    with pytest.raises(search._SearchBackendError, match="rebuild"):
        search._validate_lance_results([row])
