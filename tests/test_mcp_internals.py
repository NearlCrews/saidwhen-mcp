"""Focused coverage for mcp_server guards: bounded ints, backend errors, resources."""

from __future__ import annotations

import json
import sqlite3

import pytest

from saidwhen import mcp_server
from saidwhen.store import db


@pytest.mark.parametrize(
    "value",
    [True, False, None, "twelve", "", float("inf"), float("nan"), -1, 0, 11, 2**70],
)
def test_bounded_int_rejects_non_integers_and_out_of_range_values(value):
    out = mcp_server._bounded_int(value, name="days", minimum=1, maximum=10)

    assert isinstance(out, dict)
    assert out["error"]["code"] == "invalid_argument"
    assert out["error"]["message"] == "days must be an integer from 1 to 10."
    assert "days" in out["error"]["try"]


@pytest.mark.parametrize(("value", "expected"), [(1, 1), (10, 10), ("7", 7), (3.0, 3)])
def test_bounded_int_accepts_integers_within_range(value, expected):
    assert mcp_server._bounded_int(value, name="days", minimum=1, maximum=10) == expected


def test_positive_int_guard():
    assert mcp_server._positive_int(5) == 5
    assert mcp_server._positive_int(mcp_server.MAX_CHAT_ID) == mcp_server.MAX_CHAT_ID
    for bad in (0, -1, True, "5", 5.0, None, mcp_server.MAX_CHAT_ID + 1):
        assert mcp_server._positive_int(bad) is None, bad


@pytest.mark.parametrize(
    "failure",
    [
        sqlite3.OperationalError("unable to open /Users/private/data/imessages.db"),
        OSError("/Users/private/data is not readable"),
        RuntimeError("private lock is not owned by the current user"),
    ],
)
def test_resolve_contact_backend_failure_is_static(monkeypatch, failure):
    monkeypatch.setattr(
        mcp_server.contacts,
        "resolve_identity",
        lambda *_a, **_k: (_ for _ in ()).throw(failure),
    )

    out = mcp_server.tool_resolve_contact("Person")

    assert out["error"]["code"] == "resolve_contact_failed"
    assert out["error"]["message"] == "operation failed."
    assert "list_contacts" in out["error"]["try"]
    assert "/Users/private" not in json.dumps(out)
    assert "owned" not in json.dumps(out)


_EVERY_TOOL = {
    "search_failed": lambda: mcp_server.tool_search_messages("dinner"),
    "conversation_failed": lambda: mcp_server.tool_get_conversation("Sam Example"),
    "resolve_contact_failed": lambda: mcp_server.tool_resolve_contact("Sam Example"),
    "stats_failed": lambda: mcp_server.tool_conversation_stats("Sam Example"),
    "index_status_failed": mcp_server.tool_index_status,
    "list_conversations_failed": mcp_server.tool_list_conversations,
    "find_unreplied_failed": mcp_server.tool_find_unreplied,
    "list_contacts_failed": mcp_server.tool_list_contacts,
}


@pytest.mark.parametrize("tool", _EVERY_TOOL.values(), ids=_EVERY_TOOL)
def test_mirror_from_a_newer_version_asks_for_a_host_restart(mirror, tool):
    mirror.execute("PRAGMA user_version=999")
    db.close_conn()

    error = tool()["error"]

    assert error["code"] == "mirror_schema_too_new"
    assert "restart the MCP host" in error["try"]


@pytest.mark.parametrize(("code", "tool"), _EVERY_TOOL.items(), ids=_EVERY_TOOL)
def test_backend_failure_logs_its_type_and_nothing_else(monkeypatch, capsys, code, tool):
    secret = "/Users/private/imessages.db"

    def fail():
        raise sqlite3.DatabaseError(secret)

    monkeypatch.setattr(db, "get_conn", fail)

    out = tool()

    captured = capsys.readouterr()
    assert out["error"]["code"] == code
    assert captured.err == f"Warning: {code} (DatabaseError)\n"
    # Standard output carries the protocol.
    assert captured.out == ""
    assert secret not in json.dumps(out)


