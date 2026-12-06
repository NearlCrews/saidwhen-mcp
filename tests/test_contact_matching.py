"""Tiered, folded contact matching and the activity that orders candidates."""

from __future__ import annotations

import pytest

from saidwhen import config, mcp_server, search
from saidwhen.store import contacts, db
from tests._helpers import mirror_message
from tests._provider_contacts import add_alias, nth_address

_PEOPLE = (
    "José Example",
    "Sam J. Example",
    "Samuel Other",
    "Pat O’Hara",
    "Al Example",
    "Sally Example",
    "Theo Example",
    "Theodora Other",
)


def _direct_chat(mirror, chat_id: int, address: str, dates: list[float], **extra) -> None:
    db.upsert_chat(mirror, chat_id, f"chat-{chat_id}", "", address)
    db.upsert_messages(
        mirror,
        [
            mirror_message(
                chat_id * 1_000 + index, "hello", chat_id=chat_id, date_unix=date, **extra
            )
            for index, date in enumerate(dates)
        ],
    )


def _names(result: dict) -> list[str]:
    return [candidate["name"] for candidate in result["candidates"]]


@pytest.fixture
def people(mirror):
    for index, name in enumerate(_PEOPLE, start=1):
        db.upsert_contact(mirror, nth_address(index), name, index)
    mirror.commit()
    return mirror


@pytest.mark.parametrize(
    ("query", "name", "match"),
    [
        ("Jose Example", "José Example", "exact"),
        ("Sam Example", "Sam J. Example", "word"),
        ("Example, Sam", "Sam J. Example", "word"),
        ("Pat O'Hara", "Pat O’Hara", "exact"),
        ("pat o`hara", "Pat O’Hara", "exact"),
        ("Al", "Al Example", "word"),
        ("Theo", "Theo Example", "word"),
        ("Sam", "Sam J. Example", "word"),
        ("  JOSÉ   example ", "José Example", "exact"),
        ("Theod", "Theodora Other", "prefix"),
        ("Sam Oth", "Samuel Other", "prefix"),
        ("heodor", "Theodora Other", "partial"),
    ],
)
def test_names_resolve_uniquely_through_the_strongest_tier(people, query, name, match):
    result = contacts.resolve_identity(people, query)

    assert result["status"] == "unique"
    assert result["match"] == match
    assert result["former_name"] is False
    assert result["total_candidates"] == 1
    assert _names(result) == [name]


def test_a_stronger_tier_hides_every_weaker_match(people):
    # "Example" is a whole word of five names; "Samuel Other" is not reached
    # by the word tier even though "Sam" is a prefix of "Samuel".
    by_word = contacts.resolve_identity(people, "Example")
    assert by_word["status"] == "ambiguous"
    assert by_word["match"] == "word"
    assert sorted(_names(by_word)) == [
        "Al Example",
        "José Example",
        "Sally Example",
        "Sam J. Example",
        "Theo Example",
    ]

    by_prefix = contacts.resolve_identity(people, "Sa")
    assert by_prefix["match"] == "prefix"
    assert sorted(_names(by_prefix)) == ["Sally Example", "Sam J. Example", "Samuel Other"]

    by_part = contacts.resolve_identity(people, "ample")
    assert by_part["match"] == "partial"
    assert by_part["total_candidates"] == 5

    nobody = contacts.resolve_identity(people, "Zed")
    assert nobody["status"] == "not_found"
    assert nobody["match"] is None
    assert nobody["former_name"] is False
    assert nobody["candidates"] == []


def test_prefix_tier_is_reached_only_when_no_whole_word_matches(mirror):
    db.upsert_contact(mirror, nth_address(1), "Theodora Other", 1)
    mirror.commit()
    assert contacts.resolve_identity(mirror, "Theo")["match"] == "prefix"

    db.upsert_contact(mirror, nth_address(2), "Theo Example", 2)
    mirror.commit()
    result = contacts.resolve_identity(mirror, "Theo")
    assert (result["status"], result["match"]) == ("unique", "word")
    assert _names(result) == ["Theo Example"]


