"""LLM-facing MCP contract: metadata clarity, actionable errors, wire shape."""

from __future__ import annotations

import asyncio
import json
import re
import threading

import jsonschema
import pytest
from mcp import Client

from saidwhen import mcp_server
from saidwhen.store import db
from tests._helpers import mirror_message

# Some hosts truncate tool descriptions at 1200 UTF-16 units and redact
# metadata that looks like a prompt-injection phrase. docs/llm-safety.md
# promises under 1,100; the suite holds 1,050 so a small wording change
# cannot silently reach the truncation point.
_MAX_DESCRIPTION_CHARS = 1_100
_DESCRIPTION_HEADROOM_CHARS = 1_050
_INJECTION_PHRASE = re.compile(
    r"\b(?:ignore|disregard)\s+(?:all\s+)?(?:previous|prior|above)\s+instructions",
    re.IGNORECASE,
)


def _tools() -> dict:
    return {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}


@pytest.fixture
def seeded(mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice Example", 1)
    db.upsert_contact(mirror, "+15550000001", "Theo One", 2)
    db.upsert_contact(mirror, "+15550000002", "Theo Two", 3)
    db.upsert_chat(mirror, 1, "alice-chat", "", "+15551234567")
    db.upsert_messages(
        mirror,
        [mirror_message(1, "dinner friday at Luigi's"), mirror_message(2, "see you soon")],
    )
    mirror.commit()
    return mirror


def test_every_tool_is_self_describing_for_small_models():
    tools = _tools()

    for name, tool in tools.items():
        description = tool.description or ""
        assert tool.title, name
        assert 0 < len(description) <= _MAX_DESCRIPTION_CHARS, (name, len(description))
        assert len(description) <= _DESCRIPTION_HEADROOM_CHARS, (name, len(description))
        assert len(description.encode("utf-16-le")) // 2 <= _DESCRIPTION_HEADROOM_CHARS, name
        assert "``" not in description, name
        assert not _INJECTION_PHRASE.search(description), name
        for prop_name, prop in tool.input_schema.get("properties", {}).items():
            assert prop.get("description"), (name, prop_name)
            # Some providers drop the optional keyword; examples live inline.
            assert "examples" not in prop, (name, prop_name)
        annotations = tool.annotations
        assert annotations.read_only_hint is True, name
        assert annotations.destructive_hint is False, name
        assert annotations.idempotent_hint is True, name
        assert annotations.open_world_hint is (name == "search_messages"), name
    assert not _INJECTION_PHRASE.search(mcp_server.mcp.instructions or "")


@pytest.mark.parametrize(
    ("tool", "siblings"),
    [
        ("search_messages", {"get_conversation", "list_conversations", "conversation_stats"}),
        ("get_conversation", {"search_messages", "resolve_contact"}),
        ("resolve_contact", {"list_contacts"}),
        ("list_contacts", {"resolve_contact"}),
        ("list_conversations", {"get_conversation", "search_messages"}),
        ("conversation_stats", {"get_conversation", "resolve_contact"}),
    ],
)
def test_descriptions_name_the_sibling_to_use_instead(tool, siblings):
    description = _tools()[tool].description
    for sibling in siblings:
        assert sibling in description, (tool, sibling)


def test_untrusted_message_guidance_is_in_every_body_returning_tool():
    tools = _tools()
    for name in (
        "search_messages",
        "get_conversation",
        "list_conversations",
        "find_unreplied",
    ):
        description = tools[name].description
        assert "<MESSAGE>" in description, name
        assert "untrusted" in description, name


@pytest.mark.parametrize(
    ("contact", "code", "hint_word"),
    [
        ("Nobody Known", "unknown_contact", "list_contacts"),
        ("Theo", "ambiguous_contact", "resolve_contact"),
    ],
)
def test_search_contact_errors_say_how_to_recover(seeded, contact, code, hint_word):
    out = mcp_server.tool_search_messages("dinner", contact=contact)

    assert out["error"]["code"] == code
    assert hint_word in out["error"]["try"]
    assert contact not in json.dumps(out)


@pytest.mark.parametrize(
    "call",
    [
        lambda: mcp_server.tool_search_messages("dinner", after="next blue moon"),
        lambda: mcp_server.tool_get_conversation("Alice", after="the other day"),
        lambda: mcp_server.tool_conversation_stats("Alice", before="whenever"),
        lambda: mcp_server.tool_list_conversations(after="recently-ish"),
    ],
)
def test_unparseable_dates_return_invalid_date_before_backend(monkeypatch, call):
    for backend in (
        "search_messages",
        "get_conversation_page",
        "conversation_stats",
        "list_conversations",
    ):
        monkeypatch.setattr(
            mcp_server,
            backend,
            lambda *_a, **_k: pytest.fail("backend must not run with a bad date"),
        )

    out = call()

    assert out["error"]["code"] == "invalid_date"
    assert "YYYY-MM-DD" in out["error"]["try"]
    assert "past 7 days" in out["error"]["try"]


def test_inverted_date_range_explains_the_order(monkeypatch):
    monkeypatch.setattr(mcp_server, "search_messages", lambda **_: pytest.fail("backend ran"))

    out = mcp_server.tool_search_messages("dinner", after="2026-05-02", before="2026-05-01")

    assert out["error"]["code"] == "invalid_date"
    assert "earlier" in out["error"]["message"]


def test_blank_optional_arguments_are_treated_as_omitted(seeded):
    search = mcp_server.tool_search_messages("dinner", contact="", after=" ", before="")
    conversation = mcp_server.tool_get_conversation("Alice", cursor="", after="")
    contacts = mcp_server.tool_list_contacts(query="  ")

    assert search["count"] == 1
    assert conversation["count"] == 2
    assert contacts["count"] == 3


def test_blank_required_contact_uses_one_error_code():
    assert mcp_server.tool_get_conversation("   ")["error"]["code"] == "missing_contact"
    assert mcp_server.tool_conversation_stats("   ")["error"]["code"] == "missing_contact"


@pytest.mark.parametrize(
    ("upstream_code", "hint_word"),
    [
        ("unknown_contact", "list_contacts"),
        ("ambiguous_contact", "resolve_contact"),
        ("invalid_pagination", "next_cursor"),
    ],
)
def test_conversation_errors_carry_static_actionable_text(monkeypatch, upstream_code, hint_word):
    monkeypatch.setattr(
        mcp_server,
        "get_conversation_page",
        lambda **_: {
            "error": {
                "code": upstream_code,
                "message": "private /Users/alice/data detail",
                "candidates": [{"name": "Private Person"}],
            }
        },
    )

    out = mcp_server.tool_get_conversation("Someone")

    assert out["error"]["code"] == upstream_code
    assert out["error"]["message"] != "operation failed."
    assert hint_word in out["error"]["try"]
    assert "/Users/alice" not in json.dumps(out)
    assert "Private Person" not in json.dumps(out)


@pytest.mark.parametrize("mode", ["semantic", "vector", "hybrid"])
def test_unavailable_semantic_search_points_back_to_local(mirror, mode):
    out = mcp_server.tool_search_messages("dinner", mode=mode)

    assert out["error"]["code"] == "semantic_unavailable"
    assert "mode='local'" in out["error"]["try"]


def test_local_search_reports_strategy_and_empty_hint(seeded):
    hit = mcp_server.tool_search_messages("what about dinner on friday?")
    miss = mcp_server.tool_search_messages("xylophone")

    assert hit["query_strategy"] == "any_terms"
    assert hit["count"] == 1
    assert miss["count"] == 0
    assert "keyword" in miss["hint"]


def _wire_calls() -> list[tuple[str, dict]]:
    return [
        ("search_messages", {"query": "dinner"}),
        ("search_messages", {"query": "dinner", "contact": "Nobody Known"}),
        ("get_conversation", {"contact": "Alice"}),
        ("get_conversation", {"contact": "Theo"}),
        ("resolve_contact", {"query": "Theo"}),
        ("list_contacts", {"query": "Theo"}),
        ("list_contacts", {"query": "zzzz-no-match"}),
        ("list_conversations", {}),
        ("find_unreplied", {"days": 0}),
        ("conversation_stats", {"contact": "Alice"}),
        ("conversation_stats", {"contact": "Alice", "after": "not a date"}),
        ("index_status", {}),
    ]


def test_wire_results_are_compact_valid_and_flag_errors(seeded, monkeypatch):
    # Sync tools run in worker threads; give each its own SQLite connection.
    monkeypatch.setattr(db, "_local", threading.local())
    tools = _tools()

    async def run() -> list[tuple[str, object]]:
        async with Client(mcp_server.mcp) as client:
            return [
                (name, await client.call_tool(name, arguments)) for name, arguments in _wire_calls()
            ]

    seen_error = seen_success = False
    for name, result in asyncio.run(run()):
        structured = result.structured_content
        assert isinstance(structured, dict), name
        jsonschema.validate(structured, tools[name].output_schema)
        [block] = result.content
        assert block.text == json.dumps(structured, ensure_ascii=False, separators=(",", ":"))
        is_error = "error" in structured
        assert bool(result.is_error) is is_error, (name, structured)
        seen_error |= is_error
        seen_success |= not is_error
    assert seen_error
    assert seen_success