def test_contacts_resource_asks_for_a_host_restart_after_an_upgrade(mirror, monkeypatch):
    monkeypatch.setattr(mcp_server.config, "EXPOSE_CONTACT_RESOURCE", True)
    mirror.execute("PRAGMA user_version=999")
    db.close_conn()

    out = mcp_server.resource_all_contacts()

    assert out.startswith("# unavailable")
    assert "restart the MCP host" in out


@pytest.mark.parametrize(
    "bad_result",
    [
        None,
        {"status": "weird", "candidates": []},
        {"status": "unique", "candidates": "not a list"},
    ],
)
def test_resolve_contact_invalid_backend_shape_is_an_error(monkeypatch, bad_result):
    monkeypatch.setattr(mcp_server.contacts, "resolve_identity", lambda *_a, **_k: bad_result)

    out = mcp_server.tool_resolve_contact("Person")

    assert out["error"]["code"] == "resolve_contact_failed"


def test_resolve_contact_rejects_blank_and_oversized_queries(monkeypatch):
    monkeypatch.setattr(
        mcp_server.contacts,
        "resolve_identity",
        lambda *_a, **_k: pytest.fail("backend must not run"),
    )

    assert mcp_server.tool_resolve_contact("   ")["error"]["code"] == "empty_query"
    assert mcp_server.tool_resolve_contact(None)["error"]["code"] == "empty_query"  # type: ignore[arg-type]
    too_long = mcp_server.tool_resolve_contact("x" * (mcp_server.MAX_CONTACT_LEN + 1))
    assert too_long["error"]["code"] == "argument_too_long"


def test_resolve_contact_skips_non_dict_candidates(monkeypatch):
    monkeypatch.setattr(
        mcp_server.contacts,
        "resolve_identity",
        lambda *_a, **_k: {
            "status": "ambiguous",
            "query": "Person",
            "candidates": ["garbage", {"name": "Real Person", "addresses": "not-a-list"}],
        },
    )

    out = mcp_server.tool_resolve_contact("Person")

    assert out["status"] == "ambiguous"
    assert out["total_candidates"] == 2
    assert out["candidates_truncated"] is True
    assert [candidate["name"] for candidate in out["candidates"]] == ["Real Person"]
    assert out["candidates"][0]["addresses"] == []


def test_contacts_resource_is_disabled_by_default(monkeypatch):
    monkeypatch.setattr(mcp_server.config, "EXPOSE_CONTACT_RESOURCE", False)
    monkeypatch.setattr(
        mcp_server,
        "list_contacts_page",
        lambda **_: pytest.fail("the mirror must not be read while the resource is disabled"),
    )

    out = mcp_server.resource_all_contacts()

    assert out.startswith("# disabled")
    assert "list_contacts" in out


def test_contacts_resource_reports_unavailable_mirror_without_detail(monkeypatch):
    monkeypatch.setattr(mcp_server.config, "EXPOSE_CONTACT_RESOURCE", True)
    monkeypatch.setattr(
        mcp_server,
        "list_contacts_page",
        lambda **_: (_ for _ in ()).throw(sqlite3.OperationalError("/Users/private/imessages.db")),
    )

    out = mcp_server.resource_all_contacts()

    assert out.startswith("# unavailable")
    assert "/Users/private" not in out


def test_contacts_resource_reports_an_empty_mirror(monkeypatch):
    monkeypatch.setattr(mcp_server.config, "EXPOSE_CONTACT_RESOURCE", True)
    monkeypatch.setattr(
        mcp_server, "list_contacts_page", lambda **_: {"results": [], "has_more": False}
    )

    out = mcp_server.resource_all_contacts()

    assert out.startswith("# no contacts")
    assert "saidwhen-sync" in out


def test_contacts_resource_marks_a_paginated_listing_truncated(monkeypatch):
    monkeypatch.setattr(mcp_server.config, "EXPOSE_CONTACT_RESOURCE", True)
    rows = [{"name": "Alice", "address": "+15551234567"}]
    monkeypatch.setattr(
        mcp_server, "list_contacts_page", lambda **_: {"results": rows, "has_more": True}
    )

    out = mcp_server.resource_all_contacts()
    lines = out.splitlines()

    assert lines[0].startswith("# Untrusted contact data")
    assert json.loads(lines[1]) == {"name": "Alice", "address": "+15551234567"}
    assert lines[-1] == "# truncated — use list_contacts for pagination."
