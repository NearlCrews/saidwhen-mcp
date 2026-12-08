"""Value lists longer than SQLite's bound-variable limit.

One person can take part in any number of chats and a name can match any
number of contacts, so the statements that filter on those lists must not
depend on how many ``?`` parameters the SQLite library accepts.
"""

from __future__ import annotations

import sqlite3

import pytest

from saidwhen import search
from saidwhen.actions import plan_changes
from saidwhen.store import contacts, db
from tests._helpers import mirror_message

# Stands in for an older SQLite build (999) at a size that keeps the test fast.
_VARIABLE_LIMIT = 600
_MANY = _VARIABLE_LIMIT + 100
_ADDRESS = "+15551234567"


@pytest.mark.parametrize("count", [0, 1, db.MAX_INLINE_IN_VALUES])
def test_short_lists_bind_one_parameter_per_value(count):
    values = list(range(count))

    sql, params = db.sql_in_list(values)

    assert sql == "(" + ",".join("?" * count) + ")"
    assert params == values


def test_long_lists_bind_a_single_parameter(mirror):
    values = list(range(0, 2 * (db.MAX_INLINE_IN_VALUES + 1), 2))

    sql, params = db.sql_in_list(values)

    assert sql.count("?") == len(params) == 1
    matched = mirror.execute(
        "WITH RECURSIVE numbers(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM numbers WHERE n<5000) "
        f"SELECT COUNT(*), MIN(n), MAX(n) FROM numbers WHERE n IN {sql}",
        params,
    ).fetchone()
    assert tuple(matched) == (len(values), values[0], values[-1])


def test_text_values_survive_the_single_parameter_form(mirror, monkeypatch):
    monkeypatch.setattr(db, "MAX_INLINE_IN_VALUES", 0)
    values = ["person:plain", "person:quote'\"\\", "person:ünïcødé 🎉", "address:+15551234567"]

    sql, params = db.sql_in_list(values)

    for value in values:
        assert mirror.execute(f"SELECT ? IN {sql}", [value, *params]).fetchone()[0] == 1
    assert mirror.execute(f"SELECT ? IN {sql}", ["person:other", *params]).fetchone()[0] == 0


@pytest.fixture
def many_chats(mirror):
    """One contact in more chats than the connection binds variables."""
    mirror.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, _VARIABLE_LIMIT)
    db.upsert_contact(mirror, _ADDRESS, "Sam Example", 1)
    for chat_id in range(1, _MANY + 1):
        db.upsert_chat(mirror, chat_id, f"chat-{chat_id}", "", _ADDRESS)
    db.upsert_messages(
        mirror,
        [
            mirror_message(chat_id, f"hello {chat_id}", chat_id=chat_id)
            for chat_id in range(1, _MANY + 1)
        ],
    )
    mirror.commit()
    with pytest.raises(sqlite3.OperationalError, match="too many SQL variables"):
        mirror.execute(f"SELECT {','.join('?' * _MANY)}", list(range(_MANY)))
    return mirror


def test_conversation_reads_cover_more_chats_than_bound_variables(many_chats):
    stats = search.conversation_stats("Sam Example")
    assert stats["total"] == _MANY

    page = search.get_conversation_page("Sam Example", limit=5)
    assert page["total_available"] == _MANY
    assert [row["message_id"] for row in page["results"]] == list(range(_MANY, _MANY - 5, -1))
    following = search.get_conversation_page("Sam Example", limit=5, cursor=page["next_cursor"])
    assert [row["message_id"] for row in following["results"]] == list(
        range(_MANY - 5, _MANY - 10, -1)
    )

    recent = search.get_conversation("Sam Example", limit=3)
    assert [row["text"] for row in recent] == [
        f"hello {_MANY}",
        f"hello {_MANY - 1}",
        f"hello {_MANY - 2}",
    ]


def test_backfill_chat_lookup_covers_more_chats_than_bound_variables(many_chats):
    rows = plan_changes._direct_chats_for_addresses(many_chats, [_ADDRESS])

    assert [row["chat_id"] for row in rows] == [1, 2]


def test_name_matching_more_contacts_than_bound_variables(mirror):
    mirror.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, _VARIABLE_LIMIT)
    for index in range(_MANY):
        db.upsert_contact(mirror, f"+1555{index:07d}", f"Pat Example {index:04d}", 1)
    mirror.commit()

    result = contacts.resolve_identity(mirror, "Pat Example", include_activity=True)

    assert result["status"] == "ambiguous"
    assert result["total_candidates"] == len(result["candidates"]) == _MANY
    assert {len(candidate["addresses"]) for candidate in result["candidates"]} == {1}
    assert {candidate["message_count"] for candidate in result["candidates"]} == {0}


def test_both_forms_return_the_same_page(mirror, monkeypatch):
    db.upsert_contact(mirror, _ADDRESS, "Sam Example", 1)
    for chat_id in (1, 2, 3):
        db.upsert_chat(mirror, chat_id, f"chat-{chat_id}", "", _ADDRESS)
    db.upsert_messages(
        mirror,
        [mirror_message(rowid, f"hello {rowid}", chat_id=1 + rowid % 3) for rowid in range(1, 10)],
    )
    mirror.commit()

    def read() -> tuple[object, ...]:
        return (
            search.get_conversation_page("Sam Example", limit=4),
            search.conversation_stats("Sam Example"),
            search.get_conversation("Sam Example", limit=4),
            contacts.resolve_identity(mirror, "Sam", include_activity=True),
        )

    inline = read()
    monkeypatch.setattr(db, "MAX_INLINE_IN_VALUES", 0)

    assert read() == inline
