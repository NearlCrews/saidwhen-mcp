"""Correctness and privacy edge cases for the search/storage API."""

from __future__ import annotations

import base64
import json
import sqlite3
from types import SimpleNamespace

import pytest

from saidwhen import search
from saidwhen.store import contacts, db
from tests._helpers import insert_chunk, mirror_message, seed_one_contact_chat


def _ready_semantic_state(mirror) -> None:
    db.put_integration_state(
        mirror,
        search.config.SEMANTIC_INDEX_HEALTH_KEY,
        {"status": "ready", "operation": "sync"},
        updated_unix=10.0,
    )


def _cursor(payload: object) -> str:
    raw = json.dumps(payload, separators=(",", ":"), allow_nan=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "not+urlsafe!",
        _cursor({}),
        _cursor([1]),
        _cursor([1, 2, 3]),
        _cursor([float("nan"), 1]),
        _cursor([float("inf"), 1]),
        _cursor([1.0, 1.5]),
        _cursor([1.0, -1]),
        "é",
        "a" * 257,
    ],
)
def test_decode_cursor_rejects_malformed_values(cursor):
    with pytest.raises(ValueError, match="invalid conversation cursor"):
        search._decode_cursor(cursor)


def test_cursor_round_trip():
    encoded = search._encode_cursor(1_700_000_000.25, 42)
    assert search._decode_cursor(encoded) == (1_700_000_000.25, 42)


def test_get_contact_name_falls_back_when_display_name_is_null(mirror):
    mirror.execute(
        "INSERT INTO contacts(handle_id,address,display_name) VALUES(1,?,NULL)",
        ("alice@example.com",),
    )
    assert db.get_contact_names(mirror, ["alice@example.com"]) == {
        "alice@example.com": "alice@example.com"
    }


def test_contact_name_lookup_bounds_corrupt_display_value(mirror):
    mirror.execute(
        "INSERT INTO contacts(handle_id,address,display_name) VALUES(1,?,?)",
        ("alice@example.com", "x" * 10_000),
    )

    assert len(db.get_contact_names(mirror, ["alice@example.com"])["alice@example.com"]) == 512


def test_search_rejects_empty_query_before_opening_database(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )
    assert "error" in search.search_messages("   ")[0]


def test_search_rejects_unknown_mode_before_opening_database(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )
    result = search.search_messages("hello", mode="surprise")  # type: ignore[arg-type]
    assert "Unsupported search mode" in result[0]["error"]


def test_search_rejects_unhashable_mode_without_echoing_it(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )
    result = search.search_messages("hello", mode=["local"] * 1_000)  # type: ignore[arg-type]

    assert result == [{"error": "Unsupported search mode"}]


def test_cli_help_describes_bounded_contact_listing(monkeypatch, capsys):
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "--help"])

    with pytest.raises(SystemExit) as exit_info:
        search.main()

    assert exit_info.value.code == 0
    help_text = capsys.readouterr().out
    normalized_help = " ".join(help_text.split())
    assert "Maximum results or contacts (clamped to 1-100; default: 10)" in normalized_help
    assert "List up to --limit contacts from the local mirror" in normalized_help
    assert "List all contacts" not in normalized_help


def test_query_embedding_validates_and_normalizes_provider_vector(monkeypatch):
    captured = {}

    class Embeddings:
        def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                data=[
                    SimpleNamespace(
                        index=0,
                        embedding=[0] * search.config.VECTOR_DIM,
                    )
                ]
            )

    class Client:
        embeddings = Embeddings()

        def with_options(self, **kwargs):
            captured["options"] = kwargs
            return self

    monkeypatch.setattr(search.openai_client, "get_openai_client", Client)

    vector = search._get_query_embedding("query")

    assert vector == [0.0] * search.config.VECTOR_DIM
    assert captured == {
        "options": {
            "timeout": search.openai_client.OPENAI_TIMEOUT_SECONDS,
            "max_retries": 0,
        },
        "input": ["query"],
        "model": search.config.EMBED_MODEL,
        "dimensions": search.config.VECTOR_DIM,
    }


@pytest.mark.parametrize(
    "data",
    [
        [],
        [
            SimpleNamespace(index=0, embedding=[0.0] * search.config.VECTOR_DIM),
            SimpleNamespace(index=1, embedding=[0.0] * search.config.VECTOR_DIM),
        ],
        [SimpleNamespace(index=1, embedding=[0.0] * search.config.VECTOR_DIM)],
        [SimpleNamespace(index=0, embedding=[0.0])],
        [
            SimpleNamespace(
                index=0,
                embedding=[False] + [0.0] * (search.config.VECTOR_DIM - 1),
            )
        ],
        [
            SimpleNamespace(
                index=0,
                embedding=["0"] + [0.0] * (search.config.VECTOR_DIM - 1),
            )
        ],
        [
            SimpleNamespace(
                index=0,
                embedding=[float("nan")] + [0.0] * (search.config.VECTOR_DIM - 1),
            )
        ],
        [
            SimpleNamespace(
                index=0,
                embedding=[float("inf")] + [0.0] * (search.config.VECTOR_DIM - 1),
            )
        ],
    ],
)
def test_query_embedding_rejects_malformed_provider_data(monkeypatch, capsys, data):
    secret = "/private/provider/payload"

    class Embeddings:
        def create(self, **_kwargs):
            return SimpleNamespace(data=data, secret=secret)

    monkeypatch.setattr(
        search.openai_client,
        "get_openai_client",
        lambda: SimpleNamespace(embeddings=Embeddings()),
    )

    assert search._get_query_embedding("query") is None
    stderr = capsys.readouterr().err
    assert secret not in stderr
    assert "Warning: embedding batch returned" in stderr


