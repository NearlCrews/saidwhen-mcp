"""Burst-aware extraction regression tests.

Covers the case where one sender posts two messages within about a
second:

    1. https://example.com/event-details
    2. Today at 4:45

Without burst grouping the action scanner creates a calendar event for
message #2 whose description is only ``Today at 4:45``; the URL in message #1
is lost.

The fix (per docs/decisions/2026-04-28-burst-aware-extraction-design.md)
groups consecutive same-chat messages into "bursts" and feeds each burst as a
single conversational unit to the LLM. These tests verify the extractor
preserves URL context when it belongs to the same burst, and that cross-chat
or out-of-window context does NOT leak into the resulting action.

The LLM is mocked at the ``openai.OpenAI`` boundary (the same boundary the
existing ``tests/test_extract_actions_isolation.py`` mocks at). The mock
inspects the prompt structure: when the prompt uses burst-format markers
(``<UNTRUSTED_BURST>``, ``"is_context":``, etc.) it returns a "smart"
response that ties the URL to the time-bearing message; otherwise it returns
the naive response (description = bare time string), reproducing the
original defect.
"""

from __future__ import annotations

import json
import re

import pytest

from saidwhen import config
from saidwhen.actions import scanner as action_scanner

URL = "https://example.com/event-details"
URL_FRAGMENT = "example.com/event-details"
TIME_TEXT = "Today at 4:45"

# Markers a burst-aware prompt must use. If ANY appears, the mock acts
# "smart" (URL attribution + context-trigger gate). Otherwise it returns
# the naive per-message response that reproduces the original defect.
_BURST_MARKERS = re.compile(
    r"<UNTRUSTED_BURST|</UNTRUSTED_BURST|\"is_context\"\s*:|trigger\s*message",
    re.IGNORECASE,
)
_CONTEXT_TRUE = re.compile(r'"is_context"\s*:\s*true', re.IGNORECASE)
_CONTEXT_FALSE = re.compile(r'"is_context"\s*:\s*false', re.IGNORECASE)
_BURST_BLOCK = re.compile(
    r"<UNTRUSTED_BURST>(.*?)</UNTRUSTED_BURST>",
    re.IGNORECASE | re.DOTALL,
)


def _good_action(description: str) -> dict:
    return {
        "type": "calendar_event",
        "trigger_rowid": 1002,
        "title": "Event with Contact A",
        "description": description,
        "date": "2026-04-28",
        "time": "16:45",
        "end_time": "17:45",
        "sender": "Contact A",
        "involves_user_directly": True,
        "priority": "medium",
        "confidence": 0.9,
    }


def _smart_response(prompt_text: str) -> str:
    """Return the JSON the LLM ought to emit given a burst-aware prompt.

    Parses ``<UNTRUSTED_BURST>...</UNTRUSTED_BURST>`` blocks. For each burst:
      - If the burst contains the time-bearing message AND every message
        in it is flagged ``is_context=True``, emit no action (the
        trigger-must-be-new gate).
      - Otherwise, if the burst contains the time message and the URL,
        fold the URL into the description.
      - If only the time message is in the burst, emit a bare action.
    Bursts without the time message are ignored (no action).
    """
    blocks = _BURST_BLOCK.findall(prompt_text)
    # Fallback for alternate burst encodings: treat the whole prompt as one
    # burst.
    if not blocks:
        blocks = [prompt_text]

    for block in blocks:
        if TIME_TEXT not in block:
            continue
        # All-context-burst: emit nothing.
        has_context_true = bool(_CONTEXT_TRUE.search(block))
        has_context_false = bool(_CONTEXT_FALSE.search(block))
        if has_context_true and not has_context_false:
            return json.dumps({"items": []})

        if URL_FRAGMENT in block:
            desc = f"{TIME_TEXT}\n(context: {URL})"
            return json.dumps({"items": [_good_action(desc)]})
        return json.dumps({"items": [_good_action(TIME_TEXT)]})

    return json.dumps({"items": []})


def _naive_response(prompt_text: str) -> str:
    """Return what a model gives when it sees one message at a time.

    Without burst context it cannot link adjacent bubbles, so the description is just
    the time message body, even though the URL was in the same batch.
    """
    if TIME_TEXT in prompt_text:
        return json.dumps({"items": [_good_action(TIME_TEXT)]})
    # If the time message isn't in this batch (e.g. URL-only batch), the
    # naive model emits nothing actionable.
    return json.dumps({"items": []})


def _llm_response_for(prompt_text: str) -> str:
    if _BURST_MARKERS.search(prompt_text):
        return _smart_response(prompt_text)
    return _naive_response(prompt_text)


@pytest.fixture
def fake_openai(monkeypatch):
    """Patch the OpenAI client and required config in one place."""
    from tests._helpers import make_fake_openai

    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(config, "USER_NAME", "Test User")
    monkeypatch.setattr(config, "KIDS", ["Test Child"])
    fake = make_fake_openai(_llm_response_for)
    monkeypatch.setattr("openai.OpenAI", lambda **_: fake)
    return fake