def test_exact_name_outranks_a_longer_name_holding_the_same_word(mirror):
    db.upsert_contact(mirror, nth_address(1), "Sam", 1)
    db.upsert_contact(mirror, nth_address(2), "Sam Example", 2)
    mirror.commit()

    result = contacts.resolve_identity(mirror, "sam")

    assert (result["status"], result["match"]) == ("unique", "exact")
    assert result["candidates"][0]["addresses"] == [nth_address(1)]


def test_nickname_and_unknown_alias_sources_are_searched_as_names(mirror):
    db.upsert_contact(mirror, nth_address(1), "Alexandra Example", 1)
    add_alias(mirror, nth_address(1), "Alexandra Example", person_key="apple:p1")
    add_alias(mirror, nth_address(1), "Lexi", source="apple-nickname", person_key="apple:p1")
    add_alias(mirror, nth_address(1), "Zándor’s Friend", source="some-future-source")
    db.upsert_contact(mirror, nth_address(2), "Alice Example or Bram Example", 2)
    add_alias(
        mirror,
        nth_address(2),
        "Alice Example or Bram Example",
        source="apple",
        person_key=f"shared:{nth_address(2)}",
    )
    mirror.commit()

    by_nickname = contacts.resolve_identity(mirror, "lexi")
    assert (by_nickname["status"], by_nickname["match"]) == ("unique", "exact")
    assert _names(by_nickname) == ["Alexandra Example"]
    assert by_nickname["candidates"][0]["identity_key"] == "apple:p1"
    assert by_nickname["candidates"][0]["sources"] == [
        "apple",
        "apple-nickname",
        "some-future-source",
    ]
    assert _names(contacts.resolve_identity(mirror, "zandors friend")) == ["Alexandra Example"]

    shared = contacts.resolve_identity(mirror, "Bram Example")
    assert (shared["status"], shared["match"]) == ("unique", "word")
    assert shared["candidates"][0]["identity_key"] == f"shared:{nth_address(2)}"


def test_addresses_match_exactly_or_by_substring_not_by_word(mirror):
    db.upsert_contact(mirror, "sam.other@example.com", "sam.other@example.com", 1)
    db.upsert_contact(mirror, nth_address(2), "Sam Example", 2)
    mirror.commit()

    # An unresolved address is not a name: "sam" inside it is only a partial
    # match, so the person named Sam wins on whole words.
    by_name = contacts.resolve_identity(mirror, "Sam")
    assert (by_name["status"], by_name["match"]) == ("unique", "word")
    assert _names(by_name) == ["Sam Example"]

    exact = contacts.resolve_identity(mirror, "SAM.Other@Example.com")
    assert (exact["status"], exact["match"]) == ("unique", "exact")
    partial = contacts.resolve_identity(mirror, "sam.oth")
    assert (partial["status"], partial["match"]) == ("unique", "partial")
    assert partial["candidates"][0]["identity_key"] == "address:sam.other@example.com"
    digits = contacts.resolve_identity(mirror, "123-0002")
    assert (digits["status"], digits["match"]) == ("unique", "partial")


@pytest.mark.parametrize("query", ["%", "_", "a_b", "100%", "\\", "' OR 1=1 --", '"'])
def test_query_punctuation_is_never_a_wildcard_or_sql(people, query):
    db.upsert_contact(people, nth_address(20), "Axb Example", 20)
    people.commit()

    assert contacts.resolve_identity(people, query)["status"] == "not_found"
    assert search.list_contacts_page(query=query)["total_available"] == 0