@pytest.mark.parametrize("query", ["x" * 1001, "hello\x00world"])
def test_search_rejects_unsafe_or_oversized_query_before_database(monkeypatch, query):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )
    assert "error" in search.search_messages(query)[0]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["caf\udce9"], "Search query must be valid UTF-8 text"),
        (["dinner", "--contact", "Ren\udce9"], "contact must be valid UTF-8 text"),
        (["--conversation", "Ren\udce9"], "contact must be valid UTF-8 text"),
    ],
)
def test_undecodable_cli_text_is_refused_by_name(monkeypatch, capsys, arguments, message):
    """An undecodable argument byte reaches Python as a lone surrogate."""
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", *arguments])

    assert search._entrypoint() == 1
    assert capsys.readouterr().err == f"Error: {message}\n"


def test_search_bounds_limit_and_offset(monkeypatch):
    seen = {}
    monkeypatch.setattr(search.db, "get_conn", object)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))

    def fake_search(_mirror, _query, _handles, _after, _before, limit, offset):
        seen.update(limit=limit, offset=offset)
        return []

    monkeypatch.setattr(search, "_search_sqlite_fts", fake_search)
    assert search.search_messages("hello", limit=10**9, offset=10**9, mode="local") == []
    assert seen == {
        "limit": search._MAX_SEARCH_FETCH,
        "offset": search.MAX_OFFSET,
    }


def test_missing_contact_error_does_not_echo_contact(monkeypatch):
    private_contact = "private-contact-value"
    monkeypatch.setattr(search.db, "get_conn", object)
    monkeypatch.setattr(
        search,
        "_resolve_contact_filter",
        lambda *_: ([], "ambiguous_contact", None),
    )

    result = search.search_messages("hello", contact=private_contact)

    assert result == [{"error": "No matching contact found", "code": "ambiguous_contact"}]
    assert private_contact not in json.dumps(result)


@pytest.mark.parametrize(
    ("limit", "offset"),
    [(True, 0), (1.5, 0), (1, False), (1, "0")],
)
def test_search_rejects_non_integer_pagination_before_database(monkeypatch, limit, offset):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    assert "error" in search.search_messages("hello", limit=limit, offset=offset)[0]


@pytest.mark.parametrize("value", ["x" * 101, "today\x00"])
def test_date_parser_rejects_unsafe_text(value):
    with pytest.raises(ValueError, match="date must be"):
        search._parse_date(value)


