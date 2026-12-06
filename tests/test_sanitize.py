from saidwhen.actions import scanner as a


def test_strip_newlines():
    assert "\n" not in a._sanitize_arg("hello\nworld")


def test_strip_control_chars():
    # Runs of substituted whitespace are collapsed to a single space.
    assert a._sanitize_arg("foo\x00\x07bar") == "foo bar"


def test_strip_tabs_and_returns():
    # Tab and CR are stripped — they would otherwise leak into titles.
    assert a._sanitize_arg("foo\tbar") == "foo bar"
    assert a._sanitize_arg("foo\rbar") == "foo bar"
    assert a._sanitize_arg("foo\r\nbar") == "foo bar"


def test_tagged_title_prefix():
    assert a._tagged_title("Dinner", "Alice").startswith("[imsg from Alice] ")
    assert a._tagged_title("x" * 500, "Alice").startswith("[imsg from Alice] ")
    assert len(a._tagged_title("x" * 500, "Alice")) <= 200


def test_origin_tags_strip_structural_delimiters_and_controls():
    title = a._tagged_title("Dinner", "Alice]\n[forged (tag)")
    notes = a._tagged_notes("Details", "Alice) (From: Mallory]")

    assert title.startswith("[imsg from Alice forged tag] ")
    assert title.count("[") == 1
    assert title.count("]") == 1
    assert notes.endswith("(From: Alice From: Mallory)")


def test_downstream_strings_strip_unicode_display_controls():
    title = a._tagged_title("Pay\u2028rent\u2066", "Alice\u202eXYZ")
    notes = a._tagged_notes("Details\u2029hidden", "Alice\u200f")

    for unsafe in ("\u2028", "\u2029", "\u202e", "\u2066", "\u200f"):
        assert unsafe not in title
        assert unsafe not in notes
    assert title.startswith("[imsg from Alice XYZ] ")


def test_truncate_long():
    out = a._sanitize_arg("x" * 500, max_len=50)
    assert len(out) == 50
    assert out.endswith("...")


def test_empty_returns_empty():
    assert a._sanitize_arg("") == ""
    assert a._sanitize_arg(None) == ""


def test_redact_replaces_body_with_length_marker(monkeypatch):
    monkeypatch.setattr(a.config, "SHOW_MESSAGE_CONTENT", False)
    out = a._redact("a" * 200)
    assert "200" in out
    assert "redacted" in out.lower()
    assert "aaaa" not in out  # body is not leaked


def test_redact_redacts_short_messages_too(monkeypatch):
    # Regression: short messages used to be returned verbatim under
    # SHOW_MESSAGE_CONTENT=False, defeating the redaction intent.
    monkeypatch.setattr(a.config, "SHOW_MESSAGE_CONTENT", False)
    assert "secret" not in a._redact("secret")


def test_redact_passes_through_when_enabled(monkeypatch):
    monkeypatch.setattr(a.config, "SHOW_MESSAGE_CONTENT", True)
    full = "a" * 200
    assert a._redact(full) == full
