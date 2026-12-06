"""Migration v19 blanks archive rows holding a leaked typedstream key name.

The old whitespace-body bug stored Apple attribute keys such as
"kIMMessagePartAttributeName" as message text. Rows still in chat.db were
fixed by a full resync; archive-only rows need this repair.
"""

from __future__ import annotations

import re

import pytest

from saidwhen import sync
from saidwhen.store import db
from tests._helpers import build_chunks, mirror_texts, seed_body_repair_mirror

_BODIES = {
    1: (1, "kIMMessagePartAttributeName"),
    2: (1, "kIMBaseWritingDirectionAttributeName"),
    3: (2, "  __kIMFileTransferGUIDAttributeName\n"),
    4: (1, "Kim"),
    5: (1, "kimchi tonight?"),
    6: (2, "see kIMMessagePartAttributeName in the logs"),
    7: (1, "KIMMESSAGEPARTATTRIBUTENAME"),
    8: (1, "kIM2AttributeName"),
    9: (3, "hello"),
}
_BLANKED = {1, 2, 3}
_TOKEN_LINE = re.compile(r": _*kIM[A-Za-z]+AttributeName$", re.MULTILINE)
_EMPTY_BODY_LINE = re.compile(r"^\[[^]]+\] [^:\n]+: $", re.MULTILINE)


@pytest.fixture
def leaked(mirror):
    seed_body_repair_mirror(
        mirror,
        {rowid: (chat_id, text, []) for rowid, (chat_id, text) in _BODIES.items()},
        user_version=18,
    )
    assert _TOKEN_LINE.search(_documents(mirror))
    return mirror


def _repair(mirror) -> None:
    """Run only v19; v20 later strips tokens embedded in longer bodies."""
    db._migrate_v19_blank_attribute_key_bodies(mirror)
    mirror.commit()


def _fts(mirror, term: str) -> list[int]:
    return [
        row[0]
        for row in mirror.execute(
            "SELECT rowid FROM messages_fts WHERE messages_fts MATCH ? ORDER BY rowid",
            (f'"{term}"',),
        )
    ]


def _documents(mirror) -> str:
    return "\n".join(row[0] for row in mirror.execute("SELECT document FROM chunks"))


def test_v19_blanks_only_exact_case_sensitive_key_names(leaked):
    _repair(leaked)

    texts = mirror_texts(leaked)
    assert {rowid for rowid, text in texts.items() if text is None} == _BLANKED
    assert {rowid: texts[rowid] for rowid in _BODIES if rowid not in _BLANKED} == {
        rowid: text for rowid, (_chat, text) in _BODIES.items() if rowid not in _BLANKED
    }


def test_v19_keeps_fts_consistent(leaked):
    _repair(leaked)

    assert _fts(leaked, "kIMBaseWritingDirectionAttributeName") == []
    # FTS folds case, so the untouched all-caps row 7 still matches.
    assert _fts(leaked, "kIMMessagePartAttributeName") == [6, 7]
    assert _fts(leaked, "kimchi") == [5]
    leaked.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")


def test_v19_queues_affected_chats_and_is_idempotent(leaked):
    _repair(leaked)
    assert db.pending_chunk_rebuild_chat_ids(leaked) == [1, 2]
    assert db.chunk_rebuild_deletion_floors(leaked) == {}

    before = mirror_texts(leaked)
    db._migrate_v19_blank_attribute_key_bodies(leaked)

    assert mirror_texts(leaked) == before
    assert db.pending_chunk_rebuild_chat_ids(leaked) == [1, 2]


def test_rebuilt_chunks_drop_key_name_lines(leaked):
    _repair(leaked)

    sync._rebuild_chats_and_clean_vectors(leaked, [])

    documents = _documents(leaked)
    assert not _TOKEN_LINE.search(documents)
    assert not _EMPTY_BODY_LINE.search(documents)
    assert "see kIMMessagePartAttributeName in the logs" in documents
    assert not db.has_pending_chunk_rebuilds(leaked)


def test_chunk_builder_skips_messages_without_a_body():
    messages = [
        {"rowid": 1, "date_unix": 100.0, "is_from_me": 0, "sender_handle": "a", "text": None},
        {"rowid": 2, "date_unix": 160.0, "is_from_me": 0, "sender_handle": "a", "text": "  "},
        {"rowid": 3, "date_unix": 220.0, "is_from_me": 0, "sender_handle": "a", "text": "hi"},
    ]

    chunks = build_chunks(messages, 1, "Chat", "a", {})

    assert len(chunks) == 1
    assert chunks[0]["document"].splitlines()[1:] == ["[1970-01-01 00:03] a: hi"]
    assert chunks[0]["start_date_unix"] == 220.0
