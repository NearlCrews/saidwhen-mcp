"""``action_scanner._render_user_context`` — kids vs. no-kids prompt branches."""

from saidwhen import config
from saidwhen.actions import scanner as action_scanner


def test_no_kids_minimal_context(monkeypatch):
    monkeypatch.setattr(config, "USER_NAME", "Tester")
    monkeypatch.setattr(config, "KIDS", [])
    out = action_scanner._render_user_context()
    assert "Tester" in out
    assert "kids" not in out.lower()


def test_kids_listed_and_relevance_rule(monkeypatch):
    monkeypatch.setattr(config, "USER_NAME", "Parent")
    monkeypatch.setattr(config, "KIDS", ["Alice", "Bram"])
    out = action_scanner._render_user_context()
    assert "Alice" in out
    assert "Bram" in out
    assert "OTHER people's kids" in out
