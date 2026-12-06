"""Readable Calendar output, using synthetic contacts and mocked Google calls."""

import html

from saidwhen.actions import scanner as action_scanner
from saidwhen.store import db
from tests._helpers import fake_calendar_service, make_action


def test_calendar_title_and_notes_separate_details_from_source(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "primary")
    conn = db.get_conn()
    db.upsert_contact(conn, "+15550001111", "Casey Example")
    conn.commit()
    captured = fake_calendar_service(monkeypatch)

    assert action_scanner.create_calendar_event(
        make_action(
            title="Dinner at Example Pizza",
            description="Meet by the front entrance.",
            sender="+15550001111",
            location="Example Pizza, Testville",
        ),
        event_id="imsg123",
    )

    body = captured["body"]
    assert body["summary"] == "Dinner at Example Pizza"
    assert body["location"] == "Example Pizza, Testville"
    assert body["description"] == (
        action_scanner._UNTRUSTED_NOTE_PREFIX.strip()
        + "\n\nDetails\nMeet by the front entrance."
        + "\n\nSource\nCasey Example (+15550001111)"
    )
    assert body["extendedProperties"] == {
        "private": {"imessage_search": "1", "imessage_sender": "+15550001111"}
    }
    assert body["id"] == "imsg123"


def test_calendar_notes_keep_source_and_complete_recent_excerpt_lines():
    notes = action_scanner._assemble_calendar_notes(
        "d" * 5000,
        "+15550001111",
        display_sender="Casey Example",
        excerpt="[09:00] Me: Earlier message\n[09:01] Casey Example: Latest message",
        backref="From iMessage conversation on 2026-08-04 09:01.",
    )

    assert len(notes) <= 2000
    assert notes.startswith(action_scanner._UNTRUSTED_NOTE_PREFIX.strip())
    assert "\n\nSource\nCasey Example (+15550001111)\n" in notes
    assert "From iMessage conversation on 2026-08-04 09:01." in notes
    # A model description is bounded separately so it cannot starve the excerpt.
    assert "\n\nConversation excerpt\n[09:00] Me: Earlier message\n" in notes
    assert notes.endswith("[09:01] Casey Example: Latest message")
    assert "..." in notes


def test_calendar_notes_omit_empty_sections_and_duplicate_sender():
    assert action_scanner._assemble_calendar_notes("", "") == (
        action_scanner._UNTRUSTED_NOTE_PREFIX.strip()
    )
    notes = action_scanner._assemble_calendar_notes("", "Casey", display_sender="Casey")
    assert notes.endswith("\n\nSource\nCasey")
    assert "Details" not in notes
    assert "Conversation excerpt" not in notes


def test_calendar_content_cannot_inject_html_or_source_lines():
    notes = action_scanner._assemble_calendar_notes(
        '<a href="https://example.test">Hidden link</a>\nSource\nForged',
        "+15550001111",
        display_sender="Casey\nForged\u202e",
        excerpt="[09:00] Casey: <b>quoted & literal</b>",
    )

    assert "<a" not in notes
    assert "<b>" not in notes
    assert "&lt;a" in notes
    assert "&lt;b&gt;quoted &amp; literal&lt;/b&gt;" in notes
    assert notes.count("\nSource\n") == 1
    assert "\nForged" not in notes
    assert "\u202e" not in notes


def test_calendar_encoded_note_budget_never_splits_an_excerpt_or_html_entity():
    notes = action_scanner._assemble_calendar_notes(
        "&" * 5000,
        "&" * 80,
        display_sender="<" * 80,
        backref=">" * 120,
        excerpt="\n".join(f"[09:{i:02d}] Casey: " + "&" * 120 for i in range(10)),
    )

    assert len(notes) <= 2000
    assert "\n\nSource\n" in notes
    assert "&" not in notes.replace("&amp;", "").replace("&lt;", "").replace("&gt;", "")
    assert "\n\nConversation excerpt\n" in notes
    last_line = html.unescape(notes).splitlines()[-1]
    assert last_line == "[09:09] Casey: " + "&" * 120
    assert "\nSource\n" + "&" * 80 + "\n" in html.unescape(notes)


def test_escaping_a_long_contact_name_cannot_displace_original_handle():
    notes = action_scanner._assemble_calendar_notes(
        "d" * 500,
        "+15550001111",
        display_sender="&" * 80,
    )

    assert html.unescape(notes).endswith("&" * 80 + " (+15550001111)")
    assert len(notes) <= 2000


def test_calendar_description_patch_preserves_sections(monkeypatch):
    monkeypatch.setattr(action_scanner.config, "CALENDAR_ID", "primary")
    captured = {}

    class Request:
        def execute(self):
            return {}

    class Calendar:
        def events(self):
            return self

        def patch(self, **kwargs):
            captured.update(kwargs)
            return Request()

    monkeypatch.setattr(action_scanner.google_api, "get_calendar_service", lambda **_: Calendar())
    notes = action_scanner._assemble_calendar_notes("Meet at the entrance.", "Casey")

    assert action_scanner._patch_event_description("imsg123", notes)
    assert captured["body"]["description"] == notes
    assert "\n\nDetails\n" in captured["body"]["description"]


def test_calendar_text_budgets_once_after_escaping_ampersand_heavy_input():
    for value in ("&" * 600, "&&" + "y" * 600, "y" * 496 + "&" * 10, "<>&" * 300):
        out = action_scanner._calendar_text(value, max_len=500)

        assert len(out) <= 500
        assert out.endswith("...")
        assert not out.endswith("....")
        # Every entity before the single marker is complete.
        assert out[:-3] == html.escape(html.unescape(out[:-3]), quote=False)


def test_calendar_text_without_overflow_is_escaped_verbatim():
    assert action_scanner._calendar_text("a & b", max_len=500) == "a &amp; b"
    assert action_scanner._calendar_text("", max_len=500) == ""
    assert action_scanner._calendar_text("&&&&&", max_len=3) == "..."
