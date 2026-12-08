"""Regressions for static error envelopes and byte-cap paging metadata."""

from __future__ import annotations

import json

from saidwhen import config, mcp_server, search
from saidwhen.store import db
from tests._helpers import mirror_message

# ---------------------------------------------------------------------------
# Static error envelopes
# ---------------------------------------------------------------------------


def test_arithmetic_overflow_in_a_backend_is_a_static_error(monkeypatch):
    private_detail = "timestamp out of range for /Users/private"

    def overflow(**_kwargs):
        raise OverflowError(private_detail)

    monkeypatch.setattr(mcp_server, "search_messages", overflow)

    result = mcp_server.tool_search_messages(query="dinner")

    assert result["error"]["code"] == "search_failed"
    assert private_detail not in json.dumps(result)


def test_corrupt_message_timestamp_does_not_fail_the_search_tool(mirror):
    """One unrepresentable date costs that row its date text, not the whole call."""
    db.upsert_chat(mirror, 1, "sam-chat", "", "+15551234567")
    db.upsert_messages(mirror, [mirror_message(1, "dinner friday", date_unix=1e30)])
    mirror.commit()

    result = mcp_server.tool_search_messages(query="dinner")

    assert "error" not in result
    [row] = result["results"]
    assert row["relative_time"] == config.INVALID_TIMESTAMP_TEXT
    assert row["start_date"] == config.INVALID_TIMESTAMP_TEXT


# ---------------------------------------------------------------------------
# Semantic window cap versus the response byte cap
# ---------------------------------------------------------------------------


def _semantic_hits(count: int, text: str) -> search.SearchResults:
    return search.SearchResults(
        (
            {
                "chunk_id": f"c{index}",
                "chat_id": 1,
                "participants": "Alice",
                "start_date": "2025-01-01 12:00 EST",
                "end_date": "2025-01-01 13:00 EST",
                "relative_time": "1mo ago",
                "score": "0.900",
                "text": text,
                "effective_mode": "semantic",
                "external_api_used": True,
            }
            for index in range(count)
        ),
        effective_mode="semantic",
        external_api_used=True,
    )


def test_byte_capped_semantic_page_below_the_window_cap_stays_pageable(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "search_messages",
        lambda **kwargs: _semantic_hits(kwargs["limit"], "x" * 16_000),
    )

    out = mcp_server.tool_search_messages(query="q", mode="semantic", offset=990, limit=100)

    # Eleven hits would reach the window cap, but only a few fit the byte cap.
    assert 0 < out["count"] < 11
    assert out["has_more"] is True
    assert out["next_offset"] == 990 + out["count"]
    assert "pagination_truncated" not in out


def test_byte_capped_semantic_page_at_the_window_cap_explains_the_stop(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "search_messages",
        # One hit, no sentinel: control characters inflate it past the byte cap.
        lambda **_kwargs: _semantic_hits(1, "\x01" * 16_000),
    )

    out = mcp_server.tool_search_messages(query="q", mode="semantic", offset=1000, limit=1)

    assert out["count"] == 1
    assert out["results"][0]["body_truncated"] is True
    assert out["has_more"] is True
    assert out["next_offset"] is None
    assert "window cap" in out["pagination_truncated"]
