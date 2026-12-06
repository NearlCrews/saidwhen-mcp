"""``mode="auto"``, the default, is whatever the owner configured.

``IMSG_DEFAULT_SEARCH_MODE`` is ``local`` unless set, so a search leaves this
computer only when the caller asks for it or the owner chose it.
"""

from __future__ import annotations

import itertools

import pytest

from saidwhen import config, mcp_server, search
from saidwhen.store import db
from tests._helpers import seed_one_contact_chat


@pytest.mark.parametrize(
    ("raw", "expected"), [("hybrid", "hybrid"), (" Semantic ", "semantic"), ("local", "local")]
)
def test_setting_accepts_the_three_modes(monkeypatch, capsys, raw, expected):
    monkeypatch.setenv("IMSG_DEFAULT_SEARCH_MODE", raw)
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")

    assert config._default_search_mode() == expected
    assert capsys.readouterr().err == ""


def test_unknown_value_falls_back_to_local_with_a_warning(monkeypatch, capsys):
    monkeypatch.setenv("IMSG_DEFAULT_SEARCH_MODE", "vector")

    assert config._default_search_mode() == "local"
    assert "IMSG_DEFAULT_SEARCH_MODE must be one of local, semantic, hybrid" in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize(("enabled", "key"), [(False, "test-key"), (True, None)])
def test_provider_mode_needs_the_index_and_a_key(monkeypatch, capsys, enabled, key):
    monkeypatch.setenv("IMSG_DEFAULT_SEARCH_MODE", "hybrid")
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", enabled)
    monkeypatch.setattr(config, "OPENAI_API_KEY", key)

    assert config._default_search_mode() == "local"
    assert "using default local" in capsys.readouterr().err


def test_auto_resolves_to_the_configured_mode_and_explicit_modes_are_kept(monkeypatch):
    assert search.resolve_search_mode("auto") == "local"
    monkeypatch.setattr(config, "DEFAULT_SEARCH_MODE", "hybrid")

    assert search.resolve_search_mode("auto") == "hybrid"
    assert search.resolve_search_mode("local") == "local"
    assert search.resolve_search_mode("semantic") == "semantic"


def test_unnamed_mode_is_local_by_default(mirror):
    seed_one_contact_chat(mirror, ["dinner at seven"])

    hits = search.search_messages("dinner")

    assert [hit["effective_mode"] for hit in hits] == ["local"]
    assert not any(hit.get("external_api_used") for hit in hits)


def test_tool_passes_the_mode_through_and_reports_what_the_backend_ran(monkeypatch):
    seen: list[str] = []

    def recording_search(*, mode, **_kwargs):
        seen.append(mode)
        return search.SearchResults(
            effective_mode="hybrid" if mode == "auto" else "local",
            external_api_used=mode == "auto",
        )

    monkeypatch.setattr(mcp_server, "search_messages", recording_search)

    unnamed = mcp_server.tool_search_messages(query="dinner")
    named = mcp_server.tool_search_messages(query="dinner", mode="local")

    assert seen == ["auto", "local"]
    assert (unnamed["effective_mode"], named["effective_mode"]) == ("hybrid", "local")
    assert (unnamed["external_api_used"], named["external_api_used"]) == (True, False)
    assert "max_offset" in unnamed
    assert "max_offset" not in named


def test_tool_refuses_a_backend_result_without_request_facts(monkeypatch):
    monkeypatch.setattr(mcp_server, "search_messages", lambda **_: [{"text": "hit"}])

    out = mcp_server.tool_search_messages(query="dinner")

    assert out["error"]["code"] == "search_failed"


def test_unavailable_default_mode_falls_back_to_local(mirror, monkeypatch):
    seed_one_contact_chat(mirror, ["dinner at seven"])
    # Configured for hybrid, but the semantic index cannot serve right now.
    monkeypatch.setattr(config, "DEFAULT_SEARCH_MODE", "hybrid")

    hits = search.search_messages("dinner")
    assert isinstance(hits, search.SearchResults)
    assert hits.fell_back is True
    assert [hit["effective_mode"] for hit in hits] == ["local"]

    out = mcp_server.tool_search_messages(query="dinner")
    assert (out["count"], out["effective_mode"], out["external_api_used"]) == (1, "local", False)
    assert "max_offset" not in out


def test_named_semantic_mode_does_not_fall_back(mirror, monkeypatch):
    seed_one_contact_chat(mirror, ["dinner at seven"])
    monkeypatch.setattr(config, "DEFAULT_SEARCH_MODE", "hybrid")

    hits = search.search_messages("dinner", mode="hybrid")

    assert hits[0]["code"] == "semantic_unavailable"


# ---------------------------------------------------------------------------
# What a fallback discloses, and which pages may fall back
# ---------------------------------------------------------------------------


@pytest.fixture
def hybrid_default(mirror, monkeypatch):
    """Three local matches behind a hybrid default whose index is ready to answer."""
    seed_one_contact_chat(mirror, ["dinner at seven", "dinner at eight", "dinner at nine"])
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(config, "DEFAULT_SEARCH_MODE", "hybrid")
    monkeypatch.setattr(search, "_get_lance_table", object)
    return mirror


def _raise(error: Exception):
    def fail(*_args, **_kwargs):
        raise error

    return fail


def _hybrid_search_fails(monkeypatch):
    monkeypatch.setattr(search, "_get_query_embedding", lambda _query: [0.1])
    monkeypatch.setattr(search, "_search_hybrid", _raise(RuntimeError("index unreadable")))


