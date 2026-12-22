"""Regressions for cursor, date, hybrid-paging, and fallback edge cases."""

from __future__ import annotations

import base64
from typing import Any

import pytest

from saidwhen import mcp_server, search
from tests._helpers import seed_one_contact_chat


def _cursor(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# ---------------------------------------------------------------------------
# Conversation cursors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"[1.0,9223372036854775808]",  # one past SQLite's signed 64-bit ROWID
        b"[1.0," + b"9" * 180 + b"]",
    ],
)
def test_decode_cursor_rejects_rowid_beyond_sqlite_range(raw):
    with pytest.raises(ValueError, match="invalid conversation cursor"):
        search._decode_cursor(_cursor(raw))


def test_decode_cursor_accepts_the_largest_sqlite_rowid():
    encoded = search._encode_cursor(1.0, search.MAX_CHAT_ID)
    assert search._decode_cursor(encoded) == (1.0, search.MAX_CHAT_ID)


def test_tampered_cursor_with_oversized_rowid_is_invalid_pagination(mirror):
    seed_one_contact_chat(mirror, ["hello there"])

    result = mcp_server.tool_get_conversation(
        contact="Sam Example",
        cursor=_cursor(b"[1.0,18446744073709551616]"),
    )

    assert result["error"]["code"] == "invalid_pagination"


# ---------------------------------------------------------------------------
# Date bounds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "0001-01-01T00:00:00+14:00",  # before year 1 once shifted to local time
        "9999-12-31T23:59:59-14:00",  # after year 9999 once shifted to local time
    ],
)
def test_out_of_range_offset_timestamp_is_a_parse_error(value):
    with pytest.raises(ValueError, match="Cannot parse date"):
        search._parse_date(value)


def test_out_of_range_offset_timestamp_is_invalid_date_for_tools(monkeypatch):
    def fail(**_kwargs):
        raise AssertionError("backend must not run for an invalid date")

    monkeypatch.setattr(mcp_server, "search_messages", fail)

    result = mcp_server.tool_search_messages(query="dinner", after="0001-01-01T00:00:00+14:00")

    assert result["error"]["code"] == "invalid_date"


# ---------------------------------------------------------------------------
# Hybrid pagination
# ---------------------------------------------------------------------------


def _fused_hybrid_rows(fetch_limit: int) -> list[dict[str, Any]]:
    """Reciprocal-rank fusion over two rankings, each cut at ``fetch_limit``.

    This is how LanceDB hybrid search behaves: ``limit`` bounds both the
    vector and the text candidate lists before fusion, so the fused order of
    even the first rows depends on it.
    """
    total = 200
    vector_rank = list(range(total))
    text_rank = [(index * 37) % total for index in range(total)]
    scores: dict[int, float] = {}
    for ranking in (vector_rank[:fetch_limit], text_rank[:fetch_limit]):
        for rank, chunk in enumerate(ranking):
            scores[chunk] = scores.get(chunk, 0.0) + 1.0 / (60 + rank + 1)
    fused = sorted(scores, key=lambda chunk: (-scores[chunk], chunk))[:fetch_limit]
    return [
        {
            "chunk_id": f"chunk-{chunk}",
            "chat_id": "1",
            "start_date_unix": 1_000.0,
            "end_date_unix": 1_001.0,
            "text": f"text {chunk}",
            "_relevance_score": scores[chunk],
        }
        for chunk in fused
    ]


def test_hybrid_pages_do_not_repeat_or_reorder_hits(mirror, monkeypatch):
    fetch_limits: list[int] = []

    def hybrid(_table, _query, _vector, _lance_filter, fetch_limit):
        fetch_limits.append(fetch_limit)
        return _fused_hybrid_rows(fetch_limit)

    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_get_lance_table", object)
    monkeypatch.setattr(search, "_get_query_embedding", lambda _query: [0.1])
    monkeypatch.setattr(search, "_search_hybrid", hybrid)

    paged: list[str] = []
    for offset in range(0, 60, 10):
        page = search.search_messages("pizza dinner", limit=10, offset=offset, mode="hybrid")
        assert len(page) == 10
        paged.extend(row["chunk_id"] for row in page)

    assert len(set(fetch_limits)) == 1
    assert len(set(paged)) == len(paged)
    one_call = search.search_messages("pizza dinner", limit=60, mode="hybrid")
    assert paged == [row["chunk_id"] for row in one_call]


# ---------------------------------------------------------------------------
# Any-keyword fallback
# ---------------------------------------------------------------------------


def test_fallback_does_not_return_what_the_query_excluded(mirror):
    seed_one_contact_chat(mirror, ["dinner friday confirmed", "lunch saturday"])

    results = search.search_messages("dinner NOT friday", mode="local")

    assert results == []
    # The fallback still widens the positive part of the query.
    widened = search.search_messages("lunch sunday NOT friday", mode="local")
    assert [row["text"] for row in widened] == ["lunch saturday"]


def test_fallback_keeps_the_positive_terms_of_a_not_query(mirror):
    seed_one_contact_chat(mirror, ["two great restaurants nearby", "pricey bistro downtown"])

    results = search.search_messages('restaurant NOT "pricey bistro"', mode="local")

    assert [row["text"] for row in results] == ["two great restaurants nearby"]
    assert results[0]["query_strategy"] == "any_terms"


def test_any_terms_expression_keeps_negated_operands_excluded():
    assert search._any_terms_expression("dinner NOT friday") == '("dinner"*) NOT "friday"'
    assert (
        search._any_terms_expression('pizza NOT "thin crust" pasta NOT soup*')
        == '("pizza"* OR "pasta"*) NOT "thin crust" NOT "soup"*'
    )
    # A parenthesised group is excluded as a whole.
    assert (
        search._any_terms_expression("dinner NOT (friday OR saturday night) lunch")
        == '("dinner"* OR "lunch"*) NOT ("friday" OR ("saturday" AND "night"))'
    )
    # NOT inside a quoted phrase is literal text, not the operator.
    assert search._any_terms_expression('"do NOT call" dana') == '"call"* OR "dana"*'
    # Nothing positive remains, so there is no fallback at all.
    assert search._any_terms_expression("the NOT friday") is None
    # Lowercase "not" is an ordinary (filler) word, not the FTS5 operator.
    assert search._any_terms_expression("why not friday") == '"friday"*'
