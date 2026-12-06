"""Frozen outputs of every helper that shipped repair migrations call.

Migrations v19-v22 have already run on real mirrors. A mirror that has not
yet run them must get byte-identical results, so refactors of these helpers
(and the patterns and SQL they use) must keep every recorded output.
Regenerate the golden file only for a new migration, never to accommodate a
change.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from saidwhen.store import db, message_types, typedstream

_GOLDEN = json.loads(
    (Path(__file__).with_name("golden_migration_helpers.json")).read_text(encoding="utf-8")
)


def test_patterns_are_unchanged():
    assert {
        "v19": db._LEAKED_ATTRIBUTE_KEY_BODY.pattern,
        "v21_token": db._QUOTED_TRANSFER_GUID_RE.pattern,
        "v21_run": db._QUOTED_TRANSFER_GUID_RUN_RE.pattern,
        "v21_filler": db._MARKER_FILLER_RE.pattern,
        "attr_key": typedstream.ATTRIBUTE_KEY_RE.pattern,
        "uuid": typedstream.UUID_RE.pattern,
        "archive_run": typedstream._ARCHIVE_METADATA_RUN_RE.pattern,
        "edge": typedstream.EDGE_FILLER,
        "v22_tapback_index_where": db._V22_TAPBACK_INDEX_WHERE,
    } == _GOLDEN["patterns"]


def test_live_tapback_predicate_is_the_one_the_v22_index_was_created_with():
    # SQLite uses the partial index only for a query that implies its WHERE
    # clause. An edited predicate needs a new migration that recreates it.
    assert message_types.tapback_sql() == db._V22_TAPBACK_INDEX_WHERE


def test_v19_exact_key_match_is_unchanged():
    assert {
        text: bool(db._LEAKED_ATTRIBUTE_KEY_BODY.fullmatch(text.strip()))
        for text in _GOLDEN["v19_match"]
    } == _GOLDEN["v19_match"]


@pytest.mark.parametrize("helper", ["v20", "v21"])
def test_repair_rules_are_unchanged(helper):
    repair = {
        "v20": db._repaired_attribute_key_body,
        "v21": db._repaired_transfer_guid_body,
    }[helper]
    assert [[text, types, repair(text, types)] for text, types, _ in _GOLDEN[helper]] == (
        _GOLDEN[helper]
    )


def test_shared_text_helpers_are_unchanged():
    assert {
        text: typedstream.strip_archive_metadata(text) for text in _GOLDEN["strip_archive_metadata"]
    } == _GOLDEN["strip_archive_metadata"]
    assert {
        text: typedstream.strip_scavenged_length_prefix(text) for text in _GOLDEN["strip_length"]
    } == _GOLDEN["strip_length"]
    assert {
        str(types): sorted(db._attachment_families(None if types == "None" else types))
        for types in _GOLDEN["families"]
    } == _GOLDEN["families"]
    assert [
        [
            mime_types,
            generic,
            message_types.attachment_marker_text(mime_types, has_generic_attachment=generic),
        ]
        for mime_types, generic, _ in _GOLDEN["markers"]
    ] == _GOLDEN["markers"]
