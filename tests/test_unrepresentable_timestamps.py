"""Rows whose ``date_unix`` is missing, zero, or beyond any calendar.

Sync no longer mirrors a date Python cannot represent, but a mirror written
by an earlier version can hold one. One such row must not fail a search, a
conversation page, the statistics, or an action write.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pytest

from saidwhen import config, mcp_server, search
from saidwhen.actions import delivery as action_delivery
from saidwhen.store import contacts, db
from tests._helpers import mirror_message, seed_one_contact_chat

_BAD_DATES = [None, float("inf"), float("-inf"), 1e30, -1e30, "not a number"]


@pytest.mark.parametrize("value", [*_BAD_DATES, float("nan")])
def test_relative_time_of_an_unrepresentable_date_is_the_invalid_marker(value):
    assert search._relative_time(value) == config.INVALID_TIMESTAMP_TEXT


@pytest.mark.parametrize("value", [*_BAD_DATES, float("nan")])
def test_local_date_of_an_unrepresentable_date_is_null(value):
    assert db._local_date(value) is None


def test_local_date_uses_the_configured_zone(monkeypatch):
    monkeypatch.setattr(config, "TZ", ZoneInfo("America/New_York"))
    # 2026-03-08 06:59:59 UTC is 01:59:59 EST; one second later is 03:00 EDT.
    assert db._local_date(1_772_953_199) == "2026-03-08"
    # 04:30 UTC on the 9th is still 00:30 EDT on the 9th; 03:30 UTC is the 8th.
    assert db._local_date(1_773_027_000) == "2026-03-08"
    assert db._local_date(1_773_030_600) == "2026-03-09"


def _corrupt(mirror, rowid: int, value: object) -> None:
    mirror.execute("UPDATE messages SET date_unix=? WHERE rowid=?", (value, rowid))
    mirror.commit()


@pytest.mark.parametrize("value", [1e30, -1e30])
def test_statistics_skip_the_day_of_an_unrepresentable_date(mirror, value):
    seed_one_contact_chat(mirror, ["first", "second", "third"])
    _corrupt(mirror, 2, value)

    stats = search.conversation_stats("Sam Example")

    assert "error" not in stats
    assert stats["total"] == 3
    # Messages 1 and 3 are minutes apart on one day; message 2 has no day.
    assert stats["active_days"] == 1
    edge = "first_message" if value < 0 else "last_message"
    assert stats[edge] == config.INVALID_TIMESTAMP_TEXT


def test_search_and_conversation_survive_an_unrepresentable_date(mirror):
    seed_one_contact_chat(mirror, ["lunch plans tomorrow", "lunch plans moved"])
    _corrupt(mirror, 2, 1e30)

    hits = search.search_messages("lunch", mode="local")
    by_id = {hit["message_id"]: hit for hit in hits}
    assert by_id[2]["relative_time"] == config.INVALID_TIMESTAMP_TEXT
    assert by_id[2]["start_date"] == config.INVALID_TIMESTAMP_TEXT
    assert by_id[1]["relative_time"] != config.INVALID_TIMESTAMP_TEXT

    recent = search.get_conversation("Sam Example")
    assert sorted(row["relative_time"] == config.INVALID_TIMESTAMP_TEXT for row in recent) == [
        False,
        True,
    ]


@pytest.mark.parametrize("value", [None, 1e30, "not a number"])
def test_action_excerpt_degrades_for_an_unusable_trigger_date(mirror, monkeypatch, value):
    monkeypatch.setattr(config, "ACTION_EXCERPT_MAX_MESSAGES", 8)
    seed_one_contact_chat(mirror, ["earlier", "see you Wednesday"])
    _corrupt(mirror, 2, value)

    assert action_delivery._action_excerpt_and_backref(2) == ("", "")


def test_message_without_a_source_date_still_reports_a_first_and_last_message(mirror):
    """Sync stores 0.0 for a missing source date; it is a value, not an absence."""
    db.upsert_contact(mirror, "+15551234567", "Sam Example", 1)
    db.upsert_chat(mirror, 1, "sam-chat", "", "+15551234567")
    db.upsert_messages(mirror, [mirror_message(1, "undated", date_unix=0.0)])
    mirror.commit()

    stats = search.conversation_stats("Sam Example")
    status = mcp_server._index_status_impl()
    resolved = contacts.resolve_identity(mirror, "Sam Example", include_activity=True)

    epoch = config.format_ts(0.0)
    assert stats["total"] == 1
    assert stats["first_message"] == stats["last_message"] == epoch
    assert status["oldest_message"] == status["newest_message"] == epoch
    # resolve_contact already reported the same row this way.
    assert resolved["candidates"][0]["last_message"] == epoch


def test_empty_mirror_reports_no_message_range(mirror):
    status = mcp_server._index_status_impl()

    assert status["messages"] == 0
    assert status["oldest_message"] is None
    assert status["newest_message"] is None
