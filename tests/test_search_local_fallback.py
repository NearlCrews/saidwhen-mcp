"""Local FTS recall for natural-language queries and literal name matching."""

from __future__ import annotations

import pytest

from saidwhen import search
from saidwhen.store import db
from tests._helpers import mirror_message, seed_one_contact_chat


def test_question_shaped_query_falls_back_to_any_keyword(mirror):
    seed_one_contact_chat(mirror, ["Sam: dinner at Luigi's on Friday?", "unrelated weather talk"])

    results = search.search_messages("what did Sam say about dinner?", mode="local")

    assert [row["text"] for row in results] == ["Sam: dinner at Luigi's on Friday?"]
    assert results[0]["query_strategy"] == "any_terms"


def test_exact_keyword_match_is_preferred_over_any_keyword(mirror):
    seed_one_contact_chat(mirror, ["dinner friday confirmed", "dinner maybe", "friday is busy"])

    results = search.search_messages("dinner friday", mode="local")

    assert [row["text"] for row in results] == ["dinner friday confirmed"]
    assert results[0]["query_strategy"] == "exact"


def test_any_keyword_fallback_matches_word_variants_by_prefix(mirror):
    seed_one_contact_chat(mirror, ["two great restaurants nearby"])

    results = search.search_messages("restaurant", mode="local")

    assert [row["text"] for row in results] == ["two great restaurants nearby"]
    assert results[0]["query_strategy"] == "any_terms"


def test_any_keyword_fallback_pages_the_same_result_set(mirror):
    seed_one_contact_chat(mirror, [f"pizza night {index}" for index in range(5)] + ["pasta plans"])

    first = search.search_messages("any pizza or pasta ideas?", limit=4, mode="local")
    second = search.search_messages("any pizza or pasta ideas?", limit=4, offset=4, mode="local")

    assert {row["query_strategy"] for row in first + second} == {"any_terms"}
    ids = [row["message_id"] for row in first + second]
    assert len(ids) == len(set(ids)) == 6


def test_offset_past_exact_results_does_not_switch_strategy(mirror):
    seed_one_contact_chat(mirror, ["dinner friday confirmed", "dinner alone", "friday alone"])

    page = search.search_messages("dinner friday", offset=1, mode="local")

    assert page == []


def test_stopword_only_query_does_not_match_everything(mirror):
    seed_one_contact_chat(mirror, ["hello there", "what is this"])

    assert search.search_messages("what did you say about it", mode="local") == []


@pytest.mark.parametrize("query", ["check-in", "3:30", "wi-fi password?", "Luigi's"])
def test_fts_syntax_errors_retry_as_exact_phrase(mirror, query):
    """Hyphens/colons raise "no such column" in FTS5; punctuation raises syntax errors."""
    seed_one_contact_chat(mirror, ["the check-in is 3:30 at Luigi's, wi-fi password inside"])

    results = search.search_messages(query, mode="local")

    assert [row["text"] for row in results] == [
        "the check-in is 3:30 at Luigi's, wi-fi password inside"
    ]
    assert results[0]["query_strategy"] == "exact"


def test_local_hits_name_their_sender(mirror):
    seed_one_contact_chat(mirror, ["incoming dinner idea"])
    outgoing = mirror_message(2, "outgoing dinner reply")
    outgoing["is_from_me"] = 1
    db.upsert_messages(mirror, [outgoing])
    mirror.commit()

    results = search.search_messages("dinner", mode="local")

    assert {row["text"]: row["sender"] for row in results} == {
        "incoming dinner idea": "Sam Example",
        "outgoing dinner reply": "Me",
    }


def test_name_mentions_treat_contact_as_literal_phrase(mirror):
    seed_one_contact_chat(mirror, ["Sam OR Bram came by", "only Bram came by"])

    rows = search._mention_rows(mirror, "Sam OR Bram", None, None, 10)

    assert [row["text"] for row in rows] == ["Sam OR Bram came by"]
