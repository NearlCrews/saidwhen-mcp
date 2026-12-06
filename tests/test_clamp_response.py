"""``mcp_server._clamp_response`` — size-based truncation under MAX_RESPONSE_CHARS."""

from saidwhen import mcp_server


def _payload(n_results: int, body_size: int) -> dict:
    body = "x" * body_size
    return {
        "count": n_results,
        "total_available": n_results,
        "offset": 0,
        "has_more": False,
        "next_offset": None,
        "results": [{"body": body, "i": i} for i in range(n_results)],
    }


def test_under_cap_passthrough():
    p = _payload(3, 100)
    out = mcp_server._clamp_response(p)
    assert out is p
    assert "truncated" not in out


def test_over_cap_truncates_and_flags(monkeypatch):
    monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", 500)
    p = _payload(20, 200)  # 20*200 = 4000 chars of body alone
    out = mcp_server._clamp_response(p)
    assert "truncated" in out
    assert out["has_more"] is True
    assert out["count"] < 20
    assert out["count"] == len(out["results"])
    assert mcp_server._json_size(out) <= 500


def test_single_oversized_result_returns_bounded_error(monkeypatch):
    """An impossibly small cap must not emit an unusable pagination cursor."""
    monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", 100)
    p = _payload(1, 500)
    p["offset"] = 5
    out = mcp_server._clamp_response(p)
    assert out["error"]["code"] == "response_too_large"
    assert mcp_server._json_size(out) <= mcp_server.MAX_RESPONSE_CHARS


def test_no_results_field_passthrough():
    p = {"count": 0, "results": []}
    out = mcp_server._clamp_response(p)
    assert out is p


def test_next_offset_advances_by_kept_count(monkeypatch):
    monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", 600)
    p = _payload(20, 100)
    p["offset"] = 10
    out = mcp_server._clamp_response(p)
    assert out["next_offset"] == 10 + out["count"]


def test_utf8_byte_cap_and_fence_survive_field_truncation(monkeypatch):
    monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", 500)
    p = _payload(1, 0)
    p["results"][0]["body"] = mcp_server._fence("😀" * 500)

    out = mcp_server._clamp_response(p)

    assert mcp_server._json_size(out) <= 500
    assert out["count"] == 1
    assert out["results"][0]["body"].startswith("<MESSAGE>\n")
    assert out["results"][0]["body"].endswith("\n</MESSAGE>")
    assert out["results"][0]["body_truncated"] is True
