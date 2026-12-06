"""A reminder from an automated message keeps the reference code in its title.

A sender that texts once per order gets the same title from the model every
time ("Pick up prescription"), so several reminders are indistinguishable.
The one reference code the trigger message names is appended locally.
"""

from __future__ import annotations

import json

import pytest

from saidwhen.actions import extraction as action_extraction
from saidwhen.actions import scanner as action_scanner
from saidwhen.actions import text as action_text
from saidwhen.store import bursts, db
from tests._helpers import (
    ACTION_TS,
    action_payload,
    enable_fake_extraction,
    mirror_message,
    new_messages,
    ready_text,
)

_HANDLE = "55512"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Rx ABCDXXXX is ready", {"ABCDXXXX"}),
        ("Order ORD48213 shipped, ref TK-447102", {"ORD48213", "TK-447102"}),
        ("Flight UA1234 now boarding", {"UA1234"}),
        ("Invoice INV-2024-00017 is due, pay at STORE-0423", {"INV-2024-00017", "STORE-0423"}),
        ("Your confirmation is QK7H2M", {"QK7H2M"}),
        # Times, ordinals, doses, ranges, and plain words are not reference codes.
        ("SEE YOU AT 10AM ON THE 12TH, BRING 500MG", set()),
        ("Pick up between 2PM-4PM today, open 10AM-12PM tomorrow", set()),
        ("Dose: 500MG-1000MG, BRING 1000MG", set()),
        ("Call (555) 123-4567 about invoice 20261205", set()),
        ("Get your COVID-19 booster, call 1-800-FLOWERS", set()),
        ("ETA 2026-12-06T10:30", set()),
        ("XXXXXXXX", set()),
        ("", set()),
    ],
)
def test_reference_codes(text, expected):
    assert action_text.message_references(text) == expected


def test_reference_codes_are_read_from_a_bounded_prefix():
    padding = "x " * action_text.MAX_REFERENCE_TEXT_CHARS

    assert action_text.message_references(f"ORD48213 {padding}ORD99999") == {"ORD48213"}


@pytest.mark.parametrize(
    ("title", "text", "expected"),
    [
        ("Pick up prescription", ready_text("ABCDXXXX"), "Pick up prescription (ABCDXXXX)"),
        # Already there, in any case: nothing to add.
        ("Pick up abcdxxxx", ready_text("ABCDXXXX"), "Pick up abcdxxxx"),
        # Two codes do not say which one the item is about.
        ("Track the parcel", "Order ORD48213 shipped, ref TK-447102", "Track the parcel"),
        ("Call the dentist", "Call the dentist back today", "Call the dentist"),
        ("Call the dentist", None, "Call the dentist"),
        # No room left for the code.
        ("x" * 112, "Rx ABCDXXXX ready", "x" * 112),
    ],
)
def test_title_with_reference(title, text, expected):
    assert (
        action_text.title_with_reference(title, text, max_len=action_text.TITLE_MAX_CHARS)
        == expected
    )


def test_longest_title_and_sender_label_keep_the_code_in_the_reminder_title():
    title = action_text.title_with_reference(
        "x" * 109, "Rx ABCDXXXX ready", max_len=action_text.TITLE_MAX_CHARS
    )

    tagged = action_text._tagged_title(title, "S" * 80)

    assert len(title) == action_text.TITLE_MAX_CHARS
    assert tagged.endswith(" (ABCDXXXX)")
    assert len(tagged) == 200


def test_prompt_and_schema_state_the_title_limit():
    limit = action_text.TITLE_MAX_CHARS

    assert f'"title": short descriptive title (max {limit} chars)' in (
        action_extraction.EXTRACTION_PROMPT
    )
    assert f'"maxLength": {limit}' in json.dumps(action_extraction.ACTION_RESPONSE_FORMAT)


def _extract(mirror, monkeypatch, action_type: str) -> list[action_scanner.Action]:
    db.upsert_chat(mirror, 1, "chat-1", "", _HANDLE)
    db.upsert_messages(
        mirror,
        [
            mirror_message(
                10,
                ready_text("ABCDXXXX"),
                date_unix=ACTION_TS,
                sender_handle=_HANDLE,
                service="SMS",
            )
        ],
    )
    mirror.commit()
    scheduled = action_type == "calendar_event"
    item = action_payload(
        type=action_type,
        trigger_rowid=10,
        title="Pick up prescription",
        date="2026-08-05" if scheduled else None,
        time="09:00" if scheduled else None,
    )
    enable_fake_extraction(monkeypatch, json.dumps({"items": [item]}))
    return action_scanner.extract_actions(
        bursts.group_into_bursts(new_messages(0, 0), gap_min=bursts.DEFAULT_GAP_MIN)
    )


@pytest.mark.parametrize("action_type", ["todo", "reminder"])
def test_extracted_reminder_title_names_the_reference_code(mirror, monkeypatch, action_type):
    (action,) = _extract(mirror, monkeypatch, action_type)

    assert action.title == "Pick up prescription (ABCDXXXX)"


def test_calendar_event_title_is_not_changed(mirror, monkeypatch):
    (action,) = _extract(mirror, monkeypatch, "calendar_event")

    assert action.title == "Pick up prescription"