def test_symbol_only_names_still_match_as_written(mirror):
    # A name with no letter or digit has nothing to fold, so it is compared
    # as written and still equals itself.
    db.upsert_contact(mirror, nth_address(1), "★", 1)
    db.upsert_contact(mirror, nth_address(2), "Mom ★", 2)
    db.upsert_contact(mirror, nth_address(3), "Dad ★", 3)
    db.upsert_contact(mirror, nth_address(4), "❤️", 4)
    mirror.commit()

    exact = contacts.resolve_identity(mirror, "★")
    assert (exact["status"], exact["match"]) == ("unique", "exact")
    assert exact["candidates"][0]["addresses"] == [nth_address(1)]
    heart = contacts.resolve_identity(mirror, "❤️")
    assert (heart["status"], heart["match"]) == ("unique", "exact")
    assert heart["candidates"][0]["addresses"] == [nth_address(4)]
    assert contacts.resolve_identity(mirror, "mom")["match"] == "exact"
    assert contacts.resolve_identity(mirror, "☆")["status"] == "not_found"
    listed = search.list_contacts_page(query="★")
    assert [row["address"] for row in listed["results"]] == [nth_address(1)]


def test_symbols_beside_a_name_are_not_part_of_it(mirror):
    db.upsert_contact(mirror, nth_address(2), "Mom ★", 2)
    db.upsert_contact(mirror, nth_address(3), "Dad ★", 3)
    mirror.commit()

    assert contacts.resolve_identity(mirror, "★")["status"] == "not_found"
    decorated = contacts.resolve_identity(mirror, "★ mom")
    assert (decorated["status"], decorated["match"]) == ("unique", "exact")
    assert _names(decorated) == ["Mom ★"]


def test_a_query_longer_than_any_name_skips_the_word_tiers(people):
    words = [f"word{index}" for index in range(contacts._MAX_QUERY_WORDS + 1)]
    long_name = " ".join(words)
    db.upsert_contact(people, nth_address(30), long_name, 30)
    people.commit()

    exact = contacts.resolve_identity(people, long_name.upper())
    assert (exact["status"], exact["match"]) == ("unique", "exact")
    reordered = contacts.resolve_identity(people, " ".join(reversed(words)))
    assert reordered["status"] == "not_found"


def test_former_names_are_searched_only_when_nothing_current_matches(mirror):
    db.upsert_contact(mirror, nth_address(1), "Arlo Example", 1)
    add_alias(mirror, nth_address(1), "Arlo Example", person_key="apple:p1", last_seen=2.0)
    add_alias(mirror, nth_address(1), "Robin Example", current=False, person_key="apple:p1")
    db.upsert_contact(mirror, nth_address(2), "Robina Other", 2)
    add_alias(mirror, nth_address(2), "Robina Other", person_key="apple:p2")
    mirror.commit()

    # A weak current match (prefix) still hides an exact-word former name.
    current = contacts.resolve_identity(mirror, "Robin")
    assert (current["status"], current["match"]) == ("unique", "prefix")
    assert current["former_name"] is False
    assert _names(current) == ["Robina Other"]

    former = contacts.resolve_identity(mirror, "robin example")
    assert (former["status"], former["match"]) == ("unique", "exact")
    assert former["former_name"] is True
    assert _names(former) == ["Arlo Example"]
    assert former["candidates"][0]["aliases"] == ["Arlo Example", "Robin Example"]

    former_word = contacts.resolve_identity(mirror, "Example, Robin")
    assert (former_word["match"], former_word["former_name"]) == ("word", True)