def test_inverted_search_date_range_is_rejected_before_database(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    result = search.search_messages(
        "hello",
        after="2026-08-27",
        before="2026-08-26",
    )

    assert result == [{"error": "after must be earlier than before"}]


def test_safe_float_rejects_boolean_values():
    assert search._safe_float(True) is None  # noqa: FBT003  # bool input is the case under test


def test_semantic_result_rejects_pathological_chat_id():
    row = {
        "chunk_id": "chunk",
        "chat_id": "1" * 20,
        "text": "text",
        "start_date_unix": 1.0,
        "end_date_unix": 2.0,
    }

    with pytest.raises(search._SearchBackendError, match="invalid row"):
        search._validate_lance_results([row])


def test_semantic_result_rejects_boolean_timestamp():
    row = {
        "chunk_id": "chunk",
        "chat_id": "1",
        "text": "text",
        "start_date_unix": True,
        "end_date_unix": 2.0,
    }

    with pytest.raises(search._SearchBackendError, match="invalid row"):
        search._validate_lance_results([row])


def test_conversation_page_rejects_cursor_with_offset_before_database(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    result = search.get_conversation_page("Alice", cursor="opaque", offset=1)

    assert result["error"]["code"] == "invalid_pagination"
    assert "cannot be combined" in result["error"]["message"]


def test_conversation_page_rejects_malformed_cursor_before_database(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    result = search.get_conversation_page("Alice", cursor="not-a-cursor")

    assert result["error"]["code"] == "invalid_pagination"
    assert result["error"]["message"] == "invalid conversation cursor"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": "everywhere"},
        {"include_reactions": "false"},
        {"max_identity_candidates": True},
    ],
)
def test_conversation_page_rejects_invalid_controls_before_database(monkeypatch, kwargs):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    result = search.get_conversation_page("Alice", **kwargs)

    assert result["error"]["code"] == "invalid_request"


def test_conversation_stats_rejects_invalid_contact_before_database(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    result = search.conversation_stats("")

    assert result["error"]["code"] == "invalid_request"


def test_get_conversation_rejects_invalid_date_before_database(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    result = search.get_conversation("Alice", after="not a date")

    assert "error" in result[0]


def test_list_conversations_rejects_invalid_date_before_database(monkeypatch):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    with pytest.raises(ValueError, match="Cannot parse date"):
        search.list_conversations(after="not a date")


@pytest.mark.parametrize(
    "call",
    [
        lambda: contacts.resolve_identity(None, "Alice", max_candidates=True),
        lambda: contacts.resolve_identity(
            None,
            "Alice",
            max_values_per_candidate=1.5,
        ),
        lambda: contacts.addresses_for_identity(None, "identity", max_values="10"),
    ],
)
def test_contact_identity_limits_require_integers(call):
    with pytest.raises(ValueError, match="must be an integer"):
        call()


@pytest.mark.parametrize(
    "call",
    [
        lambda: search.list_conversations(limit=True),
        lambda: search.find_unreplied(days=1.5),
        lambda: search.list_contacts_page(offset=False),
    ],
)
def test_listing_helpers_reject_non_integer_controls_before_database(monkeypatch, call):
    monkeypatch.setattr(
        search.db,
        "get_conn",
        lambda: (_ for _ in ()).throw(AssertionError("database opened")),
    )

    with pytest.raises(ValueError, match="integer"):
        call()


def test_local_backend_error_does_not_disclose_exception(monkeypatch, capsys):
    secret = "/Users/private/messages.db"
    monkeypatch.setattr(search.db, "get_conn", object)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))

    def fail(*_args, **_kwargs):
        raise search.sqlite3.OperationalError(secret)

    monkeypatch.setattr(search, "_search_sqlite_fts", fail)
    result = search.search_messages("hello", mode="local")
    stderr = capsys.readouterr().err

    assert result == [{"error": "Local FTS search failed"}]
    assert secret not in json.dumps(result)
    assert secret not in stderr
    assert "OperationalError" in stderr


def test_semantic_backend_error_does_not_disclose_exception(mirror, monkeypatch, capsys):
    secret = "/Users/private/lancedb"
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(search, "_get_lance_table", object)
    monkeypatch.setattr(search, "_get_query_embedding", lambda _query: [0.1])
    monkeypatch.setattr(search.openai_client, "get_openai_client", object)

    def fail(*_args, **_kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(search, "_search_vector", fail)
    result = search.search_messages("hello", mode="semantic")
    stderr = capsys.readouterr().err

    assert result == [
        {
            "error": "Vector search failed; retry with mode='local'.",
            "code": "semantic_unavailable",
        }
    ]
    assert secret not in json.dumps(result)
    assert secret not in stderr
    assert "RuntimeError" in stderr


def _semantic_search_reaching_formatting(monkeypatch, failure: Exception) -> None:
    """Make semantic search send its query, then fail while reading the mirror."""
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_get_lance_table", object)
    monkeypatch.setattr(search, "_retrieve_lance_results", lambda *_args: [])

    def fail(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(search, "_format_lance_results", fail)


def test_mirror_failure_after_the_query_was_sent_is_disclosed(mirror, monkeypatch, capsys):
    secret = "/Users/private/imessages.db"
    _semantic_search_reaching_formatting(monkeypatch, sqlite3.DatabaseError(secret))

    results = search.search_messages("dinner", mode="semantic")

    assert results[0]["code"] == "semantic_unavailable"
    assert results.external_api_used is True
    captured = capsys.readouterr()
    assert "DatabaseError" in captured.err
    assert secret not in json.dumps(results) + captured.err


def test_mirror_failure_after_the_query_was_sent_still_falls_back(mirror, monkeypatch):
    seed_one_contact_chat(mirror, ["dinner plans"])
    monkeypatch.setattr(search.config, "DEFAULT_SEARCH_MODE", "semantic")
    _semantic_search_reaching_formatting(monkeypatch, sqlite3.OperationalError("locked"))

    results = search.search_messages("dinner")

    assert [row["text"] for row in results] == ["dinner plans"]
    assert results.fell_back is True
    assert results.external_api_used is True


def test_failed_local_fallback_discloses_the_query_already_sent(mirror, monkeypatch):
    monkeypatch.setattr(search.config, "DEFAULT_SEARCH_MODE", "semantic")
    _semantic_search_reaching_formatting(monkeypatch, sqlite3.OperationalError("locked"))

    def corrupt(*_args, **_kwargs):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(search, "_search_sqlite_fts", corrupt)

    results = search.search_messages("dinner")

    assert results == [{"error": "Local FTS search failed"}]
    assert results.external_api_used is True


def _tapback(rowid: int, text: str, **extra) -> dict:
    return mirror_message(
        rowid,
        text,
        associated_message_guid="p:0/guid-1",
        associated_message_type=2000,
        **extra,
    )


def test_local_search_lists_reactions_after_the_messages_they_quote(mirror):
    seed_one_contact_chat(mirror, ["see you at the marina at noon, by the second pier"])
    db.upsert_messages(
        mirror,
        [
            # Shorter and newer than the message, so both rank and date favour them.
            *(_tapback(rowid, 'Loved "marina"') for rowid in range(2, 6)),
            mirror_message(6, "the marina was lovely, thank you for the whole long day"),
        ],
    )
    mirror.commit()

    results = search.search_messages("marina", mode="local")

    assert {row["message_id"] for row in results[:2]} == {1, 6}
    assert [row["is_reaction"] for row in results] == [False, False, True, True, True, True]
    paged = [
        row["message_id"]
        for offset in range(6)
        for row in search.search_messages("marina", limit=1, offset=offset, mode="local")
    ]
    assert paged == [row["message_id"] for row in results]


def test_local_search_keeps_a_reaction_quoting_a_message_no_longer_archived(mirror):
    seed_one_contact_chat(mirror, ["unrelated"])
    db.upsert_messages(mirror, [_tapback(2, 'Loved "the gate code is on the fridge"')])
    mirror.commit()

    results = search.search_messages("gate code", mode="local")

    assert [(row["message_id"], row["is_reaction"]) for row in results] == [(2, True)]


def test_associated_row_without_a_type_is_ranked_as_a_message(mirror):
    seed_one_contact_chat(mirror, ["marina at noon"])
    untyped = mirror_message(2, "marina", associated_message_guid="p:0/guid-1")
    db.upsert_messages(mirror, [untyped])
    mirror.commit()

    results = search.search_messages("marina", mode="local")

    assert [(row["message_id"], row["is_reaction"]) for row in results] == [(2, False), (1, False)]


def test_semantic_contact_filter_is_applied_inside_lance(mirror, monkeypatch):
    handle = "+15551234567"
    db.upsert_chat(mirror, 7, "contact-chat", "", handle)
    mirror.commit()
    seen = {}

    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: ([handle], None, None))
    monkeypatch.setattr(search, "_get_lance_table", object)

    def retrieve(_table, _query, _mode, lance_filter, fetch_limit):
        seen.update(lance_filter=lance_filter, fetch_limit=fetch_limit)
        return []

    monkeypatch.setattr(search, "_retrieve_lance_results", retrieve)

    result = search.search_messages("hello", contact="Contact", mode="semantic")

    assert result == []
    assert "chat_id IN ('7')" in seen["lance_filter"]
    # The query embedding crossed the provider boundary even though no hit came back.
    assert isinstance(result, search.SearchResults)
    assert result.external_api_used is True


def test_semantic_deep_page_has_bounded_lance_fetch(mirror, monkeypatch):
    seen = {}
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(search, "_get_lance_table", object)

    def retrieve(_table, _query, _mode, _lance_filter, fetch_limit):
        seen["fetch_limit"] = fetch_limit
        return []

    monkeypatch.setattr(search, "_retrieve_lance_results", retrieve)

    assert (
        search.search_messages(
            "hello",
            limit=100,
            offset=search.MAX_SEMANTIC_OFFSET,
            mode="semantic",
        )
        == []
    )
    assert seen["fetch_limit"] == search._MAX_SEMANTIC_FETCH


def test_semantic_contact_without_shared_chat_avoids_external_api(mirror, monkeypatch):
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(
        search, "_resolve_contact_filter", lambda *_: (["nobody@example.com"], None, None)
    )
    monkeypatch.setattr(
        search,
        "_get_lance_table",
        lambda: (_ for _ in ()).throw(AssertionError("LanceDB opened")),
    )

    monkeypatch.setattr(
        search,
        "_get_query_embedding",
        lambda _query: (_ for _ in ()).throw(AssertionError("embedding requested")),
    )

    result = search.search_messages("hello", contact="Nobody", mode="semantic")

    assert result == []
    assert isinstance(result, search.SearchResults)
    assert result.external_api_used is False


def test_semantic_search_fails_closed_while_maintenance_lock_is_busy(
    mirror,
    monkeypatch,
):
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(search, "_acquire_semantic_read_lock", lambda: None)
    monkeypatch.setattr(
        search,
        "_search_semantic_locked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("semantic backend called without a lock")
        ),
    )

    result = search.search_messages("hello", mode="semantic")

    assert result == [
        {
            "error": (
                "Semantic index maintenance is in progress; retry shortly or use mode='local'."
            ),
            "code": "semantic_unavailable",
        }
    ]


def test_semantic_search_holds_lock_through_result_materialization(
    mirror,
    monkeypatch,
):
    class FakeLock:
        closed = False

        def close(self):
            self.closed = True

    lock = FakeLock()
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(search, "_acquire_semantic_read_lock", lambda: lock)

    def semantic_search(*_args, **_kwargs):
        assert lock.closed is False
        return [{"text": "materialized under lock"}]

    monkeypatch.setattr(search, "_search_semantic_locked", semantic_search)

    assert search.search_messages("hello", mode="semantic") == [{"text": "materialized under lock"}]
    assert lock.closed is True


def test_semantic_row_outside_the_window_is_dropped_not_trimmed(mirror):
    """LanceDB filters by full containment; a row that slips past it is refused."""
    db.upsert_contact(mirror, "+15551234567", "Person", 1)
    db.upsert_chat(mirror, 7, "chat", "Chat", "+15551234567")
    mirror.commit()
    raw = [
        {
            "chunk_id": "7_0_straddles",
            "chat_id": "7",
            "start_date_unix": 5.0,
            "end_date_unix": 20.0,
            "text": "[Chat: Chat | Participants: Person]\nprivate text outside the window",
        },
        {
            "chunk_id": "7_1_inside",
            "chat_id": "7",
            "start_date_unix": 11.0,
            "end_date_unix": 19.0,
            "text": "[Chat: Chat | Participants: Person]\ninside",
        },
        {"chunk_id": "7_2_undated", "chat_id": "7", "text": "no dates at all"},
    ]

    result = search._format_lance_results(
        mirror,
        raw,
        offset=0,
        limit=10,
        effective_mode="semantic",
        external_api_used=True,
        after_ts=10.0,
        before_ts=20.0,
    )
    unbounded = search._format_lance_results(
        mirror,
        raw,
        offset=0,
        limit=10,
        effective_mode="semantic",
        external_api_used=True,
    )

    assert [row["chunk_id"] for row in result] == ["7_1_inside"]
    assert "outside the window" not in json.dumps(result)
    assert [row["chunk_id"] for row in unbounded] == ["7_0_straddles", "7_1_inside", "7_2_undated"]


def test_rows_outside_the_window_do_not_shorten_or_shift_pages(mirror):
    """Filtering after the page cut returned short pages and skipped rows."""
    db.upsert_chat(mirror, 7, "chat", "Chat", "+15551234567")
    mirror.commit()

    def row(name: str, start: float) -> dict:
        return {
            "chunk_id": name,
            "chat_id": "7",
            "start_date_unix": start,
            "end_date_unix": start + 1.0,
            "text": name,
        }

    raw = [row("stray-0", 1.0), row("in-0", 11.0), row("stray-1", 2.0), row("in-1", 12.0)]
    raw += [row("in-2", 13.0), row("in-3", 14.0)]

    def page(offset: int) -> list[str]:
        formatted = search._format_lance_results(
            mirror,
            raw,
            offset=offset,
            limit=2,
            effective_mode="semantic",
            external_api_used=True,
            after_ts=10.0,
            before_ts=20.0,
        )
        return [entry["chunk_id"] for entry in formatted]

    assert [page(0), page(2), page(4)] == [["in-0", "in-1"], ["in-2", "in-3"], []]


def test_semantic_hit_names_the_participants_of_an_unnamed_chat(mirror):
    db.upsert_chat(mirror, 7, "chat", "", "+15551234567")
    db.upsert_contact(mirror, "+15551234567", "Pat Example", 1)
    mirror.commit()

    result = search._format_lance_results(
        mirror,
        [{"chunk_id": "7_0_x", "chat_id": "7", "start_date_unix": 5.0, "end_date_unix": 6.0}],
        offset=0,
        limit=10,
        effective_mode="semantic",
        external_api_used=True,
    )

    assert result[0]["participants"] == "Pat Example"


def test_semantic_search_refuses_lance_rows_that_escape_the_date_filter(mirror, monkeypatch):
    db.upsert_chat(mirror, 7, "chat", "Chat", "+15551234567")
    mirror.commit()
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(search, "_get_lance_table", object)
    escaped = {
        "chunk_id": "7_0_escaped",
        "chat_id": 7,
        "start_date_unix": 1_000.0,
        "end_date_unix": 1_000_000.0,
        "text": "private text that the filter should have excluded",
    }
    kept = {
        "chunk_id": "7_1_kept",
        "chat_id": 7,
        "start_date_unix": 1_700_000_100.0,
        "end_date_unix": 1_700_000_200.0,
        "text": "inside",
    }
    monkeypatch.setattr(
        search,
        "_retrieve_lance_results",
        lambda *_args, **_kwargs: [escaped, kept],
    )

    result = search.search_messages(
        "hello",
        mode="semantic",
        after="2023-11-14T22:00:00Z",
        before="2023-11-15T00:00:00Z",
    )

    assert [row["chunk_id"] for row in result] == ["7_1_kept"]
    assert "should have excluded" not in json.dumps(result)


@pytest.mark.parametrize(
    "health",
    [
        json.dumps({"status": "blocked", "operation": "purge"}),
        "{malformed",
    ],
)
def test_semantic_search_fails_closed_before_lance_or_embedding(mirror, monkeypatch, health):
    # Raw SQL: one case stores text that is not JSON.
    mirror.execute(
        "INSERT INTO integration_state(key,value,updated_unix) VALUES(?,?,?)",
        (search.config.SEMANTIC_INDEX_HEALTH_KEY, health, 1.0),
    )
    mirror.commit()
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(
        search,
        "_get_lance_table",
        lambda: (_ for _ in ()).throw(AssertionError("LanceDB opened")),
    )
    monkeypatch.setattr(
        search,
        "_get_query_embedding",
        lambda _query: (_ for _ in ()).throw(AssertionError("embedding requested")),
    )

    result = search.search_messages("hello", mode="semantic")

    assert result == [
        {
            "error": (
                "Semantic search is unavailable while the index is "
                "incomplete or under maintenance; use mode='local' and "
                "run saidwhen-sync after checking index_status."
            ),
            "code": "semantic_unavailable",
        }
    ]


def test_semantic_search_fails_closed_while_chunk_rebuild_is_queued(
    mirror,
    monkeypatch,
):
    db.queue_chunk_rebuilds(mirror, [1], reason="message_mutation")
    mirror.commit()
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(
        search,
        "_get_lance_table",
        lambda: (_ for _ in ()).throw(AssertionError("LanceDB opened")),
    )
    monkeypatch.setattr(
        search,
        "_get_query_embedding",
        lambda _query: (_ for _ in ()).throw(AssertionError("embedding requested")),
    )

    result = search.search_messages("private", mode="semantic")

    assert result[0]["error"].startswith("Semantic search is unavailable")


def test_semantic_gate_blocks_while_vector_deletions_are_queued(mirror):
    _ready_semantic_state(mirror)
    mirror.commit()
    assert search._semantic_index_health(mirror) == (False, 10.0)

    db.queue_vector_deletions(mirror, ["stale-chunk"])
    mirror.commit()
    blocked, version = search._semantic_index_health(mirror)
    assert blocked is True
    assert version is not None
    assert version > 10.0

    db.clear_all_vector_deletions(mirror)
    mirror.commit()
    assert search._semantic_index_health(mirror) == (False, 10.0)


def test_lance_table_helper_refuses_cached_table_while_blocked(mirror, capsys):
    db.put_integration_state(
        mirror,
        search.config.SEMANTIC_INDEX_HEALTH_KEY,
        {"status": "blocked", "operation": "purge"},
        updated_unix=1.0,
    )
    mirror.commit()
    search._lance_table_cache = object()

    assert search._get_lance_table() is None
    assert "incomplete or under maintenance" in capsys.readouterr().err


def test_lance_read_does_not_create_missing_storage(tmp_path, monkeypatch):
    missing = tmp_path / "missing-lance"
    monkeypatch.setattr(search.config, "LANCEDB_DIR", missing)

    assert search._existing_lance_row_count() is None
    assert not missing.exists()


def test_lance_table_helper_rejects_sqlite_lance_count_mismatch(
    mirror,
    monkeypatch,
    capsys,
):
    insert_chunk(mirror, "embedded", embedded=True)
    db.put_integration_state(
        mirror,
        search.config.EMBEDDING_FINGERPRINT_KEY,
        search.config.current_embedding_fingerprint(),
        updated_unix=1.0,
    )
    mirror.commit()

    class EmptyTable:
        def count_rows(self):
            return 0

    monkeypatch.setattr(search, "_open_existing_lance_table", EmptyTable)
    search._lance_table_cache = None

    assert search._get_lance_table() is None
    assert "row count does not match" in capsys.readouterr().err


def test_semantic_search_rejects_incomplete_sqlite_index(mirror, monkeypatch):
    insert_chunk(mirror, "pending", embedded=False)
    mirror.commit()
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(
        search,
        "_get_lance_table",
        lambda: (_ for _ in ()).throw(AssertionError("LanceDB opened")),
    )

    result = search.search_messages("hello", mode="semantic")

    assert result == [
        {
            "error": (
                "Semantic search is unavailable while the index is "
                "incomplete or under maintenance; use mode='local' and "
                "run saidwhen-sync after checking index_status."
            ),
            "code": "semantic_unavailable",
        }
    ]


@pytest.mark.parametrize(
    "fingerprint",
    [
        None,
        "{malformed",
        json.dumps({"model": "different-model", "dimensions": search.config.VECTOR_DIM}),
    ],
)
def test_semantic_search_rejects_missing_or_stale_embedding_fingerprint(
    mirror,
    monkeypatch,
    fingerprint,
):
    insert_chunk(mirror, "embedded", embedded=True)
    _ready_semantic_state(mirror)
    if fingerprint is not None:
        # Raw SQL: one case stores text that is not JSON.
        mirror.execute(
            "INSERT INTO integration_state(key,value,updated_unix) VALUES(?,?,?)",
            (search.config.EMBEDDING_FINGERPRINT_KEY, fingerprint, 1.0),
        )
    mirror.commit()
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(
        search,
        "_get_lance_table",
        lambda: (_ for _ in ()).throw(AssertionError("LanceDB opened")),
    )

    result = search.search_messages("hello", mode="semantic")

    assert result[0]["error"].startswith("Semantic search is unavailable")


def test_semantic_search_discards_results_if_health_generation_changes(
    mirror,
    monkeypatch,
):
    _ready_semantic_state(mirror)
    mirror.commit()
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(search, "_get_lance_table", object)

    def retrieve(*_args):
        mirror.execute(
            "UPDATE integration_state SET updated_unix=updated_unix+1 WHERE key=?",
            (search.config.SEMANTIC_INDEX_HEALTH_KEY,),
        )
        mirror.commit()
        return [{"chunk_id": "stale", "text": "deleted secret"}]

    monkeypatch.setattr(search, "_retrieve_lance_results", retrieve)

    result = search.search_messages("hello", mode="semantic")

    assert result == [
        {
            "error": (
                "Semantic index changed during search; no potentially stale "
                "results were returned. Retry or use mode='local'."
            ),
            "code": "semantic_unavailable",
        }
    ]


def test_cli_returns_failure_for_structured_search_error(monkeypatch, capsys):
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "hello"])
    monkeypatch.setattr(
        search,
        "search_messages",
        lambda **_kwargs: search.SearchResults([{"error": "backend unavailable"}]),
    )

    assert search.main() == 1
    assert "backend unavailable" in capsys.readouterr().err


