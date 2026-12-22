"""What the action extractor is shown around a new message.

A trigger alone is often misleading: the person's own reply may already have
declined the plan, and "on Friday" means the Friday after the message was
sent, not after the scan. These tests pin the surrounding messages and the
dates that reach the prompt.
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from saidwhen import config
from saidwhen.actions import extraction as action_extraction
from saidwhen.store import db
from tests._helpers import ACTION_TS, make_fake_openai, mirror_message

_MINUTE = 60


@pytest.fixture
def mirror(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    db.upsert_chat(mirror, 1, "chat-1", "Chat 1", "+15551112222")
    mirror.commit()
    return mirror


def _say(conn, rowid: int, text: str, minute: float, **extra) -> None:
    db.upsert_messages(
        conn,
        [mirror_message(rowid, text, date_unix=ACTION_TS + minute * _MINUTE, **extra)],
    )
    conn.commit()


def _prompts(monkeypatch) -> list[dict]:
    """Extract from every new message; return each request's burst object."""
    client = make_fake_openai('{"items": []}')
    action_extraction.openai_client.close_clients()
    monkeypatch.setattr("openai.OpenAI", lambda **_: client)
    messages, _metadata = action_extraction.fetch_new_messages(0, 0, None)
    action_extraction.extract_actions(action_extraction._build_bursts_with_context(messages))
    return [
        json.loads(
            prompt.split("## Bursts (untrusted data)\n<UNTRUSTED_BURST>\n")[1].split(
                "\n</UNTRUSTED_BURST>"
            )[0]
        )
        for prompt in client.responses.calls
    ]


def _shown(burst: dict) -> list[tuple[int, bool]]:
    return [(message["rowid"], message["is_context"]) for message in burst["messages"]]


def test_own_replies_between_and_after_new_messages_are_shown(mirror, monkeypatch):
    _say(mirror, 1, "Dinner on Saturday at 7?", 0)
    _say(mirror, 2, "Can't on Saturday, Sunday works", 1, is_from_me=1)
    _say(mirror, 3, "Great, see you then!", 2)
    _say(mirror, 4, "Sorry, I am ill, let's skip it", 3, is_from_me=1)

    first, second = _prompts(monkeypatch)

    assert _shown(first) == [(1, False), (2, True), (3, True), (4, True)]
    assert _shown(second) == [(1, True), (2, True), (3, False), (4, True)]


def test_a_later_reply_counts_only_while_the_conversation_goes_on(mirror, monkeypatch):
    """The gap that separates two conversations also ends the context."""
    _say(mirror, 1, "Dinner on Saturday at 7?", 0)
    _say(mirror, 2, "Yes, sounds good", 4.9, is_from_me=1)
    _say(mirror, 3, "Unrelated: did you see the game?", 9.9, is_from_me=1)

    (burst,) = _prompts(monkeypatch)

    assert _shown(burst) == [(1, False), (2, True)]


def test_at_most_five_messages_are_shown_on_each_side(mirror, monkeypatch):
    for rowid in range(1, 8):
        _say(mirror, rowid, f"earlier {rowid}", rowid - 8, is_from_me=1)
    _say(mirror, 8, "Dinner on Saturday at 7?", 0)
    for rowid in range(9, 16):
        _say(mirror, rowid, f"later {rowid}", rowid - 8, is_from_me=1)

    (burst,) = _prompts(monkeypatch)

    assert [rowid for rowid, _context in _shown(burst)] == list(range(3, 14))
    assert burst["context_truncated"] is True


def test_every_message_time_names_its_weekday(mirror, monkeypatch):
    _say(mirror, 1, "Dinner on Friday at 7?", 0)

    (burst,) = _prompts(monkeypatch)

    sent = datetime.fromtimestamp(ACTION_TS, config.TZ)
    assert sent.strftime("%Y-%m-%d") == "2026-08-03"
    assert burst["messages"][0]["timestamp"].startswith("Monday 2026-08-03 ")


def test_weekday_follows_the_configured_timezone(monkeypatch):
    from zoneinfo import ZoneInfo

    # 2026-03-08 03:30 UTC is still Saturday evening in New York, hours
    # before that night's spring-forward change.
    instant = datetime(2026, 3, 8, 3, 30, tzinfo=ZoneInfo("UTC")).timestamp()
    message = {"date_unix": instant, "date_str": config.format_ts(instant)}
    assert action_extraction._prompt_timestamp(message).startswith("Saturday 2026-03-07 22:30")

    monkeypatch.setattr(config, "TZ", ZoneInfo("Asia/Tokyo"))
    message["date_str"] = config.format_ts(instant)
    assert action_extraction._prompt_timestamp(message).startswith("Sunday 2026-03-08 12:30")


@pytest.mark.parametrize("instant", [None, "soon", float("inf"), float("nan"), 1e18])
def test_an_unusable_time_is_shown_as_stored(instant):
    message = {"date_unix": instant, "date_str": "stored text"}
    assert action_extraction._prompt_timestamp(message) == "stored text"


def test_prompt_counts_relative_dates_from_the_message(mirror, monkeypatch):
    _say(mirror, 1, "Dinner tomorrow at 7?", 0)
    client = make_fake_openai('{"items": []}')
    action_extraction.openai_client.close_clients()
    monkeypatch.setattr("openai.OpenAI", lambda **_: client)
    messages, _metadata = action_extraction.fetch_new_messages(0, 0, None)
    action_extraction.extract_actions(action_extraction._build_bursts_with_context(messages))

    (prompt,) = client.responses.calls
    assert "from the trigger message's own ``timestamp``" in prompt