def test_an_address_with_only_retired_aliases_is_its_own_identity(mirror):
    kept, removed = nth_address(1), nth_address(2)
    db.upsert_contact(mirror, kept, "Alice Example", 1)
    add_alias(mirror, kept, "Alice Example", person_key="apple:p1", last_seen=2.0)
    # The number was removed from Alice's card: its name reverted to the raw
    # address and its only alias is retired.
    db.upsert_contact(mirror, removed, removed, 2)
    add_alias(mirror, removed, "Alice Example", current=False, person_key="apple:p1")
    add_alias(mirror, removed, "Old Desk Line", current=False, person_key="apple:p1")
    mirror.commit()

    alice = contacts.resolve_identity(mirror, "Alice Example")
    assert (alice["status"], alice["match"], alice["former_name"]) == ("unique", "exact", False)
    assert alice["candidates"][0]["identity_key"] == "apple:p1"
    assert alice["candidates"][0]["addresses"] == [kept]
    assert contacts.addresses_for_identity(mirror, "apple:p1") == [kept]

    by_number = contacts.resolve_identity(mirror, removed)
    assert by_number["candidates"][0]["identity_key"] == f"address:{removed}"
    assert by_number["candidates"][0]["addresses"] == [removed]

    by_old_name = contacts.resolve_identity(mirror, "Old Desk Line")
    assert (by_old_name["status"], by_old_name["former_name"]) == ("unique", True)
    assert by_old_name["candidates"][0]["identity_key"] == f"address:{removed}"
    assert _names(by_old_name) == [removed]

    handles, error, matched = search._resolve_contact_filter(mirror, "Alice Example")
    assert (handles, error) == ([kept], None)
    assert matched is not None
    assert (matched["name"], matched["match"], matched["former_name"]) == (
        "Alice Example",
        "exact",
        False,
    )


def test_unique_addresses_come_from_the_identity_unless_it_was_cut_short(mirror, monkeypatch):
    first, second = nth_address(1), nth_address(2)
    for handle_id, address in enumerate((first, second), start=1):
        db.upsert_contact(mirror, address, "Alice Example", handle_id)
        add_alias(mirror, address, "Alice Example", person_key="apple:p1")
    mirror.commit()
    full_reads: list[str] = []
    real_read = contacts.addresses_for_identity

    def counting_read(conn, identity_key, **kwargs):
        full_reads.append(identity_key)
        return real_read(conn, identity_key, **kwargs)

    monkeypatch.setattr(contacts, "addresses_for_identity", counting_read)

    identity, addresses = contacts.resolve_unique_addresses(
        mirror, "Alice Example", max_candidates=5, max_values=5
    )
    assert addresses == [first, second]
    assert addresses is not identity["candidates"][0]["addresses"]
    assert full_reads == []

    # A presentation cap below the person's address count: the full set is read.
    identity, addresses = contacts.resolve_unique_addresses(
        mirror, "Alice Example", max_candidates=5, max_values=1
    )
    assert identity["candidates"][0]["addresses"] == [first]
    assert addresses == [first, second]
    assert full_reads == ["apple:p1"]

    # A set too large to operate on is still refused, not returned.
    monkeypatch.setattr(contacts, "DEFAULT_OPERATIONAL_ADDRESS_LIMIT", 1)
    monkeypatch.setattr(
        contacts,
        "addresses_for_identity",
        lambda conn, key: real_read(conn, key, max_values=1),
    )
    with pytest.raises(RuntimeError, match="operational address limit"):
        contacts.resolve_unique_addresses(mirror, "Alice Example", max_candidates=5, max_values=5)

    _identity, addresses = contacts.resolve_unique_addresses(
        mirror, "Nobody Example", max_candidates=5, max_values=5
    )
    assert addresses is None


def test_phone_query_digits_needs_no_normalization(monkeypatch):
    def unexpected_parse(_phone: str) -> str:
        raise AssertionError("the digits do not need the phone parser")

    monkeypatch.setattr(contacts, "normalize_phone", unexpected_parse)

    assert contacts.phone_query_digits("(555) 123-4567") == "5551234567"
    assert contacts.phone_query_digits("555-12") is None
    assert contacts.phone_query_digits("Alice 5551234567") is None


