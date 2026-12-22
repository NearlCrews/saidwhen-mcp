import pytest

from saidwhen import mcp_server


def test_clamp_below_min():
    assert mcp_server._clamp_limit(0) == 1
    assert mcp_server._clamp_limit(-5) == 1


def test_clamp_above_max():
    assert mcp_server._clamp_limit(999999) == mcp_server.MAX_LIMIT
    assert mcp_server._clamp_limit(100) == 100


def test_clamp_in_range():
    assert mcp_server._clamp_limit(42) == 42


def test_clamp_non_numeric_uses_default():
    assert mcp_server._clamp_limit("xyz") == 10
    assert mcp_server._clamp_limit(None, default=30) == 30


def test_validate_query_length():
    long = "x" * (mcp_server.MAX_QUERY_LEN + 1)
    assert mcp_server._validate_query(long) is not None


def test_validate_query_empty():
    assert mcp_server._validate_query("") is not None
    assert mcp_server._validate_query(None) is not None


def test_validate_query_ok():
    assert mcp_server._validate_query("restaurant") is None


def test_nul_in_any_text_argument_is_an_invalid_argument(monkeypatch):
    monkeypatch.setattr(
        mcp_server.db, "get_conn", lambda: pytest.fail("backend must not receive a NUL")
    )
    nul = "din\x00ner"
    for call in (
        lambda: mcp_server.tool_search_messages(nul),
        lambda: mcp_server.tool_search_messages("dinner", contact=nul),
        lambda: mcp_server.tool_search_messages("dinner", after=nul),
        lambda: mcp_server.tool_get_conversation(nul),
        lambda: mcp_server.tool_get_conversation("Sam Example", cursor=nul),
        lambda: mcp_server.tool_resolve_contact(nul),
        lambda: mcp_server.tool_conversation_stats(nul),
        lambda: mcp_server.tool_list_contacts(nul),
    ):
        error = call()["error"]
        assert error["code"] == "invalid_argument"
        assert "NUL" in error["message"]
