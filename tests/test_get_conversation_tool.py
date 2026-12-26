"""``mcp_server.tool_get_conversation`` — output shape, fencing, errors."""

import json

from saidwhen import mcp_server


def _fake_conv(n):
    rows = [
        {
            "message_id": i,
            "timestamp": f"2025-{(i - 1) // 28 + 1:02d}-{(i - 1) % 28 + 1:02d} 12:00",
            "sender": "Alice",
            "text": f"hello {i}",
        }
        for i in range(1, n + 1)
    ]
    return {
        "contact": {"name": "Alice", "addresses": ["+15551234567"]},
        "count": n,
        "total_available": n,
        "has_more": False,
        "next_cursor": None,
        "order": "newest_to_oldest",
        "results": rows,
    }


def test_missing_contact_returns_error():
    out = mcp_server.tool_get_conversation(contact="")
    assert "error" in out
    assert out["error"]["code"] == "missing_contact"


def test_unknown_contact_returns_error(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "get_conversation_page",
        lambda **_: {"error": {"code": "unknown_contact", "message": "not found"}},
    )
    out = mcp_server.tool_get_conversation(contact="Unknown Person")
    assert "error" in out
    assert out["error"]["code"] == "unknown_contact"


def test_get_conversation_fences_bodies(monkeypatch):
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: _fake_conv(2))
    out = mcp_server.tool_get_conversation(contact="Alice")
    assert out["count"] == 2
    assert out["external_api_used"] is False
    body = out["results"][0]["body"]
    assert body.startswith("<MESSAGE>\n")
    assert body.endswith("\n</MESSAGE>")


def test_get_conversation_preserves_keyset_order(monkeypatch):
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: _fake_conv(3))
    out = mcp_server.tool_get_conversation(contact="Alice")
    timestamps = [r["timestamp"] for r in out["results"]]
    assert timestamps == sorted(timestamps)
    assert out["order"] == "newest_to_oldest"


def test_get_conversation_paginates(monkeypatch):
    def fake_page(**kwargs):
        offset = kwargs.get("offset", 0)
        rows = _fake_conv(15)["results"][offset : offset + kwargs["limit"]]
        has_more = offset + len(rows) < 15
        return {
            "contact": {"name": "Alice"},
            "count": len(rows),
            "total_available": 15,
            "has_more": has_more,
            "next_cursor": str(offset + len(rows)) if has_more else None,
            "order": "newest_to_oldest",
            "results": rows,
        }

    monkeypatch.setattr(mcp_server, "get_conversation_page", fake_page)
    p1 = mcp_server.tool_get_conversation(contact="Alice", limit=5, offset=0)
    assert p1["count"] == 5
    assert p1["has_more"] is True
    assert p1["next_cursor"] == "5"
    assert p1["contact"]["name"] == "Alice"

    p2 = mcp_server.tool_get_conversation(contact="Alice", limit=5, offset=5)
    assert p2["count"] == 5
    assert p2["has_more"] is True

    p3 = mcp_server.tool_get_conversation(contact="Alice", limit=5, offset=10)
    assert p3["count"] == 5
    assert p3["has_more"] is False
    assert p3["next_cursor"] is None


def test_oversized_messages_are_truncated_not_skipped(monkeypatch):
    page = _fake_conv(100)
    for row in page["results"]:
        row["text"] = "x" * 50_000
    page["has_more"] = True
    page["next_cursor"] = "next-page"
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: page)
    out = mcp_server.tool_get_conversation(contact="Alice", limit=100)
    assert out["count"] == 100
    assert len(out["results"]) == 100
    assert all(r["body_truncated"] for r in out["results"])
    assert out["next_cursor"] == "next-page"


def test_empty_conversation_bounds_contact_metadata(monkeypatch):
    huge_contact = {
        "name": "N" * 10_000,
        "identity_key": "person:" + "x" * 10_000,
        "addresses": [f"user-{index}@example.com" for index in range(100)],
        "aliases": ["A" * 1_000 for _ in range(100)],
        "sources": ["provider" for _ in range(100)],
    }
    captured = {}

    def fake_page(**kwargs):
        captured.update(kwargs)
        return {
            "contact": huge_contact,
            "count": 0,
            "total_available": 0,
            "has_more": False,
            "next_cursor": None,
            "order": "newest_to_oldest",
            "results": [],
        }

    monkeypatch.setattr(mcp_server, "get_conversation_page", fake_page)

    out = mcp_server.tool_get_conversation(contact="Person")

    assert len(out["contact"]["addresses"]) == mcp_server.MAX_IDENTITY_VALUES
    assert out["contact"]["addresses_truncated"] is True
    assert len(json.dumps(out, ensure_ascii=False).encode("utf-8")) <= mcp_server.MAX_RESPONSE_CHARS
    assert captured["max_identity_candidates"] == mcp_server.MAX_RESOLVE_CANDIDATES
    assert captured["max_identity_values"] == mcp_server.MAX_IDENTITY_VALUES