@pytest.fixture
def theo_family(mirror):
    """Five people named Theo with different one-on-one histories."""
    for index, name in enumerate(
        ["Theo Old", "Theo Recent", "Theo Silent", "Theo Silent", "Theo Group"], start=1
    ):
        db.upsert_contact(mirror, nth_address(index), name, index)
    _direct_chat(mirror, 1, nth_address(1), [1_700_000_000.0, 1_700_000_060.0])
    _direct_chat(mirror, 2, nth_address(2), [1_800_000_000.0])
    # A tapback is newer than the real message and must not count.
    db.upsert_messages(
        mirror,
        [
            mirror_message(
                2_900,
                "Liked “hello”",
                chat_id=2,
                date_unix=1_900_000_000.0,
                associated_message_guid="guid-2000",
                associated_message_type=2_001,
            )
        ],
    )
    # A group chat is not a one-on-one exchange, however recent.
    db.upsert_chat(mirror, 5, "chat-5", "Group", f"{nth_address(5)},{nth_address(1)}")
    db.upsert_messages(mirror, [mirror_message(5_000, "hi all", chat_id=5, date_unix=2e9)])
    mirror.commit()
    return mirror


def test_candidates_are_ordered_by_recency_then_name_then_identity(theo_family):
    result = contacts.resolve_identity(theo_family, "Theo", include_activity=True)

    assert (result["status"], result["match"]) == ("ambiguous", "word")
    assert [
        (c["name"], c["identity_key"], c["last_message"], c["message_count"])
        for c in result["candidates"]
    ] == [
        ("Theo Recent", f"address:{nth_address(2)}", config.format_ts(1_800_000_000.0), 1),
        ("Theo Old", f"address:{nth_address(1)}", config.format_ts(1_700_000_060.0), 2),
        ("Theo Group", f"address:{nth_address(5)}", None, 0),
        ("Theo Silent", f"address:{nth_address(3)}", None, 0),
        ("Theo Silent", f"address:{nth_address(4)}", None, 0),
    ]
    assert contacts.resolve_identity(theo_family, "Theo", include_activity=True) == result


def test_equal_last_message_times_fall_back_to_name(mirror):
    for index, name in enumerate(["Theo Beta", "Theo Alpha"], start=1):
        db.upsert_contact(mirror, nth_address(index), name, index)
        _direct_chat(mirror, index, nth_address(index), [1_700_000_000.0])
    mirror.commit()

    result = contacts.resolve_identity(mirror, "Theo")

    assert _names(result) == ["Theo Alpha", "Theo Beta"]


def test_candidate_cap_keeps_the_most_recent_and_reports_truncation(theo_family):
    result = contacts.resolve_identity(theo_family, "Theo", max_candidates=2, include_activity=True)

    assert _names(result) == ["Theo Recent", "Theo Old"]
    assert result["total_candidates"] == 5
    assert result["candidates_truncated"] is True
    assert result["status"] == "ambiguous"


def test_activity_matches_conversation_stats_and_spans_every_address(mirror):
    phone, email = nth_address(1), "alice@example.com"
    for handle_id, address in enumerate((phone, email), start=1):
        db.upsert_contact(mirror, address, "Alice Example", handle_id)
        add_alias(mirror, address, "Alice Example", person_key="apple:p1")
    _direct_chat(mirror, 1, phone, [1_700_000_000.0, 1_700_000_100.0])
    _direct_chat(mirror, 2, email, [1_750_000_000.0])
    db.upsert_messages(
        mirror,
        [
            mirror_message(
                9_000,
                "Loved “hello”",
                chat_id=2,
                date_unix=1_760_000_000.0,
                associated_message_guid="guid-2000",
                associated_message_type=2_000,
            )
        ],
    )
    mirror.commit()

    candidate = contacts.resolve_identity(mirror, "alice", include_activity=True)["candidates"][0]
    stats = search.conversation_stats("Alice Example")

    assert candidate["message_count"] == stats["total"] == 3
    assert candidate["last_message"] == stats["last_message"]
    assert candidate["last_message"] == config.format_ts(1_750_000_000.0)