def test_cli_returns_success_for_empty_valid_search(monkeypatch, capsys):
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "hello"])
    monkeypatch.setattr(search, "search_messages", lambda **_kwargs: search.SearchResults())

    assert search.main() == 0
    assert "No results found." in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "target"),
    [
        (["hello"], "search_messages"),
        (["--conversation", "Sam"], "get_conversation"),
        (["--contacts"], "list_contacts_page"),
    ],
)
@pytest.mark.parametrize(("requested", "used"), [("200", 100), ("101", 100), ("0", 1), ("-5", 1)])
def test_cli_limit_is_clamped_to_the_documented_range(monkeypatch, argv, target, requested, used):
    limits = []

    def record(*_args, limit, **_kwargs):
        limits.append(limit)
        return {"results": []} if target == "list_contacts_page" else search.SearchResults()

    monkeypatch.setattr(search, target, record)
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", *argv, "--limit", requested])

    assert search.main() == 0
    assert limits == [used]


def test_cli_limit_of_200_returns_at_most_100_results(mirror, monkeypatch, capsys):
    db.upsert_chat(mirror, 1, "chat", "", "+15551234567")
    db.upsert_messages(
        mirror,
        [
            {
                "rowid": rowid,
                "guid": f"guid-{rowid}",
                "date_unix": 1_700_000_000.0 + rowid,
                "sender_handle": "+15551234567",
                "is_from_me": 0,
                "text": f"pizza night {rowid}",
                "chat_id": 1,
            }
            for rowid in range(1, 131)
        ],
    )
    mirror.commit()
    monkeypatch.setattr(
        search.sys, "argv", ["saidwhen-search", "pizza", "--mode", "local", "-n", "200"]
    )
    printed = []
    monkeypatch.setattr(
        search, "_print_results", lambda results, **_kwargs: printed.extend(results)
    )

    assert search.main() == 0
    assert len(printed) == 100


