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
def test_fts_syntax_errors_retry_with_every_operand_required(mirror, query):
    """Hyphens/colons raise "no such column" in FTS5; punctuation raises syntax errors."""
    seed_one_contact_chat(mirror, ["the check-in is 3:30 at Luigi's, wi-fi password inside"])

    results = search.search_messages(query, mode="local")

    assert [row["text"] for row in results] == [
        "the check-in is 3:30 at Luigi's, wi-fi password inside"
    ]
    assert results[0]["query_strategy"] == "all_terms"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # Every word is present, but not next to each other.
        ("Luigi's dinner", ["dinner on friday at Luigi's"]),
        ("Luigi's dinner?", ["dinner on friday at Luigi's"]),
        ('wi-fi "gate code"', ["the gate code and the wi-fi login"]),
        ("wi-fi log*", ["the gate code and the wi-fi login"]),
        ("Luigi's AND (friday OR sunday)", ["dinner on friday at Luigi's"]),
        ("Luigi's NOT friday", ["Luigi's called"]),
        ("Luigi's NOT (friday OR sunday)", ["Luigi's called"]),
        ("(Luigi's friday", ["dinner on friday at Luigi's"]),
        ("Luigi's friday :)", ["dinner on friday at Luigi's"]),
        ("Luigi's \"friday", ["dinner on friday at Luigi's"]),
        ("Luigi's NOT 3:30", ["Luigi's called", "dinner on friday at Luigi's"]),
        ('Luigi\'s NOT "re: friday"', ["Luigi's called", "dinner on friday at Luigi's"]),
    ],
)
def test_punctuated_query_requires_every_operand_before_widening(mirror, query, expected):
    seed_one_contact_chat(
        mirror,
        [
            "dinner on friday at Luigi's",
            "Luigi's called",
            "dinner at home",
            "the gate code and the wi-fi login",
            "the gate is open, no code",
        ],
    )

    results = search.search_messages(query, mode="local")

    assert [row["text"] for row in results] == expected
    assert {row["query_strategy"] for row in results} == {"all_terms"}


def test_valid_fts_syntax_runs_exactly_as_written(mirror):
    seed_one_contact_chat(mirror, ["dinner friday", "friday dinner", "dinner and drinks"])

    def texts(query: str) -> list[str]:
        results = search.search_messages(query, mode="local")
        assert {row["query_strategy"] for row in results} == {"exact"}
        return sorted(row["text"] for row in results)

    assert texts('"dinner friday"') == ["dinner friday"]
    assert texts("^friday") == ["friday dinner"]
    assert texts("drink*") == ["dinner and drinks"]
    assert texts("dinner NOT friday") == ["dinner and drinks"]
    assert texts("NEAR(friday dinner, 2)") == ["dinner friday", "friday dinner"]
    # FTS5 binds implicit AND tighter than NOT: only a message with both is excluded.
    assert texts("dinner NOT friday drinks") == [
        "dinner and drinks",
        "dinner friday",
        "friday dinner",
    ]


def test_punctuated_query_widens_only_when_no_message_has_every_operand(mirror):
    seed_one_contact_chat(mirror, ["dinner at home", "Luigi's called"])

    results = search.search_messages("Luigi's dinner", mode="local")

    assert sorted(row["text"] for row in results) == ["Luigi's called", "dinner at home"]
    assert {row["query_strategy"] for row in results} == {"any_terms"}


def test_query_of_operators_only_is_searched_as_a_phrase(mirror):
    seed_one_contact_chat(mirror, ["and or both", "or and neither"])

    results = search.search_messages("AND OR", mode="local")

    assert [row["text"] for row in results] == ["and or both"]


@pytest.mark.parametrize(
    "query", ["Luigi's dinner", "dinner's NOT lunch", "what about Luigi's sushi?", "NOT dinner"]
)
def test_every_page_of_a_repaired_query_uses_the_same_strategy(mirror, query):
    seed_one_contact_chat(mirror, [f"dinner {n} at Luigi's" for n in range(5)] + ["dinner's on me"])

    whole = search.search_messages(query, limit=50, mode="local")
    paged = [
        row
        for offset in range(len(whole) + 2)
        for row in search.search_messages(query, limit=1, offset=offset, mode="local")
    ]

    def identity(rows):
        return [(row["message_id"], row["query_strategy"]) for row in rows]

    assert identity(paged) == identity(whole)


