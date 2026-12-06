"""A refresh that would strip most names is not applied unless explicitly allowed.

A transiently empty or half-loaded address book must not reset every display
name: each reset queues chunk rebuilds and, with semantic indexing on, paid
re-embedding.
"""

from __future__ import annotations

import pytest

from saidwhen import mcp_server, sync
from saidwhen.store import db
from tests._provider_contacts import (
    add_handles,
    alias_rows,
    card,
    display_names,
    nth_address,
    refresh_attempt,
    refresh_with,
    use_providers,
)

# What a refresh of 30 named contacts that would clear them all records.
BLOCKED_ATTEMPT = {
    "status": "mass_clear_blocked",
    "would_clear": 30,
    "named": 30,
    "threshold": 25,
}


def _name(index: int) -> str:
    return f"Person{index} Example"


def _named_mirror(mirror, monkeypatch, count: int) -> None:
    """Give ``count`` mirror handles an Apple name, each with one chat."""
    add_handles(mirror, *(nth_address(index) for index in range(count)))
    for index in range(count):
        db.upsert_chat(mirror, index + 1, f"guid-{index}", "", nth_address(index))
    mirror.commit()
    assert refresh_with(mirror, monkeypatch, apple=_cards(range(count))) == count
    db.clear_chunk_rebuild_queue(mirror)
    mirror.commit()


def _cards(indexes) -> list[db.ContactCard]:
    return [card(f"apple:icloud:{index}", _name(index), nth_address(index)) for index in indexes]


def test_mass_clear_is_rolled_back_and_recorded(mirror, monkeypatch, capsys):
    _named_mirror(mirror, monkeypatch, 30)
    names_before = display_names(mirror)
    aliases_before = alias_rows(mirror)
    refresh_before = db.get_integration_state_row(mirror, db.CONTACT_REFRESH_KEY)
    capsys.readouterr()

    # The address book read "succeeds" but returns nothing.
    changed: set[str] = set()

    assert refresh_with(mirror, monkeypatch, apple=[], changed_addresses=changed) == 0

    assert changed == set()
    assert display_names(mirror) == names_before
    assert alias_rows(mirror) == aliases_before
    assert db.pending_chunk_rebuild_chat_ids(mirror) == []
    assert not mirror.in_transaction
    assert refresh_attempt(mirror) == BLOCKED_ATTEMPT
    # The last applied refresh is still the one on record.
    assert db.get_integration_state_row(mirror, db.CONTACT_REFRESH_KEY) == refresh_before
    warning = capsys.readouterr().err
    assert warning.count("\n") == 1
    assert "30 of 30 named contacts (limit 25)" in warning
    # Counts only: no name and no number.
    assert "Example" not in warning
    assert "+1555" not in warning


def test_allow_mass_clear_applies_the_same_refresh(mirror, monkeypatch):
    _named_mirror(mirror, monkeypatch, 30)

    assert refresh_with(mirror, monkeypatch, apple=[], allow_mass_clear=True) == 30

    assert display_names(mirror) == {nth_address(index): nth_address(index) for index in range(30)}
    assert alias_rows(mirror) == set()
    assert db.pending_chunk_rebuild_chat_ids(mirror) == list(range(1, 31))
    assert refresh_attempt(mirror) == {"status": "ok"}


@pytest.mark.parametrize(
    ("named", "removed", "blocked"),
    [
        # Up to 25 names may always go.
        (30, 25, False),
        (30, 26, True),
        # Above 250 named contacts the limit is 10% of them.
        (400, 40, False),
        (400, 41, True),
    ],
)
def test_mass_clear_threshold(mirror, monkeypatch, named, removed, blocked):
    _named_mirror(mirror, monkeypatch, named)

    refreshed = refresh_with(mirror, monkeypatch, apple=_cards(range(removed, named)))

    assert refreshed == (0 if blocked else removed)

    still_named = sum(name != address for address, name in display_names(mirror).items())
    assert still_named == (named if blocked else named - removed)


def test_renames_and_new_names_never_trip_the_guard(mirror, monkeypatch):
    _named_mirror(mirror, monkeypatch, 30)
    renamed = [
        card(f"apple:icloud:{index}", f"Renamed{index} Example", nth_address(index))
        for index in range(30)
    ]

    assert refresh_with(mirror, monkeypatch, apple=renamed) == 30
    assert display_names(mirror)[nth_address(0)] == "Renamed0 Example"


def test_refresh_names_flag_overrides_the_guard(mirror, monkeypatch):
    _named_mirror(mirror, monkeypatch, 30)
    use_providers(monkeypatch, apple=[])
    monkeypatch.setattr(sync, "embed_and_upsert", lambda *_args, **_kwargs: 0)

    sync._run_cli(sync._parse_cli(["--refresh-names"]))

    assert display_names(mirror)[nth_address(0)] == nth_address(0)


def test_blocked_refresh_is_visible_in_index_status(mirror, monkeypatch):
    _named_mirror(mirror, monkeypatch, 30)
    refresh_with(mirror, monkeypatch, apple=[])

    assert mcp_server.tool_index_status()[db.CONTACT_REFRESH_ATTEMPT_KEY] == BLOCKED_ATTEMPT
