"""Opening a search hit in its own chat: ``chat_id`` on hits and in get_conversation."""

from __future__ import annotations

import json

import pytest

from saidwhen import mcp_server, search
from saidwhen.store import db
from tests._helpers import mirror_message

ALICE = "+15551234567"
BRAM = "+15557654321"


@pytest.fixture
def threads(mirror):
    db.upsert_contact(mirror, ALICE, "Alice Example", 1)
    db.upsert_contact(mirror, BRAM, "Bram Example", 2)
    db.upsert_chat(mirror, 1, "direct-alice", "", ALICE)
    db.upsert_chat(mirror, 2, "group", "Trip Planning", f"{ALICE},{BRAM}")
    db.upsert_chat(mirror, 3, "direct-bram", "", BRAM)
    db.upsert_messages(
        mirror,
        [
            mirror_message(1, "direct hello", chat_id=1, date_unix=1_700_000_001.0),
            mirror_message(2, "group cabin booked", chat_id=2, date_unix=1_700_000_002.0),
            mirror_message(
                3, "group reply", chat_id=2, date_unix=1_700_000_003.0, sender_handle=BRAM
            ),
            mirror_message(
                4, "bram only secret", chat_id=3, date_unix=1_700_000_004.0, sender_handle=BRAM
            ),
        ],
    )
    mirror.commit()
    return mirror


def test_local_search_hits_carry_chat_and_message_ids(threads):
    out = mcp_server.tool_search_messages("cabin")

    assert out["count"] == 1
    hit = out["results"][0]
    assert hit["chat_id"] == 2
    assert hit["message_id"] == 2
    assert hit["sender"] == "Alice Example"


def test_semantic_hits_carry_the_chat_id_as_an_integer(threads):
    raw = [
        {
            "chunk_id": "2_0_hash",
            "chat_id": "2",
            "start_date_unix": 1.0,
            "end_date_unix": 2.0,
            "text": "[Chat: Trip Planning]\nsnippet",
        }
    ]

    formatted = search._format_lance_results(
        threads, raw, offset=0, limit=10, effective_mode="semantic", external_api_used=True
    )
    rendered = mcp_server._render_chunk(formatted[0])

    assert formatted[0]["chat_id"] == 2
    assert rendered["chat_id"] == 2
    assert "message_id" not in rendered


def test_chat_id_opens_a_group_chat_with_the_default_scope(threads):
    page = search.get_conversation_page("Alice Example", chat_id=2)

    assert page["chat_id"] == 2
    assert [row["message_id"] for row in page["results"]] == [3, 2]
    assert {row["chat_id"] for row in page["results"]} == {2}
    assert page["total_available"] == 2


def test_contact_only_calls_are_unchanged(threads):
    page = search.get_conversation_page("Alice Example")

    assert "chat_id" not in page
    assert [row["message_id"] for row in page["results"]] == [1]


def test_chat_id_the_contact_is_not_in_fails_closed(threads):
    page = search.get_conversation_page("Alice Example", chat_id=3)

    assert page["error"]["code"] == "unknown_chat"
    assert "bram only secret" not in json.dumps(page)


def test_unknown_chat_id_fails_closed(threads):
    page = search.get_conversation_page("Alice Example", chat_id=999)

    assert page["error"]["code"] == "unknown_chat"


@pytest.mark.parametrize("chat_id", [0, -1, True, "2", 2.0, 2**63])
def test_invalid_chat_id_is_rejected_before_any_query(threads, chat_id):
    page = search.get_conversation_page("Alice Example", chat_id=chat_id)

    assert page["error"]["code"] == "invalid_request"


def test_chat_id_pages_stay_in_the_chat_and_keep_the_cursor_stable(threads):
    for rowid in range(10, 30):
        db.upsert_messages(
            threads,
            [mirror_message(rowid, f"group {rowid}", chat_id=2, date_unix=1_700_000_000.0 + rowid)],
        )
    threads.commit()

    first = search.get_conversation_page("Alice Example", chat_id=2, limit=8)
    second = search.get_conversation_page(
        "Alice Example", chat_id=2, limit=8, cursor=first["next_cursor"]
    )
    rest = search.get_conversation_page(
        "Alice Example", chat_id=2, limit=100, cursor=second["next_cursor"]
    )

    ids = [row["message_id"] for page in (first, second, rest) for row in page["results"]]
    assert len(ids) == len(set(ids)) == 22
    assert ids == sorted(ids, reverse=True)
    assert all(row["chat_id"] == 2 for page in (first, second, rest) for row in page["results"])
    assert rest["has_more"] is False


def test_tool_passes_chat_id_through_and_reports_it(threads):
    out = mcp_server.tool_get_conversation("Alice Example", chat_id=2)

    assert out["chat_id"] == 2
    assert out["count"] == 2
    assert all(row["chat_id"] == 2 for row in out["results"])


def test_tool_rejects_an_out_of_range_chat_id_before_the_backend(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "get_conversation_page",
        lambda **_: pytest.fail("backend must not run with an invalid chat_id"),
    )

    for chat_id in (0, -5, True, mcp_server.MAX_CHAT_ID + 1):
        out = mcp_server.tool_get_conversation("Alice Example", chat_id=chat_id)
        assert out["error"]["code"] == "invalid_argument", chat_id


def test_tool_unknown_chat_error_is_static_and_actionable(threads):
    out = mcp_server.tool_get_conversation("Alice Example", chat_id=3)

    assert out["error"]["code"] == "unknown_chat"
    assert "chat_id" in out["error"]["try"]
    assert "bram only secret" not in json.dumps(out)


def test_tool_schema_bounds_chat_id():
    import asyncio

    tools = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}
    schema = tools["get_conversation"].input_schema["properties"]["chat_id"]
    options = schema["anyOf"]
    integer = next(option for option in options if option.get("type") == "integer")

    assert integer["minimum"] == 1
    assert integer["maximum"] == mcp_server.MAX_CHAT_ID
    assert "search_messages" in schema["description"]


@pytest.mark.parametrize("scope", ["direct", "groups", "all"])
def test_contact_without_chats_gets_the_same_envelope_as_one_with_messages(mirror, scope):
    """The empty page left out ``order`` and ``scope``."""
    db.upsert_contact(mirror, ALICE, "Alice Example", 1)
    db.upsert_contact(mirror, BRAM, "Bram Example", 2)
    db.upsert_chat(mirror, 1, "direct-bram", "", BRAM)
    db.upsert_chat(mirror, 2, "group-bram", "Trip", f"{BRAM},+15550000009")
    db.upsert_messages(
        mirror,
        [
            mirror_message(1, "hello", chat_id=1, sender_handle=BRAM),
            mirror_message(2, "hello all", chat_id=2, sender_handle=BRAM),
        ],
    )
    mirror.commit()

    empty = search.get_conversation_page("Alice Example", scope=scope)
    filled = search.get_conversation_page("Bram Example", scope=scope)

    assert filled["count"] >= 1
    assert (empty["count"], empty["results"], empty["next_cursor"]) == (0, [], None)
    assert empty["order"] == filled["order"] == "newest_to_oldest"
    assert empty["scope"] == filled["scope"] == scope
    assert set(empty) == set(filled)

    tool = mcp_server.tool_get_conversation(contact="Alice Example", scope=scope)
    assert (tool["count"], tool["order"], tool["scope"]) == (0, "newest_to_oldest", scope)