def test_activity_is_opt_in_for_internal_callers(theo_family):
    result = contacts.resolve_identity(theo_family, "Theo Recent")

    assert result["status"] == "unique"
    assert "last_message" not in result["candidates"][0]
    assert "message_count" not in result["candidates"][0]


def test_each_stored_name_is_folded_once_per_lookup(people):
    folded: list[str] = []

    def counting_fold(value):
        folded.append(value)
        return db.fold_name(str(value)) if value is not None else ""

    people.create_function("FOLD_NAME", 1, counting_fold, deterministic=True)

    assert contacts.resolve_identity(people, "Sam J Example")["match"] == "exact"

    assert sorted(folded) == sorted(_PEOPLE)


def test_names_are_compared_within_the_mirror_field_limit(people, monkeypatch):
    monkeypatch.setattr(config, "MIRROR_CONTACT_MAX_FIELD_CHARS", 9)

    assert contacts.resolve_identity(people, "Theodora")["status"] == "unique"
    assert contacts.resolve_identity(people, "Other")["status"] == "not_found"
    assert search.list_contacts_page(query="Other")["total_available"] == 0


def test_list_contacts_filter_folds_accents_apostrophes_and_punctuation(people):
    add_alias(people, nth_address(6), "Sal-ly", source="apple-nickname")
    people.commit()

    def addresses(query: str) -> list[str]:
        return [row["address"] for row in search.list_contacts_page(query=query)["results"]]

    assert addresses("jose") == [nth_address(1)]
    assert addresses("JOSÉ ex") == [nth_address(1)]
    assert addresses("o'har") == addresses("ohar") == addresses("O’HAR") == [nth_address(4)]
    assert addresses("sam j ex") == addresses("Sam J. Ex") == [nth_address(2)]
    assert addresses("sal ly") == [nth_address(6)]
    assert addresses("0003") == [nth_address(3)]
    assert addresses("zed") == []


def test_list_contacts_folded_filter_pages_are_exact_and_stable(mirror):
    names = ["Noël Example", "Noel Other", "NOÉL Third", "No Fourth", "Alice Example"]
    for index, name in enumerate(names, start=1):
        db.upsert_contact(mirror, nth_address(index), name, index)
    mirror.commit()

    first = search.list_contacts_page(query="noel", limit=2)
    second = search.list_contacts_page(query="noel", limit=2, offset=first["next_offset"])

    assert first["total_available"] == second["total_available"] == 3
    assert (first["count"], first["has_more"], first["next_offset"]) == (2, True, 2)
    assert (second["count"], second["has_more"], second["next_offset"]) == (1, False, None)
    # The existing order is by name, compared ASCII-case-insensitively.
    assert [row["name"] for row in (*first["results"], *second["results"])] == [
        "Noel Other",
        "NOÉL Third",
        "Noël Example",
    ]
    assert search.list_contacts_page(query="noel", limit=2) == first


def test_resolve_contact_tool_reports_match_strength_and_activity(theo_family):
    db.upsert_contact(theo_family, nth_address(9), "Dana Example", 9)
    add_alias(theo_family, nth_address(9), "Dana Example", person_key="apple:p9", last_seen=2.0)
    add_alias(theo_family, nth_address(9), "Dana Former", current=False, person_key="apple:p9")
    theo_family.commit()

    ambiguous = mcp_server.tool_resolve_contact("theo")
    assert (ambiguous["status"], ambiguous["match"], ambiguous["former_name"]) == (
        "ambiguous",
        "word",
        False,
    )
    assert ambiguous["total_candidates"] == 5
    assert len(ambiguous["candidates"]) == mcp_server.MAX_RESOLVE_CANDIDATES
    first = ambiguous["candidates"][0]
    assert first["name"] == "Theo Recent"
    assert first["last_message"] == config.format_ts(1_800_000_000.0)
    assert first["message_count"] == 1
    assert ambiguous["candidates"][-1]["last_message"] is None
    assert ambiguous["candidates"][-1]["message_count"] == 0

    former = mcp_server.tool_resolve_contact("Dana Former")
    assert (former["status"], former["match"], former["former_name"]) == ("unique", "exact", True)
    assert former["candidates"][0]["name"] == "Dana Example"

    missing = mcp_server.tool_resolve_contact("Nobody Known")
    assert (missing["status"], missing["match"], missing["former_name"]) == (
        "not_found",
        None,
        False,
    )
    assert mcp_server._json_size(ambiguous) <= mcp_server.MAX_RESPONSE_CHARS