def test_long_message_in_small_page_is_returned_whole(monkeypatch):
    page = _fake_conv(3)
    page["results"][1]["text"] = "y" * 3_000
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: page)

    out = mcp_server.tool_get_conversation(contact="Alice", limit=30)

    bodies = [r["body"] for r in out["results"]]
    assert bodies[1] == f"<MESSAGE>\n{'y' * 3_000}\n</MESSAGE>"
    assert [r["body_truncated"] for r in out["results"]] == [False, False, False]
    assert "truncated" not in out


def test_full_page_of_long_messages_is_not_pre_truncated_when_it_fits(monkeypatch):
    page = _fake_conv(30)
    for row in page["results"]:
        row["text"] = "z" * 1_500
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: page)

    out = mcp_server.tool_get_conversation(contact="Alice", limit=30)

    assert out["count"] == 30
    assert not any(r["body_truncated"] for r in out["results"])
    assert mcp_server._json_size(out) <= mcp_server.MAX_RESPONSE_CHARS


def test_oversized_page_shortens_long_bodies_but_keeps_short_ones_whole(monkeypatch):
    page = _fake_conv(30)
    for index, row in enumerate(page["results"]):
        row["text"] = "L" * 16_000 if index < 5 else f"short {index}"
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: page)

    out = mcp_server.tool_get_conversation(contact="Alice", limit=30)

    assert out["count"] == 30
    assert mcp_server._json_size(out) <= mcp_server.MAX_RESPONSE_CHARS
    long_entries = out["results"][:5]
    short_entries = out["results"][5:]
    assert all(r["body_truncated"] for r in long_entries)
    # The remaining budget is shared by the long bodies, not split 30 ways.
    assert all(len(r["body"]) > 8_000 for r in long_entries)
    assert not any(r["body_truncated"] for r in short_entries)
    assert [r["body"] for r in short_entries] == [
        f"<MESSAGE>\nshort {index}\n</MESSAGE>" for index in range(5, 30)
    ]


def test_escaped_bodies_still_fit_the_cap_after_budgeting(monkeypatch):
    page = _fake_conv(40)
    for row in page["results"]:
        row["text"] = 'line "quoted"\n' * 1_200
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: page)

    out = mcp_server.tool_get_conversation(contact="Alice", limit=40)

    assert "error" not in out
    assert out["count"] == 40
    assert mcp_server._json_size(out) <= mcp_server.MAX_RESPONSE_CHARS


def test_allocate_body_budgets_water_fills():
    budgets = mcp_server._allocate_body_budgets([10, 1_000, 1_000, 50], 500, minimum=8)

    assert budgets[0] == 10
    assert budgets[3] == 50
    assert budgets[1] + budgets[2] == 440
    assert mcp_server._allocate_body_budgets([], 500, minimum=8) == []
    assert mcp_server._allocate_body_budgets([900, 900], 0, minimum=8) == [8, 8]


def _clampable_page(n):
    page = _fake_conv(n)
    for index, row in enumerate(page["results"]):
        row["date_unix"] = 1_700_000_000.125 - index
        row["message_id"] = 9_000_000_000 + index
    return page


def test_rewritten_cursor_never_pushes_a_clamped_page_past_the_cap(monkeypatch):
    """The last page has ``next_cursor: null``; a clamp swaps in a real, longer cursor."""
    page = _clampable_page(12)
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: page)
    monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", 10**9)
    full_size = mcp_server._json_size(mcp_server.tool_get_conversation(contact="Alice"))

    # Every byte offset within one row's width is tried, so some caps leave
    # fewer spare bytes than the cursor needs.
    clamped = 0
    for cap in range(full_size - 400, full_size):
        monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", cap)
        out = mcp_server.tool_get_conversation(contact="Alice")
        assert "error" not in out
        assert mcp_server._json_size(out) <= cap, cap
        assert 0 < out["count"] < 12
        last = out["results"][-1]
        assert out["next_cursor"] == mcp_server._encode_cursor(
            last["date_unix"], last["message_id"]
        )
        assert out["has_more"] is True
        assert "next_offset" not in out
        clamped += 1
    assert clamped == 400


def test_single_shrunk_message_leaves_room_for_its_cursor(monkeypatch):
    page = _clampable_page(2)
    page["results"][0]["text"] = "w" * 4_000
    monkeypatch.setattr(mcp_server, "get_conversation_page", lambda **_: page)
    monkeypatch.setattr(mcp_server, "MIN_BODY_BYTES", 4_000)

    for cap in range(1_500, 1_560):
        monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", cap)
        out = mcp_server.tool_get_conversation(contact="Alice")
        assert "error" not in out
        assert mcp_server._json_size(out) <= cap, cap
        assert out["count"] == 1
        assert out["results"][0]["body_truncated"] is True