# Anchor timestamp: 2026-04-28 16:45 EDT (New York is -04:00 in April).
T_BASE = 1_777_408_500.0


def _msg(
    rowid: int,
    text: str,
    *,
    ts: float,
    chat: str = "Contact A",
    chat_id: int = 1,
    sender: str = "Contact A",
    is_context: bool = False,
) -> dict:
    """Build a message dict in the shape ``fetch_new_messages`` returns."""
    return {
        "rowid": rowid,
        "text": text,
        "sender": sender,
        "sender_handle": "+15551231234",
        "date_unix": ts,
        "date_str": "2026-04-28 16:45 EDT",
        "chat": chat,
        "chat_id": chat_id,
        "is_context": is_context,
    }


def _extract(messages: list[dict]) -> list[action_scanner.Action]:
    """Group messages into bursts and pass to ``extract_actions``."""
    from saidwhen.store import bursts

    return action_scanner.extract_actions(
        bursts.group_into_bursts(messages, gap_min=bursts.DEFAULT_GAP_MIN)
    )


def _action_for_time_message(
    actions: list[action_scanner.Action],
) -> action_scanner.Action | None:
    """Return the action whose description references 'Today at 4:45'."""
    for a in actions:
        desc = a.description
        title = a.title
        if TIME_TEXT in desc or "4:45" in title or "16:45" in (a.time or ""):
            return a
    return None


def test_two_bubble_url_preserved(fake_openai):
    """A URL bubble immediately before a time bubble must be preserved.

    Two iMessages from one contact ~1 second apart in the same chat:
        1. https://example.com/event-details
        2. Today at 4:45

    The action created for message #2 must have a description that contains
    the URL from message #1.
    """
    messages = [
        _msg(1001, URL, ts=T_BASE - 1.0),
        _msg(1002, TIME_TEXT, ts=T_BASE),
    ]
    actions = _extract(messages)

    assert actions, "expected one action for the time message, got none"
    action = _action_for_time_message(actions)
    assert action is not None, f"no time-message action in {actions!r}"
    desc = action.description
    assert URL_FRAGMENT in desc, f"URL from prior bubble was lost; description={desc!r}"


def test_url_bubble_after_time_message_same_burst(fake_openai):
    """URL arriving immediately AFTER the time message (same chat, gap < 5min)
    must also be folded into the description."""
    messages = [
        _msg(1001, TIME_TEXT, ts=T_BASE),
        _msg(1002, URL, ts=T_BASE + 30.0),  # 30 seconds later
    ]
    actions = _extract(messages)

    action = _action_for_time_message(actions)
    assert action is not None, f"no time-message action in {actions!r}"
    desc = action.description
    assert URL_FRAGMENT in desc, f"URL in trailing bubble was lost; description={desc!r}"


def test_url_in_different_chat_does_not_leak(fake_openai):
    """Cross-chat isolation: a URL in chat B must NOT decorate an action
    created from a message in chat A, even if the timestamps are close."""
    messages = [
        # Contact B's chat, with a stray URL.
        _msg(2001, URL, ts=T_BASE - 1.0, chat="Contact B", chat_id=2, sender="Contact B"),
        # Contact A's chat, with the actionable time message.
        _msg(1002, TIME_TEXT, ts=T_BASE, chat="Contact A", chat_id=1, sender="Contact A"),
    ]
    actions = _extract(messages)

    action = _action_for_time_message(actions)
    assert action is not None, f"no time-message action in {actions!r}"
    desc = action.description
    assert URL_FRAGMENT not in desc, f"URL leaked across chats; description={desc!r}"


def test_url_outside_burst_window_excluded(fake_openai):
    """A URL more than 5 minutes before the time message is OUTSIDE the
    burst — it should NOT be folded into the description.
    """
    messages = [
        # 10 minutes before — beyond the 5-minute burst threshold.
        _msg(1000, URL, ts=T_BASE - 600.0),
        _msg(1002, TIME_TEXT, ts=T_BASE),
    ]
    actions = _extract(messages)

    action = _action_for_time_message(actions)
    assert action is not None, f"no time-message action in {actions!r}"
    desc = action.description
    assert URL_FRAGMENT not in desc, (
        f"out-of-window URL leaked into description; description={desc!r}"
    )


def test_all_context_burst_emits_no_action(fake_openai):
    """A burst whose messages are ALL ``is_context=True`` (already-processed
    lookback) must not emit a duplicate event, even if it contains a
    time-bearing message."""
    messages = [
        _msg(900, URL, ts=T_BASE - 60.0, is_context=True),
        _msg(901, TIME_TEXT, ts=T_BASE - 30.0, is_context=True),
    ]
    actions = _extract(messages)
    assert actions == [], f"context-only burst must not emit actions, got {actions!r}"