def _index_changes_during_search(monkeypatch):
    generations = itertools.cycle([(False, 1.0), (False, 2.0)])
    monkeypatch.setattr(search, "_get_query_embedding", lambda _query: [0.1])
    monkeypatch.setattr(search, "_search_hybrid", lambda *_: [])
    monkeypatch.setattr(search, "_semantic_index_health", lambda _mirror: next(generations))


def _index_returns_an_invalid_row(monkeypatch):
    monkeypatch.setattr(search, "_get_query_embedding", lambda _query: [0.1])
    monkeypatch.setattr(search, "_search_hybrid", lambda *_: [{"chunk_id": ""}])


def _embedding_request_fails(monkeypatch):
    monkeypatch.setattr(search.openai_client, "get_openai_client", object)
    monkeypatch.setattr(
        search.openai_client, "embed_texts", _raise(RuntimeError("embedding batch failed"))
    )


@pytest.mark.parametrize(
    "fail_after_upload",
    [
        _hybrid_search_fails,
        _index_changes_during_search,
        _index_returns_an_invalid_row,
        _embedding_request_fails,
    ],
)
def test_fallback_after_the_query_was_uploaded_still_reports_the_upload(
    hybrid_default, monkeypatch, fail_after_upload
):
    fail_after_upload(monkeypatch)

    out = mcp_server.tool_search_messages(query="dinner")
    assert (out["count"], out["effective_mode"], out["external_api_used"]) == (3, "local", True)

    hits = search.search_messages("dinner")
    assert (hits.effective_mode, hits.external_api_used) == ("local", True)
    assert [hit["external_api_used"] for hit in hits] == [True, True, True]

    # A named mode does not fall back; its error row carries the same disclosure.
    named = search.search_messages("dinner", mode="hybrid")
    assert named[0]["code"] == "semantic_unavailable"
    assert named.external_api_used is True


def test_fallback_before_any_upload_reports_no_external_call(hybrid_default):
    # No key is configured, so the query embedding is never requested.
    out = mcp_server.tool_search_messages(query="dinner")

    assert (out["count"], out["effective_mode"], out["external_api_used"]) == (3, "local", False)
    assert search.search_messages("dinner", mode="hybrid").external_api_used is False


def test_auto_falls_back_only_on_the_first_page(hybrid_default, monkeypatch):
    # Sync holds the maintenance lock, so the index cannot answer.
    monkeypatch.setattr(search, "_acquire_semantic_read_lock", lambda: None)

    first = mcp_server.tool_search_messages(query="dinner", limit=2)
    assert (first["effective_mode"], first["count"], first["next_offset"]) == ("local", 2, 2)
    assert "mode='local'" in first["fallback"]
    assert "next_offset" in first["fallback"]

    # Local ranking is unrelated to hybrid ranking, so a later page must not switch.
    later = mcp_server.tool_search_messages(query="dinner", limit=2, offset=2)
    assert later["error"]["code"] == "semantic_unavailable"
    assert "mode='local'" in later["error"]["try"]
    assert search.search_messages("dinner", offset=2)[0]["code"] == "semantic_unavailable"

    continued = mcp_server.tool_search_messages(query="dinner", limit=2, offset=2, mode="local")
    assert (continued["count"], continued["effective_mode"]) == (1, "local")
    assert "fallback" not in continued


def test_search_that_did_not_fall_back_carries_no_fallback_note(hybrid_default):
    assert "fallback" not in mcp_server.tool_search_messages(query="dinner", mode="local")


def test_offset_past_the_semantic_cap_under_a_semantic_default_points_to_local(
    hybrid_default, monkeypatch
):
    past_cap = search.MAX_SEMANTIC_OFFSET + 1

    row = search.search_messages("dinner", offset=past_cap)[0]
    assert row["code"] == "invalid_argument"
    assert "mode='local'" in row["error"]

    monkeypatch.setattr(mcp_server, "search_messages", lambda **_: pytest.fail("backend ran"))
    out = mcp_server.tool_search_messages(query="dinner", offset=past_cap)
    assert out["error"]["code"] == "invalid_argument"
    assert "mode='local'" in out["error"]["try"]


@pytest.mark.parametrize(
    ("mode", "canonical"),
    [
        ("fts", "local"),
        ("vector", "semantic"),
        ("local", "local"),
        ("semantic", "semantic"),
        ("hybrid", "hybrid"),
    ],
)
def test_aliases_fold_onto_the_three_modes_a_search_runs_in(hybrid_default, mode, canonical):
    # This contact shares no chat, so a semantic mode answers without the index.
    db.upsert_contact(hybrid_default, "+15551230002", "Alice Example", 2)
    hybrid_default.commit()

    assert search.canonical_mode(mode) == canonical
    hits = search.search_messages("dinner", contact="Alice Example", mode=mode)
    assert (list(hits), hits.effective_mode, hits.external_api_used) == ([], canonical, False)


def test_fallback_validates_and_resolves_the_contact_once(hybrid_default, monkeypatch):
    # The index is switched off after the default was configured.
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", False)
    resolutions: list[str] = []
    resolve = search._resolve_contact_filter

    def counted(mirror, contact):
        resolutions.append(contact)
        return resolve(mirror, contact)

    monkeypatch.setattr(search, "_resolve_contact_filter", counted)

    hits = search.search_messages("dinner", contact="Sam Example")

    assert (len(hits), hits.fell_back, hits.contact["name"]) == (3, True, "Sam Example")
    assert resolutions == ["Sam Example"]