def test_cli_boundary_hides_the_error_and_closes_its_connections(monkeypatch, capsys):
    closed = []

    def explode(**_kwargs):
        raise sqlite3.OperationalError("unable to open /Users/private/path/imessages.db")

    monkeypatch.setattr(search, "search_messages", explode)
    monkeypatch.setattr(search.openai_client, "close_clients", lambda: closed.append("openai"))
    monkeypatch.setattr(search.db, "close_conn", lambda: closed.append("db"))
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "hello"])

    assert search._entrypoint() == 1

    captured = capsys.readouterr()
    assert captured.err == (
        "ERROR: OperationalError: search failed. "
        "Check permissions, configuration, and index status.\n"
    )
    assert "private" not in captured.out + captured.err
    assert closed == ["openai", "db"]


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (KeyboardInterrupt(), 130),
        (search.SearchResults(), 0),
        (search.SearchResults([{"error": "bad"}]), 1),
    ],
)
def test_cli_boundary_always_closes_its_connections(monkeypatch, capsys, outcome, status):
    closed = []

    def run(**_kwargs):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(search, "search_messages", run)
    monkeypatch.setattr(search.openai_client, "close_clients", lambda: closed.append("openai"))
    monkeypatch.setattr(search.db, "close_conn", lambda: closed.append("db"))
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "hello"])

    assert search._entrypoint() == status
    assert closed == ["openai", "db"]