_EXCLUDING_QUERIES = [
    # Each is refused by FTS5, or is valid but matches nothing as written. All
    # share a wanted word with the messages, so only the exclusion hides them.
    "sushi dinner NOT friday",
    "sushi dinner NOT (saturday OR friday)",
    "sushi dinner NOT (saturday OR (sunday OR friday))",
    "sushi dinner NOT frid*",
    "sushi dinner*NOT friday",
    "sushi dinner NOT^friday",
    "sushi dinner NOT NEAR(friday night)",
    "sushi dinner NOT NEAR(friday night, 4)",
    "sushi dinner NOT text:friday",
    "sushi dinner NOT{text}:friday",
    "sushi dinner NOT text : (friday OR monday)",
    "sushi dinner NOT friday + night",
    "sushi dinner NOT friday night",
    "sushi dinner NOT NOT friday",
    "sushi dinner NOT AND friday",
    "sushi dinner NOT (friday NOT monday)",
    "sushi dinner OR NOT friday",
    "Luigi's NOT friday",
    "Luigi's NOT friday?",
    "Luigi's NOT (friday",
    "Luigi's NOT saturday OR friday)",
    "Luigi's NOT \"friday",
    "Luigi's NOT \"friday night saturday",
    "Luigi's NOT text:friday",
    "sushi dinner NOT body:friday",
    "sushi dinner NOT body : friday",
    "sushi dinner NOT col2:friday",
    'sushi dinner NOT "body":friday',
    "sushi dinner NOT {body text}:friday",
    "Luigi's NOT NEAR(friday night, 4)",
    "Luigi's (dinner NOT) friday",
    "Luigi's\u00a0NOT\u00a0friday",
    "NOT friday",
    "(NOT friday)",
    "((((Luigi's NOT friday",
    " ".join(["sushi dinner", *(f"NOT word{n}" for n in range(20)), "NOT friday"]),
    "(" * 40 + "Luigi's" + ")" * 40 + " NOT friday",
]


@pytest.mark.parametrize("query", _EXCLUDING_QUERIES)
def test_no_retry_returns_what_the_query_excluded(mirror, query):
    seed_one_contact_chat(mirror, ["dinner at Luigi's friday night", "friday night dinner"])

    assert search.search_messages(query, mode="local") == []


@pytest.mark.parametrize(
    "query",
    [
        '"',
        '"""',
        "(",
        ")",
        ")(",
        "()",
        "NEAR(",
        "NEAR(dinner",
        "dinner NEAR",
        "col:term",
        "text:",
        ":dinner",
        "^",
        "^^dinner",
        "-",
        "-dinner",
        "- dinner -",
        "*",
        "**dinner**",
        "dinner +",
        "{dinner}",
        "{dinner",
        "AND",
        "NOT",
        "OR dinner",
        "dinner AND",
        "dinner NOT",
        "dinner AND OR NOT",
        "NOT NOT NOT",
        "why NOT?",
        "\\ % ' ; -- /* */",
        "!!! ???",
        "dinner\x1b[0m\u202e",
        "(" * 1000,
        "(dinner " * 125,
        "dinner's (" * 99 + ")" * 10,
        "a NOT(" * 160,
        "'NOT a" * 160,
        "a'b OR " * 142,
        "NEAR(" * 200,
        '"a"' * 333,
        "dinner,1" * 125,
    ],
)
def test_hostile_syntax_is_answered_without_an_error(mirror, query):
    assert len(query) <= search.MAX_QUERY_LEN
    seed_one_contact_chat(mirror, ["dinner is ready", "lunch"])

    results = search.search_messages(query, mode="local")

    assert not any("error" in row for row in results)


def test_nesting_up_to_the_limit_is_kept_and_deeper_nesting_is_flattened(mirror):
    seed_one_contact_chat(mirror, ["w0 dinner's", "w0 w1 dinner's lunch"])

    def nested(depth: int) -> str:
        return "dinner's " + "".join(f"(w{n} OR " for n in range(depth)) + "zzz" + ")" * depth

    for depth in range(1, 60):
        results = search.search_messages(nested(depth), mode="local")
        assert {row["query_strategy"] for row in results} == {"all_terms"}, depth
        assert len(results) == 2, depth


def test_oversized_query_is_refused(mirror):
    assert "1-1000 characters" in search.search_messages("a'(" * 3_334, mode="local")[0]["error"]


@pytest.mark.parametrize(
    ("query", "text"),
    [
        ("große hochzeit", "Große Feier am Samstag"),
        ("İstanbul morgen", "İstanbul bileti"),
        ("STRASSE hochzeit", "Strasse gesperrt"),
    ],
)
def test_any_keyword_fallback_keeps_the_spelling_the_index_folds(mirror, query, text):
    """The FTS tokenizer folds case itself; ``str.casefold`` would rewrite ß and İ."""
    seed_one_contact_chat(mirror, [text])

    results = search.search_messages(query, mode="local")

    assert [row["text"] for row in results] == [text]
    assert results[0]["query_strategy"] == "any_terms"


def test_exclusion_keeps_the_spelling_the_index_folds(mirror):
    seed_one_contact_chat(mirror, ["Große Feier", "kleine Feier"])

    results = search.search_messages("feier hochzeit NOT große", mode="local")

    assert [row["text"] for row in results] == ["kleine Feier"]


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
