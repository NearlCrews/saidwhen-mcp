"""Migration v21 strips leaked ``" $<UUID>`` transfer GUIDs from bodies.

"$" is the typedstream length byte (0x24 = 36) of a 36-character UUID; the
old scavenger stored it (after '" ' archive bytes) ahead of sync's own
attachment marker. Marker-only rows become exactly what a sync stores today.
"""

from __future__ import annotations

import pytest

from saidwhen import sync
from saidwhen.store import db
from tests._helpers import mirror_texts, seed_body_repair_mirror

_U = "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"
_BLOB = "".join(f"r9rQ${_U}x7" for _ in range(6))

_CASES: dict[int, tuple[str, list[str], str | None]] = {
    # rowid: (stored body, attachment MIME types, expected body)
    1: (f'" ${_U} [image]', ["image/jpeg"], "[image]"),
    2: (f'" ${_U} [video]', ["video/quicktime"], "[video]"),
    3: (f'" ${_U}& [image]', ["image/heic"], "[image]"),
    4: (f'" ${_U} [image]', [], "[image]"),
    5: (f'" ${_U}', [], None),
    6: (f'" ${_U}', ["image/png"], "[image]"),
    7: (f'See you at 5 " ${_U} [image]', ["image/jpeg"], "See you at 5 [image]"),
    8: (f'Running late " ${_U}', [], "Running late"),
    9: (f'" ${_U}" ${_U} [image] [video]', ["image/jpeg", "video/mp4"], "[image] [video]"),
    10: (f'lol 😂 " ${_U} [image]', ["image/jpeg"], "lol 😂 [image]"),
    # Never candidates: no quote-space-dollar-UUID token.
    11: (_BLOB, [], _BLOB),
    12: (f"My token is {_U}", [], f"My token is {_U}"),
    13: ("$5 image", [], "$5 image"),
    14: (f"${_U} [image]", ["image/jpeg"], f"${_U} [image]"),
    15: (f'"${_U} [image]', ["image/jpeg"], f'"${_U} [image]'),
}
_CHANGED = {rowid for rowid, (body, _types, expected) in _CASES.items() if body != expected}


@pytest.fixture
def leaked(mirror):
    seed_body_repair_mirror(
        mirror,
        {
            rowid: (1 if rowid <= 10 else 2, body, types)
            for rowid, (body, types, _expected) in _CASES.items()
        },
        user_version=20,
    )
    return mirror


def _repair(mirror) -> None:
    db._migrate_v21_strip_quoted_transfer_guids(mirror)
    mirror.commit()


def test_v21_repairs_each_shape(leaked):
    _repair(leaked)

    assert mirror_texts(leaked) == {rowid: expected for rowid, (_b, _t, expected) in _CASES.items()}
    assert len(_CHANGED) == 10


def test_v21_keeps_fts_consistent_and_queues_only_changed_chats(leaked):
    _repair(leaked)

    rows = leaked.execute(
        "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?", ('"0A1B2C3D"',)
    ).fetchall()
    assert sorted(row[0] for row in rows) == [11, 12, 14, 15]
    leaked.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
    assert db.pending_chunk_rebuild_chat_ids(leaked) == [1]
    assert db.chunk_rebuild_deletion_floors(leaked) == {}


def test_v21_is_idempotent(leaked):
    _repair(leaked)
    before = mirror_texts(leaked)
    leaked.execute("DELETE FROM chunk_rebuild_queue")

    _repair(leaked)

    assert mirror_texts(leaked) == before
    assert db.pending_chunk_rebuild_chat_ids(leaked) == []


def test_rebuilt_chunks_carry_no_transfer_guids(leaked):
    _repair(leaked)

    sync._rebuild_chats_and_clean_vectors(leaked, [])

    chat_one = "\n".join(
        row[0] for row in leaked.execute("SELECT document FROM chunks WHERE chat_id=1")
    )
    assert _U not in chat_one
    assert "See you at 5 [image]" in chat_one


def test_v21_is_registered_after_v20(leaked):
    db._run_migrations(leaked)

    assert leaked.execute("PRAGMA user_version").fetchone()[0] >= 21
    assert mirror_texts(leaked)[1] == "[image]"