def test_cli_printers_strip_terminal_and_bidi_controls(monkeypatch, capsys):
    monkeypatch.setattr(search.config, "SHOW_MESSAGE_CONTENT", False)
    attack = "Alice\x1b]52;c;Y2xpcGJvYXJk\x07\u202eXYZ"

    search._print_results(
        [
            {
                "participants": attack,
                "start_date": "today",
                "end_date": "today",
                "relative_time": "now",
                "text": "secret",
            }
        ]
    )
    search._print_conversation(
        [
            {
                "start_date": "today",
                "end_date": attack,
                "relative_time": "now",
                "text": "secret",
            }
        ]
    )
    search._print_contacts([{"name": attack, "address": "person@example.com\x1b"}])

    output = capsys.readouterr().out
    assert "\x1b" not in output
    assert "\x07" not in output
    assert "\u202e" not in output
    assert "Alice" in output


def test_cli_conversation_names_who_sent_each_message(mirror, monkeypatch, capsys):
    monkeypatch.setattr(search.config, "SHOW_MESSAGE_CONTENT", True)
    seed_one_contact_chat(mirror, ["are you coming?"])
    db.upsert_messages(mirror, [mirror_message(2, "yes, leaving now", is_from_me=1)])
    mirror.commit()
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "--conversation", "Sam Example"])

    assert search.main() == 0

    lines = [line for line in capsys.readouterr().out.splitlines() if line]
    assert "Sam Example" in lines[0]
    assert lines[1] == "are you coming?"
    assert "Me" in lines[2]
    assert lines[3] == "yes, leaving now"


