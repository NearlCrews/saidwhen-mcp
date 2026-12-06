"""Migration v20 strips leaked archive metadata from mixed message bodies.

v19 blanked bodies that were only an attribute key. Bodies that mixed a key
(or file-transfer GUID) with real text or attachment markers need the
metadata removed while the user's text and markers stay intact.
"""

from __future__ import annotations

import pytest

from saidwhen import sync
from saidwhen.store import db
from tests._helpers import mirror_texts, seed_body_repair_mirror

_UUID = "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"
_LENGTH_PREFIXED = "Haha " + "x" * 101  # 106 characters -> length byte "j"

_CASES: dict[int, tuple[str, list[str], str | None]] = {
    # rowid: (stored body, attachment MIME types, expected body)
    1: (f"__kIMFileTransferGUIDAttributeNameat_0_{_UUID} [image]", ["image/jpeg"], "[image]"),
    2: (f"__kIMFileTransferGUIDAttributeName at_0_{_UUID}", [], None),
    3: (
        (
            "Dinner at 7? __kIMMessagePartAttributeName "
            f"__kIMFileTransferGUIDAttributeName at_1_{_UUID} [video]"
        ),
        ["video/mp4"],
        "Dinner at 7? [video]",
    ),
    4: ("First part__kIMMessagePartAttributeNameSecond part", [], "First part Second part"),
    5: (f"Hi there __kIMFileTransferGUIDAttributeName{_UUID}", [], "Hi there"),
    6: (f"+j{_LENGTH_PREFIXED}__kIMMessagePartAttributeName", [], _LENGTH_PREFIXED),
    7: ("+1 call me __kIMMessagePartAttributeName", [], "+1 call me"),
    8: (f"__kIMFileTransferGUIDAttributeName at_0_{_UUID} image", ["image/png"], "[image]"),
    9: (f"__kIMFileTransferGUIDAttributeName at_0_{_UUID} image", [], None),
    10: ("￼  keep  spacing ￼__kIMMessagePartAttributeName", [], "keep  spacing"),
    # Never candidates: no case-sensitive attribute key.
    11: ("Kim said hi", [], "Kim said hi"),
    12: ("kimchi tonight?", [], "kimchi tonight?"),
    13: (f"My token is {_UUID} ok", [], f"My token is {_UUID} ok"),
    14: ("image", [], "image"),
    15: ("KIMMESSAGEPARTATTRIBUTENAME", [], "KIMMESSAGEPARTATTRIBUTENAME"),
}
_CHANGED = {rowid for rowid, (body, _types, expected) in _CASES.items() if body != expected}


@pytest.fixture
def mixed(mirror):
    seed_body_repair_mirror(
        mirror,
        {
            rowid: (1 if rowid <= 10 else 2, body, types)
            for rowid, (body, types, _expected) in _CASES.items()
        },
        user_version=19,
    )
    return mirror


def _repair(mirror) -> None:
    db._migrate_v20_strip_attribute_key_tokens(mirror)
    mirror.commit()


def test_v20_strips_metadata_and_keeps_user_text(mixed):
    _repair(mixed)

    assert mirror_texts(mixed) == {rowid: expected for rowid, (_b, _t, expected) in _CASES.items()}


def test_v20_keeps_fts_consistent_and_queues_only_changed_chats(mixed):
    _repair(mixed)

    for term in ("kIMMessagePartAttributeName", "kIMFileTransferGUIDAttributeName", "at_0"):
        rows = mixed.execute(
            "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", (f'"{term}"',)
        ).fetchall()
        assert [row[0] for row in rows if row[0] in _CHANGED] == []
    mixed.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
    assert db.pending_chunk_rebuild_chat_ids(mixed) == [1]
    assert db.chunk_rebuild_deletion_floors(mixed) == {}


def test_v20_is_idempotent(mixed):
    _repair(mixed)
    before = mirror_texts(mixed)
    mixed.execute("DELETE FROM chunk_rebuild_queue")

    db._migrate_v20_strip_attribute_key_tokens(mixed)

    assert mirror_texts(mixed) == before
    assert db.pending_chunk_rebuild_chat_ids(mixed) == []


def test_rebuilt_chunks_carry_no_archive_metadata(mixed):
    _repair(mixed)

    sync._rebuild_chats_and_clean_vectors(mixed, [])

    documents = "\n".join(row[0] for row in mixed.execute("SELECT document FROM chunks"))
    assert "AttributeName" not in documents
    assert "at_0_" not in documents
    assert "at_1_" not in documents
    assert "Dinner at 7? [video]" in documents


def test_v20_is_registered_after_v19(mixed):
    db._run_migrations(mixed)

    assert mixed.execute("PRAGMA user_version").fetchone()[0] >= 20
    assert mirror_texts(mixed)[3] == "Dinner at 7? [video]"
