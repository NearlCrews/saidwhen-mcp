"""Focused regressions for store, config, typedstream, and sync review fixes."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from saidwhen import config, sync
from saidwhen.store import bursts, db, typedstream
from tests._chat_db_harness import (
    BASE_APPLE_NS,
    DAY_NS,
    add_chat,
    add_messages,
    add_reaction,
    open_chat_db,
)
from tests._helpers import mirror_message


def test_purge_before_physically_drops_fts_tokens_and_rebuilds_cross_chat_reaction_chunks(
    chat_db: Path, mirror: sqlite3.Connection
) -> None:
    purged_term = "purgedtermmarkerxyz"
    add_chat(chat_db, 2, "SecondChat")
    with sqlite3.connect(chat_db) as src:
        src.execute(
            "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id) "
            "VALUES(1,'guid-1',?,0,?,'iMessage',1)",
            (BASE_APPLE_NS + DAY_NS, f"early note {purged_term}"),
        )
        src.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,1)")
        # Cross-chat reaction in chat 2 quoting message 1 from chat 1, dated 5 days later.
        src.execute(
            "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id,"
            "associated_message_guid,associated_message_type) "
            "VALUES(2,'guid-2',?,0,NULL,'iMessage',1,'p:0/guid-1',2000)",
            (BASE_APPLE_NS + 6 * DAY_NS,),
        )
        src.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(2,2)")
        src.execute(
            "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id) "
            "VALUES(3,'guid-3',?,0,'later benign text','iMessage',1)",
            (BASE_APPLE_NS + 6 * DAY_NS + 10**9,),
        )
        src.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(2,3)")

    sync.sync()
    cutoff_ts = config.apple_to_unix(BASE_APPLE_NS + 3 * DAY_NS)
    sync.purge_before(cutoff_ts)

    fresh = db.get_conn()
    reaction_text = fresh.execute("SELECT text FROM messages WHERE rowid=2").fetchone()["text"]
    assert purged_term not in reaction_text
    chat2_chunks = fresh.execute("SELECT document FROM chunks WHERE chat_id=2").fetchall()
    assert all(purged_term not in row["document"] for row in chat2_chunks)
    fts_blobs = fresh.execute("SELECT block FROM messages_fts_data").fetchall()
    assert all(purged_term.encode("utf-8") not in bytes(row["block"]) for row in fts_blobs)


def test_reconcile_source_rows_scrubs_surviving_reaction_quotes(
    chat_db: Path, mirror: sqlite3.Connection
) -> None:
    deleted_term = "vanishedparentquote"
    with sqlite3.connect(chat_db) as src:
        src.execute(
            "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id) "
            "VALUES(1,'guid-1',?,0,?,'iMessage',1)",
            (BASE_APPLE_NS + DAY_NS, f"early phrase {deleted_term}"),
        )
        src.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,1)")
    add_reaction(chat_db, 2, 1)
    sync.sync()

    with sqlite3.connect(chat_db) as src:
        src.execute("DELETE FROM message WHERE ROWID=1")
        src.execute("DELETE FROM chat_message_join WHERE message_id=1")

    with open_chat_db(chat_db) as source:
        res = sync.reconcile_source_rows(
            source, mirror, apply_deletions=True, allow_mass_delete=True
        )
    assert res["deleted"] == 1
    reaction = mirror.execute("SELECT text FROM messages WHERE rowid=2").fetchone()
    assert reaction is not None
    assert deleted_term not in reaction["text"]


def test_incremental_parent_edit_updates_existing_reaction_quote(
    chat_db: Path, mirror: sqlite3.Connection
) -> None:
    with sqlite3.connect(chat_db) as src:
        src.execute(
            "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id) "
            "VALUES(1,'guid-1',?,0,'original draft phrase','iMessage',1)",
            (BASE_APPLE_NS + DAY_NS,),
        )
        src.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,1)")
    add_reaction(chat_db, 2, 1)
    sync.sync()

    with sqlite3.connect(chat_db) as src:
        src.execute(
            "UPDATE message SET text='revised replacement phrase', date_edited=? WHERE ROWID=1",
            (BASE_APPLE_NS + 2 * DAY_NS,),
        )
    sync.sync()

    reaction_text = mirror.execute("SELECT text FROM messages WHERE rowid=2").fetchone()["text"]
    assert "original draft phrase" not in reaction_text
    assert "revised replacement phrase" in reaction_text


def test_bp_reaction_prefix_and_3006_custom_emoji_removal_are_supported(
    chat_db: Path, mirror: sqlite3.Connection
) -> None:
    add_messages(chat_db, [1])
    with sqlite3.connect(chat_db) as src:
        src.execute(
            "INSERT INTO message(ROWID,guid,date,is_from_me,text,service,handle_id,"
            "associated_message_guid,associated_message_type) "
            "VALUES(2,'guid-2',?,0,?,'iMessage',1,'bp:guid-1',3006)",
            (BASE_APPLE_NS + 2 * DAY_NS, "Removed 🎉 from \u201cmessage 1\u201d"),
        )
        src.execute("INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,2)")

    sync.sync()
    row = mirror.execute(
        "SELECT text, associated_message_type FROM messages WHERE rowid=2"
    ).fetchone()
    assert row is not None
    assert row["associated_message_type"] == 3006
    assert "removed reaction (🎉)" in row["text"]
    assert "'message 1'" in row["text"]


def test_scavenge_attributed_body_preserves_supplementary_emoji_and_typedstream_bounds_plus() -> (
    None
):
    raw = b"\x04\x0bstreamtyped\x00\x00" + "🎉🚀✨ celebration + dinner!".encode() + b"\x00"
    assert typedstream.decode(raw) is None
    scavenged = sync._extract_attributed_body_text(raw)
    assert scavenged == "🎉🚀✨ celebration + dinner!"


def test_zoneinfo_default_path_and_format_ts_none_and_dotenv_prevalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        config._zoneinfo_key_for_path(Path("/usr/share/zoneinfo.default/America/New_York"))
        == "America/New_York"
    )
    assert config.format_ts(None) == "invalid date"

    bad_dotenv = tmp_path / ".env"
    bad_dotenv.write_bytes(b'SAFE_BEFORE="1"\nBAD_NUL="a\x00b"\n')
    bad_dotenv.chmod(0o600)
    monkeypatch.delenv("SAFE_BEFORE", raising=False)
    monkeypatch.delenv("BAD_NUL", raising=False)
    config._load_private_dotenv(bad_dotenv)
    assert "SAFE_BEFORE" not in os.environ
    assert "BAD_NUL" not in os.environ

    clean_dotenv = tmp_path / ".env.parsed"
    clean_dotenv.write_text('SAFE_BEFORE="1"\n', encoding="utf-8")
    clean_dotenv.chmod(0o600)
    monkeypatch.setattr(
        config,
        "dotenv_values",
        lambda **_kw: {"SAFE_BEFORE": "1", "BAD_NUL": "a\x00b"},
    )
    config._load_private_dotenv(clean_dotenv)
    assert "SAFE_BEFORE" not in os.environ
    assert "BAD_NUL" not in os.environ

    monkeypatch.setattr(
        config,
        "dotenv_values",
        lambda **_kw: {"SAFE_BEFORE": "1", "BAD_SURR": "\ud800"},
    )
    config._load_private_dotenv(clean_dotenv)
    assert "SAFE_BEFORE" not in os.environ
    assert "BAD_SURR" not in os.environ


def test_phone_extension_stripping_and_burst_chat_label_and_guards(
    mirror: sqlite3.Connection,
) -> None:
    assert db._parse_phone("Mobile: 555-123-4567 x89", "US") == "+15551234567"

    db.upsert_contact(mirror, "+15551234567", "Alice Example", 1)
    db.upsert_chat(mirror, 1, "chat-1", "", "+15551234567")
    db.upsert_messages(
        mirror,
        [mirror_message(1, "Dinner tonight?", chat_id=1, sender_handle="+15551234567")],
    )
    mirror.commit()

    row = mirror.execute(f"{bursts.message_select_sql()} WHERE m.rowid = 1").fetchone()
    msg = bursts.row_to_message_dict(row, {"+15551234567": "Alice Example"}, is_context=False)
    grouped = bursts.group_into_bursts([msg])
    assert len(grouped) == 1
    assert grouped[0].chat == "Alice Example"

    invalid_bool_chat_id: object = True
    assert bursts.fetch_burst_context(invalid_bool_chat_id, before_ts=10.0) == []
    assert bursts.fetch_burst_context("1", before_ts=10.0) == []
    assert bursts.fetch_burst_context(0, before_ts=10.0) == []
    with pytest.raises(ValueError, match="through_ts"):
        bursts.fetch_burst_context(1, before_ts=20.0, through_ts=10.0)