@pytest.mark.parametrize("texts", [["dinner plans"], []])
def test_cli_says_when_local_results_replace_the_configured_mode(
    mirror, monkeypatch, capsys, texts
):
    seed_one_contact_chat(mirror, texts)
    monkeypatch.setattr(search.config, "DEFAULT_SEARCH_MODE", "semantic")
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "dinner"])

    assert search.main() == 0
    assert "semantic search is unavailable; showing local results" in capsys.readouterr().err

    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "dinner", "--mode", "local"])
    assert search.main() == 0
    assert "unavailable" not in capsys.readouterr().err


def test_cli_returns_failure_for_conversation_error(monkeypatch, capsys):
    monkeypatch.setattr(
        search.sys,
        "argv",
        ["saidwhen-search", "--conversation", "Nobody"],
    )
    monkeypatch.setattr(
        search,
        "get_conversation",
        lambda *_args, **_kwargs: [{"error": "unknown contact"}],
    )

    assert search.main() == 1
    assert "unknown contact" in capsys.readouterr().err


def test_redacted_cli_output_does_not_leak_preview(monkeypatch, capsys):
    monkeypatch.setattr(search.config, "SHOW_MESSAGE_CONTENT", False)
    private_preview = "private first line"
    search._print_results(
        [
            {
                "participants": "Alice",
                "start_date": "now",
                "end_date": "now",
                "text": private_preview,
            }
        ]
    )
    output = capsys.readouterr().out
    assert private_preview not in output
    assert f"[redacted: {len(private_preview)} chars]" in output


def test_get_conversation_uses_raw_shared_chat_when_chunks_absent(mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "alice-chat", "", "+15551234567")
    db.upsert_messages(mirror, [mirror_message(1, "direct text", date_unix=1_700_000_000.0)])
    mirror.commit()

    result = search.get_conversation("Alice")
    assert [row["text"] for row in result] == ["direct text"]
    assert result[0]["is_direct"] is True


def test_get_conversation_ignores_stale_chunk_documents(mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "alice-chat", "", "+15551234567")
    db.upsert_messages(mirror, [mirror_message(1, "authoritative edit", date_unix=1_700_000_000.0)])
    mirror.execute(
        """
        INSERT INTO chunks(
            chunk_id,chat_id,chunk_index,start_date_unix,end_date_unix,
            participants,document,embedded
        ) VALUES(?,?,?,?,?,?,?,?)
        """,
        (
            "stale-chunk",
            1,
            0,
            1_700_000_000.0,
            1_700_000_000.0,
            "+15551234567",
            "deleted stale body",
            1,
        ),
    )
    mirror.commit()

    result = search.get_conversation("Alice")

    assert [row["text"] for row in result] == ["authoritative edit"]
    assert "deleted stale body" not in json.dumps(result)