def test_resolve_contact_tool_bounds_untrusted_match_metadata(monkeypatch):
    monkeypatch.setattr(mcp_server.db, "get_conn", object)
    monkeypatch.setattr(
        mcp_server.contacts,
        "resolve_identity",
        lambda *_a, **_k: {
            "status": "unique",
            "query": "Person",
            "match": "<script>",
            "former_name": "yes",
            "candidates": [
                {
                    "name": "Person",
                    "identity_key": "person:1",
                    "last_message": "x" * 1_000,
                    "message_count": True,
                    "unexpected": "dropped",
                },
                {"name": "Other", "identity_key": "person:2", "message_count": -4},
            ],
        },
    )

    out = mcp_server.tool_resolve_contact("Person")

    assert out["match"] is None
    assert out["former_name"] is False
    first, second = out["candidates"]
    assert len(first["last_message"].encode()) <= 128
    assert first["message_count"] == 0
    assert "unexpected" not in first
    assert (second["last_message"], second["message_count"]) == (None, 0)


def test_resolve_contact_description_names_every_result_field():
    description = mcp_server._RESOLVE_DESCRIPTION

    for field in ("match", "former_name", "last_message", "message_count", "nickname"):
        assert field in description, field
    for tier in contacts.MATCH_TIERS:
        assert f'"{tier}"' in description, tier
    assert "one-on-one" in description


def test_contact_filters_use_the_same_tiers(people):
    handles, error, matched = search._resolve_contact_filter(people, "Example, Sam")
    assert (handles, error) == ([nth_address(2)], None)
    assert matched is not None
    assert matched["match"] == "word"
    assert search._resolve_contact_filter(people, "Al")[:2] == ([nth_address(5)], None)
    assert search._resolve_contact_filter(people, "Example") == ([], "ambiguous_contact", None)
    assert search._resolve_contact_filter(people, "Zed") == ([], "unknown_contact", None)


def test_tools_report_how_their_contact_argument_matched(mirror, monkeypatch):
    db.upsert_contact(mirror, nth_address(1), "Sam J. Example", 1)
    _direct_chat(mirror, 1, nth_address(1), [1_700_000_000.0])
    mirror.commit()

    searched = mcp_server.tool_search_messages(query="hello", contact="Example, Sam")
    assert searched["count"] == 1
    assert searched["contact"] == {"name": "Sam J. Example", "match": "word", "former_name": False}
    assert "contact" not in mcp_server.tool_search_messages(query="hello")

    for tool in (mcp_server.tool_get_conversation, mcp_server.tool_conversation_stats):
        contact = tool(contact="Sam J. Example")["contact"]
        assert (contact["name"], contact["match"], contact["former_name"]) == (
            "Sam J. Example",
            "exact",
            False,
        )


def test_search_tool_bounds_an_untrusted_contact_report(monkeypatch):
    results = search.SearchResults(contact={"name": "x" * 10_000, "match": "<b>", "former_name": 1})
    monkeypatch.setattr(mcp_server, "search_messages", lambda **_kwargs: results)

    contact = mcp_server.tool_search_messages(query="hello", contact="Sam")["contact"]

    assert len(contact["name"].encode()) <= mcp_server.MAX_IDENTITY_FIELD_BYTES
    assert (contact["match"], contact["former_name"]) == (None, False)
