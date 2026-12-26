"""Focused regressions for search and MCP server review fixes."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from saidwhen import config, mcp_server, search
from saidwhen.store import db
from tests._helpers import mirror_message


def test_not_near_concat_and_trailing_not_fail_closed_in_retry_query() -> None:
    assert search._read_retry_query("dinner NOT NEAR/2(cancel postpone)") is None
    assert search._read_retry_query('dinner NOT "gate" + "code"') is None
    assert search._read_retry_query("dinner NOT") is None


def test_date_grammar_rejects_zero_or_unnumbered_plural_and_accepts_iso_minutes() -> None:
    with pytest.raises(ValueError, match="Cannot parse date"):
        search._parse_date("last weeks")
    with pytest.raises(ValueError, match="Cannot parse date"):
        search._parse_date("past 0 days")
    ts1 = search._parse_date("2026-08-05T14:30")
    ts2 = search._parse_date("2026-8-5 14:30:00")
    assert ts1 == ts2


def test_hybrid_search_falls_back_cleanly_when_legacy_lance_fts_lacks_positions() -> None:
    seen_queries: list[str] = []

    class _FakeQuery:
        def __init__(self, *, is_fts: bool, query_text: str) -> None:
            self._is_fts = is_fts
            self._query_text = query_text

        def distance_type(self, _metric: str) -> _FakeQuery:
            return self

        def select(self, _cols: list[str]) -> _FakeQuery:
            return self

        def where(self, _clause: str, *, prefilter: bool = True) -> _FakeQuery:
            return self

        def limit(self, _n: int) -> _FakeQuery:
            return self

        def to_list(self, *, timeout: object = None) -> list[dict]:
            if self._is_fts and '"' in self._query_text:
                raise RuntimeError("position is not found for phrase query")
            row = {
                "chunk_id": "1_0",
                "chat_id": "1",
                "chunk_index": 0,
                "start_date_unix": 1_700_000_000.0,
                "end_date_unix": 1_700_000_060.0,
                "start_date_iso": "2023-11-14 22:13",
                "end_date_iso": "2023-11-14 22:14",
                "participants": "Alice",
                "text": "The wifi password is here",
            }
            if self._is_fts:
                row["_score"] = 2.5
            else:
                row["_distance"] = 0.1
            return [row]

    class _FakeTable:
        def search(self, query, query_type: str = "vector") -> _FakeQuery:
            is_fts = query_type == "fts"
            if is_fts:
                seen_queries.append(str(query))
            return _FakeQuery(is_fts=is_fts, query_text=str(query))

    out = search._search_hybrid(_FakeTable(), '"wifi password"', [0.1] * 8, None, 5)
    assert seen_queries == ['"wifi password"', "wifi password"]
    assert len(out) == 1


def test_clamp_response_returns_error_instead_of_skipping_row_and_preserves_html_entities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", 250)
    unshrinkable = {
        "count": 2,
        "total_available": 2,
        "offset": 0,
        "has_more": False,
        "next_offset": None,
        "results": [
            {"sender": "S" * 400, "i": 0},
            {"sender": "Alice", "i": 1},
        ],
    }
    err = mcp_server._clamp_response(unshrinkable)
    assert err["error"]["code"] == "response_too_large"

    monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", 320)
    entity_payload = {
        "count": 1,
        "total_available": 1,
        "offset": 0,
        "has_more": False,
        "next_offset": None,
        "results": [{"body": mcp_server._fence("&amp;" * 200)}],
    }
    clamped = mcp_server._clamp_response(entity_payload)
    assert clamped["count"] == 1
    inner = clamped["results"][0]["body"].removeprefix("<MESSAGE>\n").removesuffix("\n</MESSAGE>")
    assert not inner.endswith(("&", "&a", "&am", "&amp"))


def test_get_conversation_omits_zero_sentinels_handles_null_dates_and_former_members(
    mirror: sqlite3.Connection,
) -> None:
    db.upsert_contact(mirror, "+15551234567", "Alice Example", 1)
    db.upsert_contact(mirror, "+15550000099", "Former Member", 2)
    db.upsert_chat(mirror, 10, "group-10", "Project", "+15551234567")
    msg1 = mirror_message(1, "undated first", chat_id=10, sender_handle="+15551234567")
    msg1["date_unix"] = None
    msg1["date_edited"] = 0
    msg1["date_retracted"] = 0
    msg1["associated_message_type"] = 0
    msg2 = mirror_message(2, "from former member", chat_id=10, sender_handle="+15550000099")
    msg2["date_unix"] = None
    db.upsert_messages(mirror, [msg1, msg2])
    mirror.commit()

    out = mcp_server.tool_get_conversation(
        contact="Former Member", chat_id=10, include_reactions=True, limit=1
    )
    assert "error" not in out
    assert out["count"] == 1
    first = out["results"][0]
    assert "edited_at" not in first
    assert "retracted_at" not in first
    assert "reaction_type" not in first
    assert out["has_more"] is True

    second = mcp_server.tool_get_conversation(
        contact="Former Member",
        chat_id=10,
        include_reactions=True,
        limit=1,
        cursor=out["next_cursor"],
    )
    assert second["count"] == 1
    assert second["results"][0]["message_id"] != first["message_id"]


def test_contacts_resource_escapes_unicode_line_separators_and_national_phone_list(
    mirror: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "EXPOSE_CONTACT_RESOURCE", True)
    monkeypatch.setattr(config, "DEFAULT_REGION", "GB")
    db.upsert_contact(mirror, "+447700900123", "Line\u2028Break\u2029Name\x85", 1)
    mirror.commit()

    rendered = mcp_server.resource_all_contacts()
    content_lines = rendered.splitlines()
    # Header comment + single JSONL row (U+2028/U+2029/U+0085 must not split lines).
    assert len(content_lines) == 2
    assert "\u2028" not in rendered
    assert "\u2029" not in rendered
    assert "\x85" not in rendered

    listed = search.list_contacts_page(query="07700 900123")
    assert listed["count"] == 1
    assert listed["results"][0]["address"] == "+447700900123"

    long_unicode_name = "É" * 300
    resolved = mcp_server.tool_resolve_contact(query=long_unicode_name)
    assert "error" not in resolved
    assert resolved["status"] == "not_found"


def test_mcp_get_prompt_rejects_unknown_or_invalid_arguments_cleanly() -> None:
    async def check() -> None:
        async with Client(mcp_server.mcp) as client:
            with pytest.raises(MCPError) as exc_unknown:
                await client.get_prompt("catch_up_with", {"contact": "Alice", "extra": "1"})
            assert exc_unknown.value.code == -32602

            with pytest.raises(MCPError) as exc_blank:
                await client.get_prompt("catch_up_with", {"contact": "   "})
            assert exc_blank.value.code == -32602

    asyncio.run(check())