def test_retracted_incoming_message_does_not_create_unreplied_thread(mirror):
    now = search.datetime.now(tz=search.UTC).timestamp()
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "alice-chat", "", "+15551234567")
    outgoing = mirror_message(1, "already answered", date_unix=now - 200)
    outgoing["is_from_me"] = 1
    retracted = mirror_message(2, "[unsent]", date_unix=now - 100)
    retracted["date_retracted"] = 42
    db.upsert_messages(mirror, [outgoing, retracted])
    mirror.commit()

    assert search.find_unreplied(days=0) == []
    conversations = search.list_conversations()
    assert conversations[0]["last_message_preview"] == "already answered"
    assert conversations[0]["message_count"] == 1


def test_list_conversations_counts_the_date_window_and_the_whole_chat(mirror):
    base = 1_700_000_000.0
    db.upsert_chat(mirror, 1, "active-chat", "Active", "+15551234567")
    db.upsert_chat(mirror, 2, "quiet-chat", "Quiet", "+15559999999")
    db.upsert_messages(
        mirror,
        [
            mirror_message(1, "before the window", date_unix=base),
            mirror_message(2, "inside the window", date_unix=base + 200),
            mirror_message(3, "latest", date_unix=base + 300),
            mirror_message(4, "only before the window", chat_id=2, date_unix=base + 50),
        ],
    )
    mirror.commit()
    after = search.datetime.fromtimestamp(base + 100, tz=search.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    windowed = search.list_conversations(after=after)
    unbounded = search.list_conversations()

    assert [row["chat_id"] for row in windowed] == [1]
    assert windowed[0]["window_message_count"] == windowed[0]["message_count"] == 2
    assert windowed[0]["total_message_count"] == 3
    assert windowed[0]["last_message_preview"] == "latest"
    assert [(row["chat_id"], row["window_message_count"]) for row in unbounded] == [(1, 3), (2, 1)]
    assert [row["chat_id"] for row in search.list_conversations(limit=1, offset=1)] == [2]


def test_empty_shared_chat_date_window_does_not_leak_name_mentions(mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "alice-chat", "", "+15551234567")
    db.upsert_chat(mirror, 2, "other-chat", "", "+15559999999")
    db.upsert_messages(mirror, [mirror_message(1, "old direct text", date_unix=1_700_000_000.0)])
    db.upsert_messages(
        mirror,
        [
            mirror_message(
                2,
                "Alice mentioned elsewhere",
                chat_id=2,
                date_unix=1_900_000_000.0,
                sender_handle="+15559999999",
            )
        ],
    )
    mirror.commit()

    result = search.get_conversation("Alice", after="2030-01-01")
    assert result == []


def test_unreplied_thread_without_sender_handle_names_unknown_contact(mirror):
    now = search.datetime.now(tz=search.UTC).timestamp()
    db.upsert_chat(mirror, 1, "chat", "", "+15551234567")
    incoming = mirror_message(1, "hello?", date_unix=now - 100)
    incoming["sender_handle"] = None
    db.upsert_messages(mirror, [incoming])
    mirror.commit()

    assert [row["contact"] for row in search.find_unreplied(days=0)] == ["Unknown"]


def test_conversation_stats_reports_public_contact_error_codes(mirror):
    db.upsert_contact(mirror, "+15550000001", "Theo One", 1)
    db.upsert_contact(mirror, "+15550000002", "Theo Two", 2)
    mirror.commit()

    assert search.conversation_stats("Theo")["error"]["code"] == "ambiguous_contact"
    assert search.conversation_stats("Nobody")["error"]["code"] == "unknown_contact"
    assert search.get_conversation("Nobody") == [
        {"error": "No matching contact found", "code": "unknown_contact"}
    ]


def _statements_run(mirror, call) -> list[str]:
    statements: list[str] = []
    mirror.set_trace_callback(statements.append)
    try:
        call()
    finally:
        mirror.set_trace_callback(None)
    return statements


def test_filtered_contact_page_counts_its_matches_in_the_page_statement(mirror):
    for index in range(1, 6):
        db.upsert_contact(mirror, f"+1555123000{index}", f"Alice Example {index}", index)
    db.upsert_contact(mirror, "+15551230009", "Bram Example", 9)
    mirror.commit()

    first = search.list_contacts_page(limit=2, query="alice")
    last = search.list_contacts_page(limit=2, offset=4, query="alice")
    assert (first["count"], first["total_available"], first["next_offset"]) == (2, 5, 2)
    assert (last["count"], last["total_available"], last["has_more"]) == (1, 5, False)
    assert search.list_contacts_page()["total_available"] == 6

    def filters_run(**kwargs) -> int:
        statements = _statements_run(mirror, lambda: search.list_contacts_page(**kwargs))
        return sum("FROM contacts c WHERE" in statement for statement in statements)

    assert filters_run(limit=2, query="alice") == 1
    assert filters_run(query="nobody") == 1


def test_contact_page_past_the_end_still_reports_the_total(mirror):
    for index in range(1, 4):
        db.upsert_contact(mirror, f"+1555123000{index}", f"Alice Example {index}", index)
    mirror.commit()

    past_end = search.list_contacts_page(limit=2, offset=10, query="alice")
    nothing = search.list_contacts_page(query="nobody")

    assert (past_end["results"], past_end["total_available"], past_end["has_more"]) == (
        [],
        3,
        False,
    )
    assert (nothing["results"], nothing["total_available"], nothing["next_offset"]) == (
        [],
        0,
        None,
    )
