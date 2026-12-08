"""Platform/sync safety regressions."""

from __future__ import annotations

import json
import sqlite3
import stat
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from saidwhen import config, search, sync
from saidwhen.store import db
from tests._helpers import (
    FakeLanceTable,
    build_chunks,
    fetch_handles_direct,
    fetch_messages_direct,
    make_lance_store,
    mirror_message,
)
from tests._provider_contacts import refresh_with


def _stub_sync_phases(monkeypatch, source, *, state, rebuild):
    """Stub every ``sync.sync`` phase except the chunk rebuild and semantic tail."""
    monkeypatch.setattr(sync, "_initial_sync_state", lambda *, full=False: dict(state))
    monkeypatch.setattr(sync, "_load_purge_cutoff", lambda _mirror: 0.0)
    monkeypatch.setattr(sync, "_load_sync_address_book", lambda _mirror: {})
    monkeypatch.setattr(sync, "_open_message_source", lambda: source)
    monkeypatch.setattr(sync, "_sync_chat_phase", lambda *_args: [])
    monkeypatch.setattr(sync, "_sync_message_phase", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        sync,
        "_sync_contact_phase",
        lambda _mirror, address_book, *_args, **_kwargs: (address_book, []),
    )
    monkeypatch.setattr(sync, "_rebuild_synced_chunks", rebuild)
    monkeypatch.setattr(sync, "save_state", lambda _state: None)
    monkeypatch.setattr(sync, "_record_sync_success", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sync, "_checkpoint_after_large_sync", lambda *_args: None)


def test_embedding_disclosure_refuses_symlink_marker(tmp_path, monkeypatch, capsys):
    target = tmp_path / "unrelated.txt"
    target.write_text("keep me", encoding="utf-8")
    marker = tmp_path / "ack"
    marker.symlink_to(target)
    monkeypatch.setattr(sync, "_embedding_disclosure_marker", lambda: marker)

    sync._embedding_disclosure_if_needed()

    assert target.read_text(encoding="utf-8") == "keep me"
    assert marker.is_symlink()
    stderr = capsys.readouterr().err
    assert "NOTICE: embedding sends message bodies" in stderr
    assert "could not persist" in stderr


def test_sync_lock_refuses_symlink_without_touching_target(
    tmp_path,
    monkeypatch,
):
    target = tmp_path / "sentinel.txt"
    target.write_text("keep", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "sync.lock").symlink_to(target)
    monkeypatch.setattr(config, "DATA_DIR", data_dir)

    with pytest.raises(RuntimeError, match="safely open private lock"):
        sync.main([])

    assert target.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], 0),
        (["--full"], 1),
        (["--rebuild-local-index"], 1),
        (["--purge-before", "2026-01-01"], 1),
    ],
)
def test_sync_lock_busy_is_failure_for_explicit_operations(
    tmp_path,
    monkeypatch,
    argv,
    expected,
):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")

    def busy(*_args, **_kwargs):
        raise BlockingIOError

    monkeypatch.setattr(sync.fcntl, "flock", busy)
    monkeypatch.setattr(
        sync,
        "_run_cli",
        lambda _args: pytest.fail("busy lock must prevent the operation"),
    )

    assert sync.main(argv) == expected


def test_purge_cli_uses_earliest_real_local_instant(monkeypatch):
    """A date cutoff must not invent midnight during a timezone gap."""
    monkeypatch.setattr(config, "TZ", ZoneInfo("America/Sao_Paulo"))
    monkeypatch.setattr(config, "TIMEZONE", "America/Sao_Paulo")
    captured: list[float] = []
    monkeypatch.setattr(
        sync,
        "purge_before",
        lambda cutoff: captured.append(cutoff) or (0, 0, 0),
    )

    sync._run_cli(sync._parse_cli(["--purge-before", "2018-11-04"]))

    cutoff = config.start_of_local_day(sync.datetime(2018, 11, 4).date())
    assert cutoff.hour == 1
    assert captured == [cutoff.timestamp()]


def test_invalid_purge_date_does_not_echo_argument(capsys):
    private_argument = "not-a-date-private-value"

    with pytest.raises(SystemExit):
        sync._parse_cli(["--purge-before", private_argument])

    assert private_argument not in capsys.readouterr().err


@pytest.fixture
def existing_semantic_store():
    """Model a LanceDB store left on disk, which cleanup must always scrub."""
    make_lance_store()


def _message(rowid: int, date_unix: float, text: str) -> dict:
    return mirror_message(rowid, text, date_unix=date_unix)


def _direct_source(message_count: int) -> sqlite3.Connection:
    source = sqlite3.connect(":memory:")
    source.row_factory = sqlite3.Row
    source.executescript(
        """
        CREATE TABLE message (
            guid TEXT,
            date INTEGER,
            is_from_me INTEGER,
            text TEXT,
            service TEXT,
            date_edited INTEGER,
            date_retracted INTEGER,
            associated_message_guid TEXT,
            associated_message_type INTEGER,
            expressive_send_style_id TEXT,
            handle_id INTEGER,
            attributedBody BLOB
        );
        CREATE TABLE handle (id TEXT);
        CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER);
        CREATE TABLE message_attachment_join (
            message_id INTEGER,
            attachment_id INTEGER
        );
        CREATE TABLE attachment (mime_type TEXT);
        INSERT INTO handle(ROWID,id) VALUES(1,'+15551234567');
        """
    )
    for rowid in range(1, message_count + 1):
        source.execute(
            """
            INSERT INTO message(
                ROWID,guid,date,is_from_me,text,service,date_edited,
                date_retracted,associated_message_guid,
                associated_message_type,expressive_send_style_id,
                handle_id,attributedBody
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                rowid,
                f"guid-{rowid}",
                rowid,
                0,
                f"message {rowid}",
                "iMessage",
                rowid if rowid == message_count else 0,
                0,
                None,
                None,
                None,
                1,
                b"x" * 1024,
            ),
        )
        source.execute(
            "INSERT INTO chat_message_join(chat_id,message_id) VALUES(1,?)",
            (rowid,),
        )
    source.commit()
    return source


def _direct_chat_source(
    chats: list[tuple[int, str, str]],
    participants: list[tuple[int, int, str]],
) -> sqlite3.Connection:
    source = sqlite3.connect(":memory:")
    source.row_factory = sqlite3.Row
    source.executescript(
        """
        CREATE TABLE chat (guid TEXT, display_name TEXT);
        CREATE TABLE handle (id TEXT);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        """
    )
    source.executemany(
        "INSERT INTO chat(ROWID,guid,display_name) VALUES(?,?,?)",
        chats,
    )
    for chat_id, handle_id, address in participants:
        source.execute(
            "INSERT OR IGNORE INTO handle(ROWID,id) VALUES(?,?)",
            (handle_id, address),
        )
        source.execute(
            "INSERT INTO chat_handle_join(chat_id,handle_id) VALUES(?,?)",
            (chat_id, handle_id),
        )
    source.commit()
    return source


def test_direct_chat_read_is_bounded_and_deterministic(monkeypatch):
    source = _direct_chat_source(
        [(1, "guid-1", "Example")],
        [
            (1, 2, "z@example.com"),
            (1, 1, "a@example.com"),
        ],
    )
    monkeypatch.setattr(config, "IMSG_CHAT_LIMIT", 10)

    try:
        chats = sync.fetch_chats_direct(source)
    finally:
        source.close()

    assert chats == [
        {
            "chat_id": 1,
            "guid": "guid-1",
            "display_name": "Example",
            "participants": "a@example.com,z@example.com",
        }
    ]


def test_direct_chat_count_limit_fails_closed(monkeypatch):
    source = _direct_chat_source(
        [
            (1, "guid-1", "One"),
            (2, "guid-2", "Two"),
        ],
        [],
    )
    monkeypatch.setattr(config, "IMSG_CHAT_LIMIT", 1)

    try:
        with pytest.raises(RuntimeError, match="IMSG_CHAT_LIMIT"):
            sync.fetch_chats_direct(source)
    finally:
        source.close()


def test_direct_chat_participant_byte_limit_fails_closed(monkeypatch):
    source = _direct_chat_source(
        [(1, "guid-1", "Example")],
        [(1, 1, "address-too-long")],
    )
    monkeypatch.setattr(sync, "_DIRECT_CHAT_PARTICIPANTS_MAX_BYTES", 8)

    try:
        with pytest.raises(RuntimeError, match="participant"):
            sync.fetch_chats_direct(source)
    finally:
        source.close()


def test_direct_handle_id_limit_fails_closed(monkeypatch):
    source = _direct_source(1)
    source.execute("UPDATE handle SET id=?", ("x" * 9,))
    source.commit()
    monkeypatch.setattr(sync, "_DIRECT_MESSAGE_METADATA_MAX_BYTES", 8)

    try:
        with pytest.raises(RuntimeError, match=r"handle id.*byte limit"):
            fetch_handles_direct(source)
    finally:
        source.close()


def test_direct_handle_id_invalid_utf8_fails_closed():
    source = _direct_source(1)
    source.execute("UPDATE handle SET id=CAST(X'80' AS TEXT)")
    source.commit()

    try:
        with pytest.raises(RuntimeError, match=r"handle id.*valid UTF-8"):
            fetch_handles_direct(source)
    finally:
        source.close()


@pytest.mark.parametrize(
    ("update_sql", "field"),
    [
        ("UPDATE message SET guid=?", "message guid"),
        ("UPDATE message SET service=?", "message service"),
        (
            "UPDATE message SET associated_message_guid=?",
            "associated message guid",
        ),
        (
            "UPDATE message SET expressive_send_style_id=?",
            "expressive send style id",
        ),
        ("UPDATE handle SET id=?", "sender handle id"),
    ],
)
def test_direct_message_metadata_limit_fails_closed(monkeypatch, update_sql, field):
    source = _direct_source(1)
    source.execute(update_sql, ("x" * 9,))
    source.commit()
    monkeypatch.setattr(sync, "_DIRECT_MESSAGE_METADATA_MAX_BYTES", 8)

    try:
        with pytest.raises(RuntimeError, match=rf"{field}.*byte limit"):
            fetch_messages_direct(source)
    finally:
        source.close()


@pytest.mark.parametrize(
    ("update_sql", "field"),
    [
        ("UPDATE message SET guid=CAST(X'80' AS TEXT)", "message guid"),
        ("UPDATE message SET service=CAST(X'80' AS TEXT)", "message service"),
        (
            "UPDATE message SET associated_message_guid=CAST(X'80' AS TEXT)",
            "associated message guid",
        ),
        (
            "UPDATE message SET expressive_send_style_id=CAST(X'80' AS TEXT)",
            "expressive send style id",
        ),
        ("UPDATE handle SET id=CAST(X'80' AS TEXT)", "sender handle id"),
    ],
)
def test_direct_message_metadata_invalid_utf8_fails_closed(update_sql, field):
    source = _direct_source(1)
    source.execute(update_sql)
    source.commit()

    try:
        with pytest.raises(RuntimeError, match=rf"{field}.*valid UTF-8"):
            fetch_messages_direct(source)
    finally:
        source.close()


def test_direct_sync_streams_bodies_and_retains_only_coordinator_metadata(
    mirror,
    monkeypatch,
):
    source = _direct_source(5)
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    mirror.commit()
    monkeypatch.setattr(config, "CHAT_DB_READ_BATCH_SIZE", 2)

    try:
        messages = sync._sync_message_phase(
            mirror,
            source,
            full=False,
            since_rowid=0,
            since_edited=0,
            purge_cutoff=0.0,
            apply_source_deletions=False,
            allow_mass_delete=False,
        )
    finally:
        source.close()

    assert len(messages) == 5
    assert all("text" not in message for message in messages)
    assert [row["text"] for row in mirror.execute("SELECT text FROM messages ORDER BY rowid")] == [
        f"message {rowid}" for rowid in range(1, 6)
    ]
    state = {
        "last_rowid": 0,
        "last_edited_apple": 0,
        "last_message_unix": 0.0,
    }
    sync._update_sync_watermarks(state, messages)
    assert state["last_rowid"] == 5
    assert state["last_edited_apple"] == 5


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("purged_by_cutoff", [False, True])
def test_direct_sync_rejects_existing_rowid_with_different_guid(
    mirror,
    full,
    purged_by_cutoff,
):
    source = _direct_source(1)
    existing = _message(1, 100.0, "archived message")
    existing["guid"] = "archived-guid"
    db.upsert_messages(mirror, [existing])
    mirror.commit()
    purge_cutoff = config.apple_to_unix(1) + 1 if purged_by_cutoff else 0.0

    try:
        with pytest.raises(
            RuntimeError,
            match=(
                r"GUID changed for an existing ROWID.*"
                "review the source identity conflict recovery guidance"
            ),
        ):
            sync._sync_message_phase(
                mirror,
                source,
                full=full,
                since_rowid=0,
                since_edited=0,
                purge_cutoff=purge_cutoff,
                apply_source_deletions=False,
                allow_mass_delete=False,
            )
    finally:
        source.close()

    row = mirror.execute("SELECT guid,text FROM messages WHERE rowid=1").fetchone()
    assert tuple(row) == ("archived-guid", "archived message")
    assert not db.has_pending_chunk_rebuilds(mirror)


def test_full_direct_sync_retains_one_aggregate_descriptor(mirror, monkeypatch):
    source = _direct_source(0)
    message_count = 10_001
    batch_size = 113
    yielded_batches = 0
    prior_location_batch_sizes: list[int] = []
    db.upsert_chat(mirror, 1, "one", "One", "+15550000001")
    db.upsert_chat(mirror, 2, "two", "Two", "+15550000002")
    mirror.commit()

    def streamed_messages(*_args, **_kwargs):
        nonlocal yielded_batches
        for start in range(1, message_count + 1, batch_size):
            yielded_batches += 1
            batch = []
            for rowid in range(start, min(message_count + 1, start + batch_size)):
                message = _message(rowid, float(rowid), f"message {rowid}")
                message["chat_id"] = 1 + rowid % 2
                message["date_edited"] = rowid if rowid % 1_000 == 0 else None
                message["date_retracted"] = message_count + 100 if rowid == message_count else None
                batch.append(message)
            yield batch

    monkeypatch.setattr(sync, "_iter_messages_direct", streamed_messages)
    real_attach_prior = sync._attach_prior_message_locations

    def bounded_prior_locations(conn, messages):
        prior_location_batch_sizes.append(len(messages))
        real_attach_prior(conn, messages)

    monkeypatch.setattr(sync, "_attach_prior_message_locations", bounded_prior_locations)
    monkeypatch.setattr(
        sync,
        "_direct_sync_descriptor",
        lambda *_args, **_kwargs: pytest.fail("full sync must not create per-row descriptors"),
    )
    monkeypatch.setattr(
        sync,
        "reconcile_source_rows",
        lambda *_args, **_kwargs: {
            "missing_from_source": 0,
            "deleted": 0,
        },
    )

    try:
        descriptors = sync._sync_message_phase(
            mirror,
            source,
            full=True,
            since_rowid=0,
            since_edited=0,
            purge_cutoff=0.0,
            apply_source_deletions=False,
            allow_mass_delete=False,
        )
    finally:
        source.close()

    assert yielded_batches > 1
    assert prior_location_batch_sizes
    assert max(prior_location_batch_sizes) <= config.DELETE_BATCH_SIZE
    assert len(descriptors) == 1
    assert descriptors[0]["_watermark_only"] is True
    assert sync._synced_message_count(descriptors) == message_count
    state = {
        "last_rowid": 0,
        "last_edited_apple": 0,
        "last_message_unix": 0.0,
    }
    sync._update_sync_watermarks(state, descriptors)
    assert state == {
        "last_rowid": message_count,
        "last_edited_apple": message_count + 100,
        "last_message_unix": float(message_count),
    }
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == message_count
    assert sync._affected_chat_ids(mirror, descriptors, full=True) == [1, 2]


def test_direct_sync_fails_closed_on_oversized_attributed_body(monkeypatch):
    source = _direct_source(1)
    source.execute(
        "UPDATE message SET text=NULL,attributedBody=? WHERE ROWID=1",
        (b"x" * 9,),
    )
    source.commit()
    monkeypatch.setattr(config, "CHAT_DB_MAX_ATTRIBUTED_BODY_BYTES", 8)

    try:
        with pytest.raises(
            RuntimeError,
            match="attributed body exceeds configured byte limit",
        ):
            fetch_messages_direct(source)
    finally:
        source.close()


def test_direct_source_batches_obey_aggregate_byte_budget(monkeypatch):
    source = _direct_source(5)
    source.execute("UPDATE message SET text=NULL")
    source.commit()
    monkeypatch.setattr(sync, "_DIRECT_MESSAGE_BATCH_MAX_BYTES", 1_400)
    observed_batch_bytes: list[int] = []
    real_decode = sync._decode_direct_message_rows

    def tracked_decode(rows, attachments, **kwargs):
        observed_batch_bytes.append(sum(sync._direct_source_row_bytes(row) for row in rows))
        return real_decode(rows, attachments, **kwargs)

    monkeypatch.setattr(sync, "_decode_direct_message_rows", tracked_decode)

    try:
        messages = fetch_messages_direct(source)
    finally:
        source.close()

    assert len(messages) == 5
    assert len(observed_batch_bytes) == 5
    assert max(observed_batch_bytes) <= 1_400


def test_direct_source_rejects_single_row_over_aggregate_byte_budget():
    source = sqlite3.connect(":memory:")
    source.row_factory = sqlite3.Row
    cursor = source.execute(
        "SELECT zeroblob(?) AS attributedBody",
        (sync._DIRECT_MESSAGE_BATCH_MAX_BYTES + 1,),
    )

    try:
        with pytest.raises(RuntimeError, match="aggregate message batch byte limit"):
            list(sync._iter_bounded_direct_row_batches(cursor))
    finally:
        source.close()


def test_direct_source_text_is_truncated_at_read_boundary(monkeypatch):
    source = _direct_source(1)
    source.execute(
        "UPDATE message SET text=? WHERE ROWID=1",
        ("abcdefghijkl",),
    )
    source.commit()
    monkeypatch.setattr(config, "CHAT_DB_MAX_TEXT_CHARS", 8)

    try:
        messages = fetch_messages_direct(source)
    finally:
        source.close()

    assert messages[0]["text"] == (
        "abcdefgh\n[message truncated: source text exceeded configured character limit]"
    )


def test_direct_reaction_fetches_parent_outside_incremental_window():
    source = _direct_source(2)
    source.execute(
        """
        UPDATE message
        SET text=NULL,
            attributedBody=NULL,
            associated_message_guid='p:0/guid-1',
            associated_message_type=2000
        WHERE ROWID=2
        """
    )
    source.commit()

    try:
        messages = fetch_messages_direct(source, since_rowid=1)
    finally:
        source.close()

    assert len(messages) == 1
    assert messages[0]["text"] == ("+15551234567 reacted (loved) to: 'message 1'")


def test_out_of_order_direct_edit_is_reconciled_by_revision_overlap(mirror, monkeypatch):
    source = _direct_source(2)
    initial = fetch_messages_direct(source)
    initial[0]["date_edited"] = 1_000
    db.upsert_messages(mirror, initial)
    mirror.commit()
    source.execute("UPDATE message SET text='delayed edit',date_edited=900 WHERE ROWID=2")
    source.commit()
    monkeypatch.setattr(config, "IMSG_REVISION_OVERLAP_HOURS", 1)

    descriptors = sync._sync_message_phase(
        mirror,
        source,
        full=False,
        since_rowid=2,
        since_edited=sync._apple_revision_overlap_cutoff(1_000),
        purge_cutoff=0.0,
        apply_source_deletions=False,
        allow_mass_delete=False,
    )

    assert [descriptor["rowid"] for descriptor in descriptors] == [2]
    assert mirror.execute("SELECT text FROM messages WHERE rowid=2").fetchone()[0] == (
        "delayed edit"
    )


def test_revision_overlap_cutoff_preserves_apple_timestamp_units(monkeypatch):
    monkeypatch.setattr(config, "IMSG_REVISION_OVERLAP_HOURS", 1)

    assert sync._apple_revision_overlap_cutoff(10_000) == 6_400
    assert sync._apple_revision_overlap_cutoff(10_000_000_000_000) == (
        10_000_000_000_000 - 3_600_000_000_000
    )


@pytest.mark.parametrize(
    ("reaction_type", "expected_action"),
    [
        (2006, "reacted (🎉)"),
        (3006, "removed reaction (🎉)"),
    ],
)
def test_direct_custom_emoji_reaction_preserves_emoji(reaction_type, expected_action):
    source = _direct_source(2)
    source.execute(
        """
        UPDATE message
        SET text='Reacted 🎉 to "message 1"',
            attributedBody=NULL,
            associated_message_guid='p:0/guid-1',
            associated_message_type=?
        WHERE ROWID=2
        """,
        (reaction_type,),
    )
    source.commit()

    try:
        messages = fetch_messages_direct(source, since_rowid=1)
    finally:
        source.close()

    assert len(messages) == 1
    assert expected_action in messages[0]["text"]
    assert messages[0]["text"].endswith("to: 'message 1'")


@pytest.mark.parametrize("reaction_type", [3007, 3999])
def test_unknown_reserved_reactions_are_not_searchable_content(reaction_type):
    source = _direct_source(2)
    source.execute(
        """
        UPDATE message
        SET text='provider metadata',
            attributedBody=NULL,
            associated_message_guid='p:0/guid-1',
            associated_message_type=?
        WHERE ROWID=2
        """,
        (reaction_type,),
    )
    source.commit()

    try:
        messages = fetch_messages_direct(source, since_rowid=1)
    finally:
        source.close()

    assert messages == []


def test_full_sync_all_before_purge_cutoff_advances_source_watermarks(mirror):
    source = _direct_source(3)
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    mirror.commit()
    cutoff = config.apple_to_unix(3) + 1

    try:
        messages = sync._sync_message_phase(
            mirror,
            source,
            full=True,
            since_rowid=0,
            since_edited=0,
            purge_cutoff=cutoff,
            apply_source_deletions=False,
            allow_mass_delete=False,
        )
        state = {
            "last_rowid": 0,
            "last_edited_apple": 0,
            "last_message_unix": 0.0,
        }
        sync._update_sync_watermarks(state, messages)
        next_messages = sync._sync_message_phase(
            mirror,
            source,
            full=False,
            since_rowid=state["last_rowid"],
            since_edited=state["last_edited_apple"],
            purge_cutoff=cutoff,
            apply_source_deletions=False,
            allow_mass_delete=False,
        )
    finally:
        source.close()

    assert len(messages) == 1
    assert messages[0]["_watermark_only"] is True
    assert state == {
        "last_rowid": 3,
        "last_edited_apple": 3,
        "last_message_unix": config.apple_to_unix(3),
    }
    assert next_messages == []
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_delayed_old_dated_high_rowid_advances_without_reimport(mirror):
    source = _direct_source(1)
    source.execute("UPDATE message SET ROWID=101,date_edited=77,date_retracted=88 WHERE ROWID=1")
    source.execute("UPDATE chat_message_join SET message_id=101 WHERE message_id=1")
    source.commit()
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    mirror.commit()
    cutoff = config.apple_to_unix(1) + 1

    try:
        messages = sync._sync_message_phase(
            mirror,
            source,
            full=False,
            since_rowid=100,
            since_edited=76,
            purge_cutoff=cutoff,
            apply_source_deletions=False,
            allow_mass_delete=False,
        )
    finally:
        source.close()

    state = {
        "last_rowid": 100,
        "last_edited_apple": 76,
        "last_message_unix": cutoff + 500,
    }
    sync._update_sync_watermarks(state, messages)
    assert state["last_rowid"] == 101
    assert state["last_edited_apple"] == 88
    assert state["last_message_unix"] == cutoff + 500
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_attachment_without_mime_type_is_preserved_with_generic_marker():
    source = _direct_source(1)
    source.execute("UPDATE message SET text=NULL,attributedBody=NULL WHERE ROWID=1")
    source.execute("INSERT INTO attachment(ROWID,mime_type) VALUES(1,NULL)")
    source.execute("INSERT INTO message_attachment_join(message_id,attachment_id) VALUES(1,1)")
    source.commit()

    try:
        messages = fetch_messages_direct(source)
    finally:
        source.close()

    assert len(messages) == 1
    assert messages[0]["text"] == "[attachment]"
    assert messages[0]["attachment_types"] == "[]"


def test_direct_attachment_item_limit_fails_closed(monkeypatch):
    source = _direct_source(1)
    source.executemany(
        "INSERT INTO attachment(ROWID,mime_type) VALUES(?,?)",
        [(1, "image/jpeg"), (2, "video/mp4"), (3, "audio/mpeg")],
    )
    source.executemany(
        "INSERT INTO message_attachment_join(message_id,attachment_id) VALUES(1,?)",
        [(1,), (2,), (3,)],
    )
    source.commit()
    monkeypatch.setattr(sync, "_DIRECT_ATTACHMENT_MAX_ITEMS", 2)

    try:
        with pytest.raises(RuntimeError, match=r"attachment count.*item limit"):
            fetch_messages_direct(source)
    finally:
        source.close()


def test_direct_attachment_mime_limit_fails_closed(monkeypatch):
    source = _direct_source(1)
    source.execute("INSERT INTO attachment(ROWID,mime_type) VALUES(1,?)", ("x" * 9,))
    source.execute("INSERT INTO message_attachment_join(message_id,attachment_id) VALUES(1,1)")
    source.commit()
    monkeypatch.setattr(sync, "_DIRECT_ATTACHMENT_MIME_MAX_BYTES", 8)

    try:
        with pytest.raises(RuntimeError, match=r"MIME type.*byte limit"):
            fetch_messages_direct(source)
    finally:
        source.close()


def test_direct_attachment_total_mime_limit_fails_closed(monkeypatch):
    source = _direct_source(1)
    source.executemany(
        "INSERT INTO attachment(ROWID,mime_type) VALUES(?,?)",
        [(1, "abc"), (2, "def")],
    )
    source.executemany(
        "INSERT INTO message_attachment_join(message_id,attachment_id) VALUES(1,?)",
        [(1,), (2,)],
    )
    source.commit()
    monkeypatch.setattr(sync, "_DIRECT_ATTACHMENT_TYPES_MAX_BYTES", 6)

    try:
        with pytest.raises(RuntimeError, match=r"MIME types.*byte limit"):
            fetch_messages_direct(source)
    finally:
        source.close()


def test_direct_attachment_invalid_utf8_fails_closed():
    source = _direct_source(1)
    source.execute("INSERT INTO attachment(ROWID,mime_type) VALUES(1,CAST(X'80' AS TEXT))")
    source.execute("INSERT INTO message_attachment_join(message_id,attachment_id) VALUES(1,1)")
    source.commit()

    try:
        with pytest.raises(RuntimeError, match=r"MIME type.*valid UTF-8"):
            fetch_messages_direct(source)
    finally:
        source.close()


def _stored_chunk(
    chunk_id: str,
    chat_id: int,
    chunk_index: int,
    start: float,
    end: float,
) -> dict:
    return {
        "chunk_id": chunk_id,
        "chat_id": chat_id,
        "chunk_index": chunk_index,
        "start_date_unix": start,
        "end_date_unix": end,
        "participants": "",
        "document": chunk_id,
    }


def _store_regenerable_chunks(mirror, chunks: list[dict]) -> None:
    """Store synthetic chunks, each backed by a mirrored message at its start."""
    db.upsert_messages(
        mirror,
        [
            {**_message(index + 1, chunk["start_date_unix"], "x"), "chat_id": chunk["chat_id"]}
            for index, chunk in enumerate(chunks)
        ],
    )
    db.upsert_chunks(mirror, chunks)


def test_incremental_rebuild_starts_at_zero_before_first_chunk(mirror):
    _store_regenerable_chunks(
        mirror,
        [
            _stored_chunk("c0", 1, 0, 100.0, 110.0),
            _stored_chunk("c1", 1, 1, 200.0, 210.0),
        ],
    )

    since, start_index, replaced = sync._plan_chat_rebuild(mirror, 1, changed_at=50.0)

    assert (since, start_index) == (None, 0)
    assert replaced == {"c0", "c1"}


def test_chunk_builder_bounds_persisted_participant_metadata():
    chunks = build_chunks(
        [_message(1, 100.0, "hello")],
        1,
        "Example",
        "p" * 10_000,
        {},
    )

    assert len(chunks[0]["participants"]) == sync._CHUNK_PARTICIPANTS_MAX_CHARS
    assert chunks[0]["participants"].endswith("…")


def test_mirror_chunk_cursor_selects_only_bounded_builder_fields(mirror, monkeypatch):
    db.upsert_chat(mirror, 1, "one", "Example", "+15550000001")
    message = _message(1, 100.0, "x" * 100)
    message["sender_handle"] = "s" * 1_000
    db.upsert_messages(mirror, [message])
    monkeypatch.setattr(config, "CHAT_DB_MAX_TEXT_CHARS", 12)

    rows = list(sync._iter_cursor_dicts(sync._mirror_chunk_message_cursor(mirror, 1)))

    assert set(rows[0]) == {"rowid", "date_unix", "is_from_me", "sender_handle", "text"}
    assert rows[0]["text"] == "x" * 12
    assert len(rows[0]["sender_handle"]) == sync._MIRROR_SENDER_MAX_CHARS


def test_incremental_rebuild_uses_preceding_chunk_for_gap(mirror):
    _store_regenerable_chunks(
        mirror,
        [
            _stored_chunk("c0", 1, 0, 10.0, 20.0),
            _stored_chunk("c1", 1, 1, 100.0, 110.0),
            _stored_chunk("c2", 1, 2, 200.0, 210.0),
        ],
    )

    since, start_index, replaced = sync._plan_chat_rebuild(mirror, 1, changed_at=150.0)

    assert (since, start_index) == (100.0, 1)
    assert replaced == {"c1", "c2"}
    # Planning never deletes: identical regenerated chunks stay untouched.
    assert mirror.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 3


def test_message_move_rebuilds_old_and_new_chat_chunks(mirror):
    db.upsert_chat(mirror, 1, "one", "One", "+15550000001")
    db.upsert_chat(mirror, 2, "two", "Two", "+15550000002")
    first = _message(1, 100.0, "move me")
    second = _message(2, 110.0, "stay")
    db.upsert_messages(mirror, [first, second])
    sync._rebuild_synced_chunks(mirror, [first, second], {}, full=True)
    mirror.commit()

    moved = _message(1, 200.0, "moved")
    moved["chat_id"] = 2
    sync._attach_prior_message_locations(mirror, [moved])
    db.upsert_messages(mirror, [moved])
    sync._rebuild_synced_chunks(mirror, [moved], {}, full=False)

    chat_one = "\n".join(
        row["document"] for row in mirror.execute("SELECT document FROM chunks WHERE chat_id=1")
    )
    chat_two = "\n".join(
        row["document"] for row in mirror.execute("SELECT document FROM chunks WHERE chat_id=2")
    )
    assert "move me" not in chat_one
    assert "stay" in chat_one
    assert "moved" in chat_two


def test_timestamp_move_rebuilds_from_prior_location(mirror):
    db.upsert_chat(mirror, 1, "one", "One", "+15550000001")
    first = _message(1, 100.0, "old wording")
    second = _message(2, 110.0, "stay")
    db.upsert_messages(mirror, [first, second])
    sync._rebuild_synced_chunks(mirror, [first, second], {}, full=True)
    mirror.commit()

    edited = _message(1, 10_000.0, "new wording")
    sync._attach_prior_message_locations(mirror, [edited])
    db.upsert_messages(mirror, [edited])
    sync._rebuild_synced_chunks(mirror, [edited], {}, full=False)

    documents = "\n".join(
        row["document"] for row in mirror.execute("SELECT document FROM chunks WHERE chat_id=1")
    )
    assert "old wording" not in documents
    assert documents.count("new wording") == 1
    assert "stay" in documents


def test_chat_metadata_change_rebuilds_chunks_without_new_messages(mirror):
    db.upsert_chat(mirror, 1, "one", "Old Name", "+15550000001")
    message = _message(1, 100.0, "hello")
    db.upsert_messages(mirror, [message])
    sync._rebuild_synced_chunks(mirror, [message], {}, full=True)
    mirror.commit()

    db.upsert_chat(mirror, 1, "one", "New Name", "+15550000002")
    sync._rebuild_synced_chunks(
        mirror,
        [],
        {},
        full=False,
        metadata_changed_chat_ids=[1],
    )

    document = mirror.execute("SELECT document FROM chunks WHERE chat_id=1").fetchone()["document"]
    assert "New Name" in document
    assert "+15550000002" in document
    assert "Old Name" not in document


def test_committed_chat_metadata_queue_survives_until_next_no_message_sync(
    mirror,
    monkeypatch,
):
    address = "+15550000001"
    db.upsert_chat(mirror, 1, "one", "Old Name", address)
    message = _message(1, 100.0, "hello")
    db.upsert_messages(mirror, [message])
    sync._rebuild_synced_chunks(mirror, [message], {}, full=True)
    mirror.commit()
    source = _direct_source(0)
    monkeypatch.setattr(
        sync,
        "fetch_chats_direct",
        lambda _source: [
            {
                "chat_id": 1,
                "guid": "one",
                "display_name": "New Name",
                "participants": address,
            }
        ],
    )

    sync._sync_chat_phase(mirror, source)
    mirror.commit()  # Simulate the durable metadata commit immediately before a crash.

    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]
    assert "Old Name" in mirror.execute("SELECT document FROM chunks").fetchone()["document"]

    events: list[str] = []
    real_rebuild = sync._rebuild_synced_chunks

    def rebuild(*args, **kwargs):
        events.append("rebuild")
        assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]
        return real_rebuild(*args, **kwargs)

    def after_rebuild(stage):
        def check(*_args, **_kwargs):
            events.append(stage)
            assert not db.has_pending_chunk_rebuilds(mirror)
            assert (
                "New Name" in mirror.execute("SELECT document FROM chunks").fetchone()["document"]
            )
            return 0 if stage == "embed" else None

        return check

    _stub_sync_phases(
        monkeypatch,
        source,
        state={"last_rowid": 1, "last_edited_apple": 0, "last_message_unix": 100.0},
        rebuild=rebuild,
    )
    monkeypatch.setattr(sync, "_reset_semantic_index_if_blocked", after_rebuild("reset"))
    monkeypatch.setattr(sync, "embed_and_upsert", after_rebuild("embed"))

    sync.sync()

    assert events == ["rebuild", "reset", "embed"]
    assert not db.has_pending_chunk_rebuilds(mirror)


def test_contact_rename_rebuilds_affected_chat_chunks(mirror, monkeypatch):
    address = "+15550000001"
    db.upsert_contact(mirror, address, "Alice", 1)
    db.upsert_chat(mirror, 1, "one", "", address)
    message = _message(1, 100.0, "hello")
    message["sender_handle"] = address
    db.upsert_messages(mirror, [message])
    sync._rebuild_synced_chunks(
        mirror,
        [message],
        {address: "Alice"},
        full=True,
    )
    mirror.commit()

    def rename(conn, *, changed_addresses=None, **_kwargs):
        conn.execute(
            "UPDATE contacts SET display_name='Alicia' WHERE address=?",
            (address,),
        )
        conn.commit()
        if changed_addresses is not None:
            changed_addresses.add(address)
        return 1

    monkeypatch.setattr(sync.db, "refresh_contact_names", rename)
    updated, affected = sync._refresh_contact_names_with_affected_chats(mirror, addressbook=None)
    assert (updated, affected) == (1, [1])

    sync._rebuild_synced_chunks(
        mirror,
        [],
        sync.build_address_book_from_mirror(mirror),
        full=False,
        metadata_changed_chat_ids=affected,
    )

    document = mirror.execute("SELECT document FROM chunks WHERE chat_id=1").fetchone()["document"]
    assert "Alicia" in document
    assert "Alice" not in document


def test_standalone_refresh_names_drains_persisted_contact_queue(mirror, monkeypatch):
    address = "+15550000001"
    normalized = db.normalize_phone(address)
    db.upsert_contact(mirror, address, "Alice", 1)
    db.upsert_chat(mirror, 1, "one", "", address)
    message = _message(1, 100.0, "hello")
    message["sender_handle"] = address
    db.upsert_messages(mirror, [message])
    sync._rebuild_synced_chunks(mirror, [message], {address: "Alice"}, full=True)
    mirror.commit()

    assert refresh_with(mirror, monkeypatch, apple={normalized: "Alicia"}) == 1
    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]
    assert "Alice" in mirror.execute("SELECT document FROM chunks").fetchone()["document"]

    monkeypatch.setattr(
        sync,
        "_refresh_contact_names_with_affected_chats",
        lambda _mirror, **_kwargs: (0, []),
    )

    def no_pending_before_semantic(*_args, **_kwargs):
        assert not db.has_pending_chunk_rebuilds(mirror)
        return 0

    monkeypatch.setattr(sync, "_reset_semantic_index_if_blocked", no_pending_before_semantic)
    monkeypatch.setattr(sync, "embed_and_upsert", no_pending_before_semantic)

    sync._run_cli(sync._parse_cli(["--refresh-names"]))

    assert not db.has_pending_chunk_rebuilds(mirror)
    document = mirror.execute("SELECT document FROM chunks WHERE chat_id=1").fetchone()["document"]
    assert "Alicia" in document
    assert "Alice" not in document


def test_semantic_work_is_blocked_while_chunk_rebuilds_are_queued(mirror):
    db.queue_chunk_rebuilds(mirror, [1], reason="chat_metadata")
    mirror.commit()

    with pytest.raises(RuntimeError, match=r"reset semantic index.*rebuilds are pending"):
        sync._reset_semantic_index(mirror, operation="test")
    with pytest.raises(RuntimeError, match=r"embed chunks.*rebuilds are pending"):
        sync.embed_and_upsert(mirror)


def test_full_chunk_rebuild_preserves_only_unchanged_embedding_state(
    mirror,
    monkeypatch,
):
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", False)
    db.upsert_chat(mirror, 1, "one", "Example", "+15550000001")
    message = _message(1, 100.0, "unchanged")
    db.upsert_messages(mirror, [message])
    sync._rebuild_synced_chunks(mirror, [message], {}, full=True)
    original_id = mirror.execute("SELECT chunk_id FROM chunks").fetchone()["chunk_id"]
    db.mark_chunks_embedded(mirror, [original_id])

    sync._rebuild_synced_chunks(mirror, [message], {}, full=True)

    unchanged = mirror.execute("SELECT chunk_id,embedded FROM chunks").fetchone()
    assert unchanged["chunk_id"] == original_id
    assert unchanged["embedded"] == 1

    edited = dict(message, text="changed")
    db.upsert_messages(mirror, [edited])
    sync._rebuild_synced_chunks(mirror, [edited], {}, full=True)

    changed = mirror.execute("SELECT chunk_id,embedded FROM chunks").fetchone()
    assert changed["chunk_id"] != original_id
    assert changed["embedded"] == 0


def test_affected_chat_rebuild_streams_large_message_history(
    mirror,
    monkeypatch,
):
    message_count = 1_001
    db.upsert_chat(mirror, 1, "one", "Example", "+15550000001")
    db.upsert_messages(
        mirror,
        [
            _message(rowid, float(rowid), f"message {rowid}")
            for rowid in range(1, message_count + 1)
        ],
    )
    mirror.commit()
    monkeypatch.setattr(config, "CHAT_DB_READ_BATCH_SIZE", 13)
    monkeypatch.setattr(config, "CHUNK_MAX_MESSAGES", 17)
    monkeypatch.setattr(config, "CHUNK_MAX_HOURS", 1_000.0)
    monkeypatch.setattr(config, "CHUNK_GAP_MINUTES", 1_000.0)
    monkeypatch.setattr(config, "CHUNK_MAX_CHARS", 100_000)
    fetch_batch_sizes: list[int] = []

    def tracked_rows(cursor):
        while rows := cursor.fetchmany(config.CHAT_DB_READ_BATCH_SIZE):
            fetch_batch_sizes.append(len(rows))
            yield from (dict(row) for row in rows)

    monkeypatch.setattr(sync, "_iter_cursor_dicts", tracked_rows)

    chunk_count = sync._rebuild_synced_chunks(
        mirror,
        [],
        {},
        full=True,
    )

    assert chunk_count == sync.ChunkRebuild(written=59, removed=0)
    assert fetch_batch_sizes
    assert max(fetch_batch_sizes) <= 13
    assert len(fetch_batch_sizes) > 1
    first = mirror.execute("SELECT document FROM chunks WHERE chunk_index=0").fetchone()["document"]
    last = mirror.execute(
        "SELECT document FROM chunks ORDER BY chunk_index DESC LIMIT 1"
    ).fetchone()["document"]
    assert "message 1" in first
    assert "message 1001" in last


def test_corrupt_sync_state_fails_safe(tmp_path, monkeypatch, capsys):
    state_path = tmp_path / "state.json"
    state_path.write_text("{partial", encoding="utf-8")
    monkeypatch.setattr(config, "STATE_FILE", state_path)
    assert sync.load_state()["last_rowid"] == 0
    assert "ignoring invalid sync state" in capsys.readouterr().err


@pytest.mark.parametrize(
    "state_json",
    [
        '{"last_rowid": Infinity}',
        '{"last_message_unix": NaN}',
        '{"last_edited_apple": -Infinity}',
    ],
)
def test_non_finite_sync_state_restarts_from_defaults(tmp_path, monkeypatch, capsys, state_json):
    state_path = tmp_path / "state.json"
    state_path.write_text(state_json, encoding="utf-8")
    state_path.chmod(0o600)
    monkeypatch.setattr(config, "STATE_FILE", state_path)

    state = sync.load_state()

    assert state == sync._DEFAULT_SYNC_STATE
    assert "ignoring invalid sync state" in capsys.readouterr().err


def test_unsafe_sync_state_fails_closed(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.symlink_to(tmp_path / "missing-target.json")
    monkeypatch.setattr(config, "STATE_FILE", state_path)

    with pytest.raises(RuntimeError, match="read safely"):
        sync.load_state()


@pytest.mark.parametrize(
    "raw_value",
    ["{", "true", "-1", "NaN", "Infinity", '"100"'],
)
def test_invalid_purge_cutoff_state_fails_closed(mirror, raw_value):
    mirror.execute(
        "INSERT INTO integration_state(key,value,updated_unix) VALUES(?,?,?)",
        ("purge_before_unix", raw_value, 1.0),
    )
    mirror.commit()

    with pytest.raises(RuntimeError, match="purge policy state is invalid"):
        sync._load_purge_cutoff(mirror)


def test_invalid_purge_cutoff_stops_before_source_read_or_upsert(
    mirror,
    monkeypatch,
):
    mirror.execute(
        "INSERT INTO integration_state(key,value,updated_unix) VALUES(?,?,?)",
        ("purge_before_unix", "NaN", 1.0),
    )
    mirror.commit()
    monkeypatch.setattr(config, "harden_umask", lambda: None)
    monkeypatch.setattr(sync.db, "get_conn", lambda: mirror)
    monkeypatch.setattr(
        sync,
        "_initial_sync_state",
        lambda *, full=False: {
            "last_rowid": 0,
            "last_edited_apple": 0,
            "last_message_unix": 0.0,
        },
    )
    monkeypatch.setattr(
        sync,
        "_open_message_source",
        lambda: pytest.fail("invalid retention state must stop before source access"),
    )
    monkeypatch.setattr(
        sync.db,
        "upsert_messages",
        lambda *_args, **_kwargs: pytest.fail(
            "invalid retention state must stop before mirror writes"
        ),
    )

    with pytest.raises(RuntimeError, match="purge policy state is invalid"):
        sync.sync()


def test_atomic_json_is_owner_only_and_complete(tmp_path):
    path = tmp_path / "private" / "state.json"
    config.atomic_write_json(path, {"ok": True})
    assert json.loads(path.read_text(encoding="utf-8")) == {"ok": True}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(path.parent.glob(".*.tmp"))


def test_private_path_hardening_refuses_symlinks_and_wrong_types(tmp_path):
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    directory_link = tmp_path / "directory-link"
    directory_link.symlink_to(target_dir, target_is_directory=True)
    with pytest.raises(RuntimeError, match="refusing symlink"):
        config.secure_dir(directory_link)

    directory_as_file = tmp_path / "not-a-file"
    directory_as_file.mkdir()
    with pytest.raises(RuntimeError, match="unexpected type"):
        config.secure_file(directory_as_file)


def test_private_path_hardening_refuses_wrong_owner(tmp_path, monkeypatch):
    private_file = tmp_path / "private"
    private_file.write_text("x")
    monkeypatch.setattr(config.os, "getuid", lambda: private_file.stat().st_uid + 1)
    with pytest.raises(RuntimeError, match="not owned"):
        config.secure_file(private_file)


def test_numeric_range_helpers_fall_back(monkeypatch):
    monkeypatch.setenv("TEST_LIMIT", "0")
    assert config._int_in_range("TEST_LIMIT", 7, minimum=1, maximum=10) == 7
    monkeypatch.setenv("TEST_LIMIT", "11")
    assert config._int_in_range("TEST_LIMIT", 7, minimum=1, maximum=10) == 7
    monkeypatch.setenv("TEST_LIMIT", "5")
    assert config._int_in_range("TEST_LIMIT", 7, minimum=1, maximum=10) == 5


def test_invalid_boolean_warns_and_uses_declared_default(monkeypatch, capsys):
    private_value = "private-gate-value"
    monkeypatch.setenv("TEST_GATE", private_value)
    assert config._parse_bool("TEST_GATE", "0") is False
    warning = capsys.readouterr().err
    assert "invalid boolean" in warning
    assert private_value not in warning
    assert config._parse_bool("TEST_GATE", "1") is True


def test_invalid_numeric_and_timezone_values_are_not_echoed(monkeypatch, capsys):
    private_value = "private-config-value"
    monkeypatch.setenv("TEST_NUMBER", private_value)

    assert config._parse_int("TEST_NUMBER", 7) == 7
    assert config._parse_float("TEST_NUMBER", 2.5) == 2.5
    assert config._load_timezone(private_value)[0] == "UTC"

    assert private_value not in capsys.readouterr().err


def test_user_name_does_not_fall_back_to_os_login(monkeypatch):
    monkeypatch.delenv("IMSG_USER_NAME", raising=False)
    monkeypatch.setenv("USER", "private-login")
    assert config._configured_user_name() == "the user"
    monkeypatch.setenv("IMSG_USER_NAME", "Arlo")
    assert config._configured_user_name() == "Arlo"


def test_whitespace_secret_is_treated_as_unset(monkeypatch):
    monkeypatch.setenv("TEST_SECRET", "   ")
    assert config._optional_secret("TEST_SECRET") is None
    monkeypatch.setenv("TEST_SECRET", " value ")
    assert config._optional_secret("TEST_SECRET") == "value"


def test_relative_data_paths_are_project_relative():
    assert config._project_path("./private-data") == (config.ROOT_DIR / "private-data")


def test_blank_path_values_use_safe_defaults(monkeypatch):
    monkeypatch.setenv("TEST_PATH", "   ")
    assert config._env_text("TEST_PATH", "/safe/default") == "/safe/default"


def test_invalid_timezone_falls_back_to_utc(capsys):
    name, timezone = config._load_timezone("Not/A-Real-Timezone")
    assert name == "UTC"
    assert timezone.key == "UTC"
    assert "using UTC" in capsys.readouterr().err


def test_purge_rebuilds_straddling_chunk_and_persists_policy(
    mirror, monkeypatch, existing_semantic_store
):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    before = _message(1, 100.0, "purge me")
    after = _message(2, 200.0, "keep me")
    db.upsert_messages(mirror, [before, after])
    old_chunks = build_chunks([before, after], 1, "Example", "+15551234567", {})
    db.upsert_chunks(mirror, old_chunks)
    mirror.execute(
        """
        INSERT INTO action_log(
            fingerprint,source_rowids,action_type,status,updated_unix,
            candidate_key,trigger_rowid,candidate_ordinal,payload_json
        ) VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (
            "candidate-1",
            "[1]",
            "reminder",
            "reserved",
            1.0,
            "candidate-1",
            1,
            0,
            '{"title":"purge me"}',
        ),
    )
    mirror.commit()

    class FakeTable:
        def __init__(self):
            self.filters: list[str] = []
            self.optimize_kwargs: dict[str, object] | None = None

        def delete(self, predicate: str) -> None:
            self.filters.append(predicate)

        def count_rows(self, predicate: str | None = None) -> int:
            return 0

        def optimize(self, **kwargs) -> None:
            health = json.loads(
                mirror.execute(
                    "SELECT value FROM integration_state WHERE key=?",
                    (config.SEMANTIC_INDEX_HEALTH_KEY,),
                ).fetchone()["value"]
            )
            assert health["status"] == "blocked"
            assert health["phase"] == "pending_compaction"
            self.optimize_kwargs = kwargs

    table = FakeTable()
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)
    msg_n, chunk_n, lance_n = sync.purge_before(150.0)

    assert (msg_n, chunk_n, lance_n) == (1, 1, 1)
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    document = mirror.execute("SELECT document FROM chunks").fetchone()[0]
    assert "keep me" in document
    assert "purge me" not in document
    cutoff = mirror.execute(
        "SELECT value FROM integration_state WHERE key='purge_before_unix'"
    ).fetchone()[0]
    action_row = mirror.execute(
        "SELECT payload_json,status FROM action_log WHERE trigger_rowid=1"
    ).fetchone()
    health = json.loads(
        mirror.execute(
            "SELECT value FROM integration_state WHERE key=?",
            (config.SEMANTIC_INDEX_HEALTH_KEY,),
        ).fetchone()["value"]
    )
    assert json.loads(cutoff) == 150.0
    assert action_row["payload_json"] is None
    assert action_row["status"] == "needs_review"
    assert mirror.execute("PRAGMA secure_delete").fetchone()[0] == 1
    assert table.filters
    assert table.optimize_kwargs == {
        "cleanup_older_than": sync.timedelta(0),
        "delete_unverified": True,
    }
    assert health["status"] == "ready"
    assert health["operation"] == "purge"
    assert health["compacted"] is True


@pytest.mark.parametrize("failure", ["unavailable", "partial"])
def test_purge_failure_blocks_semantic_search_state(
    mirror, monkeypatch, failure, existing_semantic_store
):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    before = _message(1, 100.0, "purge me")
    after = _message(2, 200.0, "keep me")
    db.upsert_messages(mirror, [before, after])
    db.upsert_chunks(
        mirror,
        build_chunks(
            [before, after],
            1,
            "Example",
            "+15551234567",
            {},
        ),
    )
    mirror.commit()

    if failure == "unavailable":
        monkeypatch.setattr(
            sync,
            "get_lance_table",
            lambda: (_ for _ in ()).throw(OSError("unavailable")),
        )
    else:

        class PartiallyDeletingTable:
            def delete(self, predicate: str) -> None:
                pass

            def count_rows(self, predicate: str | None = None) -> int:
                return 1

        monkeypatch.setattr(
            sync,
            "get_lance_table",
            PartiallyDeletingTable,
        )

    with pytest.raises(
        RuntimeError,
        match="semantic cleanup failed; semantic search remains blocked",
    ):
        sync.purge_before(150.0)

    # The privacy policy and local deletion commit, but callers cannot report
    # success and semantic retrieval remains gated until a verified reset.
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    health_row = mirror.execute(
        "SELECT value FROM integration_state WHERE key=?",
        (config.SEMANTIC_INDEX_HEALTH_KEY,),
    ).fetchone()
    health = json.loads(health_row["value"])
    assert health["status"] == "blocked"
    assert health["operation"] == "purge"


def test_purge_compaction_failure_keeps_semantic_search_blocked(
    mirror,
    monkeypatch,
    existing_semantic_store,
):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    before = _message(1, 100.0, "purge me")
    db.upsert_messages(mirror, [before])
    db.upsert_chunks(
        mirror,
        build_chunks(
            [before],
            1,
            "Example",
            "+15551234567",
            {},
        ),
    )
    mirror.commit()

    class FailingCompactionTable:
        def delete(self, predicate: str) -> None:
            pass

        def count_rows(self, predicate: str | None = None) -> int:
            return 0

        def optimize(self, **kwargs) -> None:
            raise OSError("private storage detail")

    monkeypatch.setattr(
        sync,
        "get_lance_table",
        FailingCompactionTable,
    )

    with pytest.raises(
        RuntimeError,
        match="semantic compaction failed; semantic search remains blocked",
    ):
        sync.purge_before(150.0)

    health = json.loads(
        mirror.execute(
            "SELECT value FROM integration_state WHERE key=?",
            (config.SEMANTIC_INDEX_HEALTH_KEY,),
        ).fetchone()["value"]
    )
    assert health["status"] == "blocked"
    assert health["operation"] == "purge_compaction"
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_purge_batches_more_chats_than_sqlite_variable_limit(
    mirror, monkeypatch, existing_semantic_store
):
    total = 1_100
    for chat_id in range(1, total + 1):
        db.upsert_chat(mirror, chat_id, f"chat-{chat_id}", "", f"user-{chat_id}@example.com")
        message = _message(chat_id, 100.0, "purge me")
        message["chat_id"] = chat_id
        db.upsert_messages(mirror, [message])
        db.upsert_chunks(
            mirror,
            [
                {
                    "chunk_id": f"chunk-{chat_id}",
                    "chat_id": chat_id,
                    "chunk_index": 0,
                    "start_date_unix": 100.0,
                    "end_date_unix": 100.0,
                    "participants": f"user-{chat_id}@example.com",
                    "document": "purge me",
                }
            ],
        )
    mirror.commit()

    rebuilt_chat_count = 0

    def consume_rebuild(_mirror, chat_ids):
        nonlocal rebuilt_chat_count
        rebuilt_chat_count = sum(1 for _ in chat_ids)
        return 0

    table = FakeLanceTable()
    monkeypatch.setattr(sync, "_rebuild_mirror_chunks_for_chats", consume_rebuild)
    monkeypatch.setattr(sync, "_compact_sqlite_after_purge", lambda _mirror: None)
    monkeypatch.setattr(sync, "get_lance_table", lambda: table)

    assert sync.purge_before(150.0) == (total, total, total)
    assert rebuilt_chat_count == total
    assert len(table.delete_predicates) > 1


def test_post_purge_sqlite_compaction_rejects_busy_checkpoint():
    statements: list[str] = []

    class Cursor:
        def fetchone(self):
            return (1, 10, 0)

    class BusyConnection:
        def execute(self, statement):
            statements.append(statement)
            return Cursor()

    with pytest.raises(RuntimeError, match="checkpoint remained busy"):
        sync._compact_sqlite_after_purge(BusyConnection())

    assert statements == ["PRAGMA wal_checkpoint(TRUNCATE)"]


def test_purge_compaction_cannot_mark_semantic_ready_with_pending_rebuild(
    mirror,
    monkeypatch,
):
    class Table:
        def optimize(self, **_kwargs):
            return None

    db.queue_chunk_rebuilds(mirror, [99], reason="message_mutation")
    mirror.commit()
    monkeypatch.setattr(sync, "get_lance_table", Table)

    sync._compact_lance_after_purge(mirror, 1, 1)

    health_row = mirror.execute(
        "SELECT value FROM integration_state WHERE key=?",
        (config.SEMANTIC_INDEX_HEALTH_KEY,),
    ).fetchone()
    health = json.loads(health_row["value"])
    assert health["status"] == "blocked"
    assert health["phase"] == "pending_chunk_rebuild"
    assert db.pending_chunk_rebuild_chat_ids(mirror) == [99]


def test_rebuild_local_index_drop_failure_is_blocking(mirror, monkeypatch, existing_semantic_store):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    message = _message(1, 100.0, "retained")
    db.upsert_messages(mirror, [message])
    mirror.commit()

    class FailingLanceDB:
        def drop_table(self, name, *, ignore_missing):
            assert name == "messages"
            assert ignore_missing is True
            raise OSError("cannot drop")

    monkeypatch.setattr(sync, "get_lance_db", FailingLanceDB)

    with pytest.raises(
        RuntimeError,
        match="semantic index reset failed; semantic search remains blocked",
    ):
        sync.rebuild_local_index()

    assert mirror.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    health_row = mirror.execute(
        "SELECT value FROM integration_state WHERE key=?",
        (config.SEMANTIC_INDEX_HEALTH_KEY,),
    ).fetchone()
    health = json.loads(health_row["value"])
    assert health["status"] == "blocked"
    assert health["operation"] == "local_rebuild"


def test_source_deletion_commits_rebuild_queue_that_blocks_semantic_reads(mirror):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    db.upsert_messages(
        mirror,
        [
            _message(1, 100.0, "missing from source"),
            _message(2, 200.0, "retained"),
        ],
    )
    mirror.commit()
    source = sqlite3.connect(":memory:")
    source.execute("CREATE TABLE message (date INTEGER)")
    source.execute("INSERT INTO message(ROWID,date) VALUES(2,0)")

    try:
        result = sync.reconcile_source_rows(
            source,
            mirror,
            apply_deletions=True,
            allow_mass_delete=True,
        )
    finally:
        source.close()

    assert result["deleted"] == 1
    # The rebuild queue committed with the deletion closes the read gate; no
    # separate health label is written.
    mirror.rollback()
    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]
    assert db.chunk_rebuild_deletion_floors(mirror) == {1: 100.0}
    assert search._semantic_index_health(mirror)[0] is True


def test_crashed_source_deletion_queue_rebuilds_before_semantic_work(
    mirror,
    monkeypatch,
):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    retained = _message(1, 100.0, "retained text")
    deleted = _message(2, 200.0, "private deleted text")
    db.upsert_messages(mirror, [retained, deleted])
    sync._rebuild_synced_chunks(mirror, [retained, deleted], {}, full=True)
    mirror.commit()
    source = sqlite3.connect(":memory:")
    source.row_factory = sqlite3.Row
    source.execute("CREATE TABLE message (date INTEGER)")
    source.execute("INSERT INTO message(ROWID,date) VALUES(1,0)")

    result = sync.reconcile_source_rows(
        source,
        mirror,
        apply_deletions=True,
        allow_mass_delete=True,
    )

    assert result["deleted"] == 1
    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]
    assert (
        "private deleted text"
        in mirror.execute("SELECT document FROM chunks").fetchone()["document"]
    )

    events: list[str] = []
    real_rebuild = sync._rebuild_synced_chunks

    def rebuild(*args, **kwargs):
        events.append("rebuild")
        assert db.pending_chunk_rebuild_chat_ids(mirror) == [1]
        return real_rebuild(*args, **kwargs)

    def assert_safe_semantic_stage(stage, result_value):
        def check(*_args, **_kwargs):
            events.append(stage)
            assert not db.has_pending_chunk_rebuilds(mirror)
            documents = [row["document"] for row in mirror.execute("SELECT document FROM chunks")]
            assert documents
            assert all("private deleted text" not in document for document in documents)
            return result_value

        return check

    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    _stub_sync_phases(
        monkeypatch,
        source,
        state={"last_rowid": 2, "last_edited_apple": 0, "last_message_unix": 200.0},
        rebuild=rebuild,
    )
    monkeypatch.setattr(
        sync,
        "_drain_pending_vector_deletions",
        assert_safe_semantic_stage("delete_semantic", None),
    )
    monkeypatch.setattr(
        sync,
        "_reset_semantic_index_if_blocked",
        assert_safe_semantic_stage("reset", None),
    )
    monkeypatch.setattr(
        sync,
        "embed_and_upsert",
        assert_safe_semantic_stage("embed", 0),
    )

    sync.sync()

    assert events == ["rebuild", "delete_semantic", "reset", "embed"]
    assert not db.has_pending_chunk_rebuilds(mirror)


def test_crashed_retraction_and_move_queue_prior_and_current_chats(
    mirror,
    monkeypatch,
):
    db.upsert_chat(mirror, 1, "one", "One", "+15550000001")
    db.upsert_chat(mirror, 2, "two", "Two", "+15550000002")
    original = _message(1, 100.0, "private retracted text")
    original["chat_id"] = 1
    db.upsert_messages(mirror, [original])
    sync._rebuild_synced_chunks(mirror, [original], {}, full=True)
    mirror.commit()
    source = _direct_source(1)
    source.execute("UPDATE message SET date_retracted=900 WHERE ROWID=1")
    source.execute("UPDATE chat_message_join SET chat_id=2 WHERE message_id=1")
    source.commit()

    descriptors = sync._sync_message_phase(
        mirror,
        source,
        full=False,
        since_rowid=1,
        since_edited=0,
        purge_cutoff=0.0,
        apply_source_deletions=False,
        allow_mass_delete=False,
    )

    assert descriptors[0]["_prior_chat_id"] == 1
    assert descriptors[0]["chat_id"] == 2
    assert db.pending_chunk_rebuild_chat_ids(mirror) == [1, 2]
    assert (
        mirror.execute("SELECT text FROM messages WHERE rowid=1").fetchone()["text"] == "[unsent]"
    )
    assert (
        "private retracted text"
        in mirror.execute("SELECT document FROM chunks WHERE chat_id=1").fetchone()["document"]
    )

    events: list[str] = []
    real_rebuild = sync._rebuild_synced_chunks

    def rebuild(*args, **kwargs):
        events.append("rebuild")
        assert db.pending_chunk_rebuild_chat_ids(mirror) == [1, 2]
        return real_rebuild(*args, **kwargs)

    def safe_semantic_stage(stage, result_value):
        def check(*_args, **_kwargs):
            events.append(stage)
            assert not db.has_pending_chunk_rebuilds(mirror)
            documents = [row["document"] for row in mirror.execute("SELECT document FROM chunks")]
            assert documents
            assert all("private retracted text" not in document for document in documents)
            return result_value

        return check

    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    _stub_sync_phases(
        monkeypatch,
        source,
        state={"last_rowid": 1, "last_edited_apple": 900, "last_message_unix": 100.0},
        rebuild=rebuild,
    )
    monkeypatch.setattr(
        sync,
        "_drain_pending_vector_deletions",
        safe_semantic_stage("delete_semantic", None),
    )
    monkeypatch.setattr(
        sync,
        "_reset_semantic_index_if_blocked",
        safe_semantic_stage("reset", None),
    )
    monkeypatch.setattr(
        sync,
        "embed_and_upsert",
        safe_semantic_stage("embed", 0),
    )

    sync.sync()

    assert events == ["rebuild", "delete_semantic", "reset", "embed"]
    assert not db.has_pending_chunk_rebuilds(mirror)


def test_source_reconciliation_uses_bounded_delete_batches(mirror, monkeypatch):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    db.upsert_messages(
        mirror,
        [_message(rowid, float(rowid), f"message {rowid}") for rowid in range(1, 8)],
    )
    mirror.commit()
    source = sqlite3.connect(":memory:")
    source.execute("CREATE TABLE message (date INTEGER)")
    source.executemany(
        "INSERT INTO message(ROWID,date) VALUES(?,0)",
        [(2,), (4,), (6,)],
    )
    monkeypatch.setattr(config, "DELETE_BATCH_SIZE", 2)
    original_delete = db.delete_messages
    delete_batch_sizes: list[int] = []

    def bounded_delete(conn, rowids):
        delete_batch_sizes.append(len(rowids))
        return original_delete(conn, rowids)

    monkeypatch.setattr(db, "delete_messages", bounded_delete)
    try:
        result = sync.reconcile_source_rows(
            source,
            mirror,
            apply_deletions=True,
            allow_mass_delete=True,
        )
    finally:
        source.close()

    assert result["source_rows"] == 3
    assert result["mirror_rows"] == 7
    assert result["missing_from_source"] == 4
    assert result["oldest_missing_unix"] == 1.0
    assert result["newest_missing_unix"] == 7.0
    assert result["deleted"] == 4
    assert delete_batch_sizes == [2, 2]
    assert [
        row["rowid"] for row in mirror.execute("SELECT rowid FROM messages ORDER BY rowid")
    ] == [2, 4, 6]
    assert (
        mirror.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master "
            "WHERE type='table' AND name='_sync_source_rowids'"
        ).fetchone()[0]
        == 0
    )


def test_source_reconciliation_rolls_back_incomplete_batch(mirror, monkeypatch):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    db.upsert_messages(
        mirror,
        [
            _message(1, 1.0, "one"),
            _message(2, 2.0, "two"),
        ],
    )
    mirror.commit()
    source = sqlite3.connect(":memory:")
    source.execute("CREATE TABLE message (date INTEGER)")
    original_delete = db.delete_messages

    def partial_delete(conn, rowids):
        return original_delete(conn, rowids[:1])

    monkeypatch.setattr(db, "delete_messages", partial_delete)
    try:
        with pytest.raises(
            RuntimeError,
            match="source reconciliation deletion was incomplete",
        ):
            sync.reconcile_source_rows(
                source,
                mirror,
                apply_deletions=True,
                allow_mass_delete=True,
            )
    finally:
        source.close()

    assert [
        row["rowid"] for row in mirror.execute("SELECT rowid FROM messages ORDER BY rowid")
    ] == [1, 2]


def test_lancedb_fts_uses_unified_index_api():
    pytest.importorskip("lancedb.index", reason="LanceDB has no macOS Intel wheel")

    class FakeTable:
        def __init__(self):
            self.call = None

        def create_index(self, field, **kwargs):
            self.call = (field, kwargs)

    table = FakeTable()
    sync._create_fts_index(table)
    assert table.call is not None
    field, kwargs = table.call
    assert field == "text"
    assert kwargs["replace"] is True
    assert kwargs["config"].stem is True


def test_embedding_input_is_utf8_safe_and_byte_bounded(monkeypatch):
    captured: dict[str, object] = {}

    class Embeddings:
        def create(self, **kwargs):
            captured.update(kwargs)

            class Item:
                index = 0
                embedding = [0.0] * config.VECTOR_DIM

            class Response:
                def __init__(self):
                    self.data = [Item()]

            return Response()

    class Client:
        embeddings = Embeddings()

        def with_options(self, **kwargs):
            captured["options"] = kwargs
            return self

    monkeypatch.setattr(
        sync.openai_client,
        "get_openai_client",
        Client,
    )
    text = ("a" * (config.EMBED_MAX_BYTES - 1)) + "😀"

    vectors = sync.openai_client.embed_texts([text], timeout_seconds=3.5)

    sent = captured["input"][0]
    assert isinstance(sent, str)
    assert len(sent.encode("utf-8")) <= config.EMBED_MAX_BYTES
    assert sent == "a" * (config.EMBED_MAX_BYTES - 1)
    assert len(vectors[0]) == config.VECTOR_DIM
    assert captured["options"] == {"timeout": 3.5, "max_retries": 0}


def _stub_embedding_response(monkeypatch, items):
    """Make the embeddings endpoint answer with ``(index, vector)`` items of dimension 2."""
    data = [SimpleNamespace(index=index, embedding=embedding) for index, embedding in items]
    embeddings = SimpleNamespace(create=lambda **_kwargs: SimpleNamespace(data=data))
    client = SimpleNamespace(embeddings=embeddings)
    monkeypatch.setattr(sync.openai_client, "get_openai_client", lambda: client)
    monkeypatch.setattr(config, "VECTOR_DIM", 2)


def test_embedding_response_is_reordered_by_validated_index(monkeypatch):
    _stub_embedding_response(monkeypatch, [(1, [2.0, 2.5]), (0, [1.0, 1.5])])

    assert sync.openai_client.embed_texts(["first", "second"]) == [
        [1.0, 1.5],
        [2.0, 2.5],
    ]


@pytest.mark.parametrize(
    ("items", "error"),
    [
        ([(0, [1.0, 2.0]), (0, [3.0, 4.0])], "invalid indexes"),
        ([(True, [1.0, 2.0]), (1, [3.0, 4.0])], "invalid indexes"),
        ([(0, [1.0, 2.0])], "1 vectors for 2 inputs"),
        ([(0, [1.0]), (1, [3.0, 4.0])], "unexpected vector dimension"),
        ([(0, [True, 2.0]), (1, [3.0, 4.0])], "invalid vector value"),
        ([(0, ["1", 2.0]), (1, [3.0, 4.0])], "invalid vector value"),
        ([(0, [float("nan"), 2.0]), (1, [3.0, 4.0])], "invalid vector value"),
        ([(0, [float("inf"), 2.0]), (1, [3.0, 4.0])], "invalid vector value"),
    ],
)
def test_embedding_response_rejects_malformed_provider_data(
    monkeypatch,
    items,
    error,
):
    _stub_embedding_response(monkeypatch, items)

    with pytest.raises(RuntimeError, match=error):
        sync.openai_client.embed_texts(["first", "second"])


def test_chunk_id_filter_rejects_oversized_internal_ids():
    assert sync._quote_chunk_id("a" * 128) == f"'{'a' * 128}'"
    assert sync._quote_chunk_id("a" * 129) is None


def test_stale_lance_cleanup_streams_ids_through_disk_backed_sqlite(mirror):
    valid_count = 1_205
    stale_count = 1_207
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    db.upsert_chunks(
        mirror,
        [
            {
                "chunk_id": f"valid_{index}",
                "chat_id": 1,
                "chunk_index": index,
                "start_date_unix": float(index),
                "end_date_unix": float(index),
                "participants": "",
                "document": f"chunk {index}",
            }
            for index in range(valid_count)
        ],
    )
    mirror.commit()

    class Query:
        def __init__(self, owner):
            self.owner = owner

        def select(self, columns):
            assert columns == ["chunk_id"]
            return self

        def to_batches(self, batch_size):
            self.owner.requested_batch_size = batch_size
            schema = pa.schema([("chunk_id", pa.string())])
            ordered = sorted(self.owner.ids)

            def batches():
                for start in range(0, len(ordered), batch_size):
                    yield pa.RecordBatch.from_arrays(
                        [pa.array(ordered[start : start + batch_size])],
                        schema=schema,
                    )

            return pa.RecordBatchReader.from_batches(schema, batches())

    class FakeTable:
        def __init__(self):
            self.ids = {
                *(f"valid_{index}" for index in range(valid_count)),
                *(f"stale_{index}" for index in range(stale_count)),
            }
            self.requested_batch_size = None
            self.delete_batch_sizes: list[int] = []

        def search(self):
            return Query(self)

        @staticmethod
        def _ids_in(predicate):
            return set(sync.re.findall(r"'([0-9A-Za-z_-]+)'", predicate))

        def delete(self, predicate):
            targets = self._ids_in(predicate)
            self.delete_batch_sizes.append(len(targets))
            self.ids.difference_update(targets)

        def count_rows(self, predicate=None):
            if predicate is None:
                return len(self.ids)
            return len(self.ids & self._ids_in(predicate))

    table = FakeTable()

    assert sync._cleanup_lance_stale(mirror, table) == stale_count
    assert table.ids == {f"valid_{index}" for index in range(valid_count)}
    assert table.requested_batch_size == config.DELETE_BATCH_SIZE
    assert max(table.delete_batch_sizes) <= config.DELETE_BATCH_SIZE
    assert not list(config.DATA_DIR.glob(".lance-cleanup-*.sqlite"))


def test_lance_reconcile_requeues_embedded_chunks_missing_from_lance(
    mirror,
    monkeypatch,
):
    chunk_ids = ["present_0", *(f"missing_{index}" for index in range(5))]
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    db.upsert_chunks(
        mirror,
        [
            {
                "chunk_id": chunk_id,
                "chat_id": 1,
                "chunk_index": index,
                "start_date_unix": float(index),
                "end_date_unix": float(index),
                "participants": "",
                "document": chunk_id,
            }
            for index, chunk_id in enumerate(chunk_ids)
        ],
    )
    db.mark_chunks_embedded(mirror, chunk_ids)
    mirror.commit()
    monkeypatch.setattr(config, "DELETE_BATCH_SIZE", 2)
    repair_updates: list[str] = []

    def trace(statement):
        if statement.startswith("UPDATE chunks SET embedded=0"):
            repair_updates.append(statement)

    mirror.set_trace_callback(trace)

    class Query:
        def select(self, columns):
            assert columns == ["chunk_id"]
            return self

        def to_batches(self, batch_size):
            assert batch_size == 2
            schema = pa.schema([("chunk_id", pa.string())])
            batch = pa.RecordBatch.from_arrays(
                [pa.array(["present_0"])],
                schema=schema,
            )
            return pa.RecordBatchReader.from_batches(schema, [batch])

    class FakeTable:
        def search(self):
            return Query()

        def delete(self, _predicate):
            pytest.fail("no stale Lance row should be deleted")

    try:
        assert sync._cleanup_lance_stale(mirror, FakeTable()) == 0
    finally:
        mirror.set_trace_callback(None)

    embedded = {
        row["chunk_id"]: row["embedded"]
        for row in mirror.execute("SELECT chunk_id,embedded FROM chunks ORDER BY chunk_id")
    }
    assert embedded["present_0"] == 1
    assert all(embedded[f"missing_{index}"] == 0 for index in range(5))
    assert len(repair_updates) == 3
    cleanup = json.loads(
        mirror.execute("SELECT value FROM integration_state WHERE key='lance_cleanup'").fetchone()[
            "value"
        ]
    )
    assert cleanup == {
        "status": "ok",
        "stale": 0,
        "deleted": 0,
        "missing_from_lance": 5,
        "reset_for_embedding": 5,
    }
    health = json.loads(
        mirror.execute(
            "SELECT value FROM integration_state WHERE key=?",
            (config.SEMANTIC_INDEX_HEALTH_KEY,),
        ).fetchone()["value"]
    )
    assert health["status"] == "ready"
    assert health["operation"] == "lance_reconcile"
    assert health["missing_from_lance"] == 5
    assert health["reset_for_embedding"] == 5
    assert not list(config.DATA_DIR.glob(".lance-cleanup-*.sqlite"))


@pytest.mark.parametrize(
    (
        "request_cap",
        "expire_runtime",
        "expected_total",
        "expected_batch_sizes",
        "expected_limits",
        "expected_pending",
    ),
    [
        (20, False, 5, [2, 2, 1], [2, 2, 2, 2], 0),
        (1, False, 2, [2], [2, 2], 3),
        (20, True, 0, [], [2], 5),
    ],
)
def test_embedding_queue_is_bounded_and_resumable(
    mirror,
    monkeypatch,
    capsys,
    request_cap,
    expire_runtime,
    expected_total,
    expected_batch_sizes,
    expected_limits,
    expected_pending,
):
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    for index in range(5):
        db.upsert_chunks(
            mirror,
            [
                {
                    "chunk_id": f"1_{index}",
                    "chat_id": 1,
                    "chunk_index": index,
                    "start_date_unix": float(index + 1),
                    "end_date_unix": float(index + 1),
                    "participants": "+15551234567",
                    "document": f"chunk {index}",
                }
            ],
        )
    mirror.commit()

    batch_sizes: list[int] = []

    class Merge:
        def when_matched_update_all(self):
            return self

        def when_not_matched_insert_all(self):
            return self

        def execute(self, records):
            batch_sizes.append(len(records))

    class Index:
        index_type = "FTS"

    class FakeTable:
        def count_rows(self):
            return 0

        def merge_insert(self, field):
            assert field == "chunk_id"
            return Merge()

        def list_indices(self):
            return [Index()]

    original_get = db.get_unembedded_chunks
    limits: list[int] = []

    def bounded_get(conn, limit=0):
        limits.append(limit)
        rows = original_get(conn, limit=limit)
        assert len(rows) <= config.EMBED_BATCH
        return rows

    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(config, "OPENAI_API_KEY", "configured")
    monkeypatch.setattr(config, "EMBED_BATCH", 2)
    monkeypatch.setattr(config, "EMBED_MAX_REQUESTS_PER_RUN", request_cap)
    monkeypatch.setattr(sync, "get_lance_table", FakeTable)
    monkeypatch.setattr(sync, "_cleanup_lance_stale", lambda conn, table: 0)
    monkeypatch.setattr(sync, "_embedding_disclosure_if_needed", lambda: None)
    monkeypatch.setattr(
        sync.openai_client,
        "embed_texts",
        lambda texts, **_kwargs: [[0.0] * config.VECTOR_DIM for _ in texts],
    )
    monkeypatch.setattr(sync.db, "get_unembedded_chunks", bounded_get)
    if expire_runtime:
        monotonic_values = iter((0.0, config.EMBED_MAX_RUNTIME_SECONDS + 1.0))
        monkeypatch.setattr(sync.time, "monotonic", lambda: next(monotonic_values))

    assert sync.embed_and_upsert(mirror) == expected_total
    assert limits == expected_limits
    assert batch_sizes == expected_batch_sizes
    assert len(original_get(mirror, limit=10)) == expected_pending
    output = capsys.readouterr().out
    if request_cap == 1:
        assert "request cap reached" in output
    if expire_runtime:
        assert "runtime budget reached" in output


@pytest.mark.parametrize(
    "prior_fingerprint",
    [
        None,
        "{malformed",
        json.dumps({"model": "different-model", "dimensions": config.VECTOR_DIM}),
    ],
)
def test_embed_refuses_to_bless_nonempty_index_without_exact_fingerprint(
    mirror,
    monkeypatch,
    prior_fingerprint,
):
    class NonemptyTable:
        def count_rows(self):
            return 1

    if prior_fingerprint is not None:
        mirror.execute(
            "INSERT INTO integration_state(key,value,updated_unix) VALUES(?,?,?)",
            (config.EMBEDDING_FINGERPRINT_KEY, prior_fingerprint, 1.0),
        )
        mirror.commit()
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(sync, "get_lance_table", NonemptyTable)

    with pytest.raises(RuntimeError, match="missing or changed"):
        sync.embed_and_upsert(mirror)

    persisted = mirror.execute(
        "SELECT value FROM integration_state WHERE key=?",
        (config.EMBEDDING_FINGERPRINT_KEY,),
    ).fetchone()
    assert persisted is None or persisted["value"] == prior_fingerprint


def test_sync_coordinator_runs_completion_phases_and_closes_source(mirror, monkeypatch):
    events: list[str] = []
    captured: dict[str, object] = {}

    class FakeSource:
        closed = False

        def close(self):
            self.closed = True
            events.append("close")

    source = FakeSource()
    state = {
        "last_rowid": 0,
        "last_edited_apple": 0,
        "last_message_unix": 0.0,
    }
    messages = [_message(1, 100.0, "hello")]

    monkeypatch.setattr(config, "harden_umask", lambda: None)
    monkeypatch.setattr(sync.db, "get_conn", lambda: mirror)
    monkeypatch.setattr(
        sync,
        "_initial_sync_state",
        lambda full: state,
    )
    monkeypatch.setattr(
        sync,
        "_load_purge_cutoff",
        lambda conn: events.append("purge") or 25.0,
    )

    monkeypatch.setattr(
        sync,
        "_load_sync_address_book",
        lambda conn: events.append("address-book") or {"sender": "Sender"},
    )
    monkeypatch.setattr(
        sync,
        "_open_message_source",
        lambda: events.append("source") or source,
    )

    def fake_contacts(conn, address_book, source_conn, *, full):
        events.append("contacts")
        assert conn is mirror
        assert source_conn is source
        assert full is True
        return address_book, []

    def fake_chats(conn, source_conn):
        events.append("chats")
        assert conn is mirror
        assert source_conn is source
        return [{"chat_id": 1}]

    def fake_messages(conn, source_conn, **kwargs):
        events.append("messages")
        assert conn is mirror
        assert source_conn is source
        captured["message_args"] = kwargs
        return messages

    monkeypatch.setattr(sync, "_sync_contact_phase", fake_contacts)
    monkeypatch.setattr(sync, "_sync_chat_phase", fake_chats)
    monkeypatch.setattr(sync, "_sync_message_phase", fake_messages)
    monkeypatch.setattr(
        sync.db,
        "rebuild_fts",
        lambda conn: events.append("fts"),
    )
    monkeypatch.setattr(
        sync,
        "_update_sync_watermarks",
        lambda current_state, rows: events.append("watermarks"),
    )
    monkeypatch.setattr(
        sync,
        "_rebuild_synced_chunks",
        lambda conn, rows, address_book, **kwargs: (
            events.append("chunks") or sync.ChunkRebuild(2, 0)
        ),
    )
    monkeypatch.setattr(
        sync,
        "save_state",
        lambda current_state: events.append("save"),
    )

    def fake_embed(conn, *, force_fts_rebuild):
        events.append("embed")
        captured["force_fts_rebuild"] = force_fts_rebuild
        return 3

    monkeypatch.setattr(sync, "embed_and_upsert", fake_embed)
    monkeypatch.setattr(
        sync,
        "_checkpoint_after_large_sync",
        lambda conn, count: events.append("checkpoint"),
    )

    def fake_record(conn, *, full, source_conn):
        events.append("success")
        captured["success_args"] = (full, source_conn)

    monkeypatch.setattr(sync, "_record_sync_success", fake_record)

    sync.sync(
        full=True,
        rebuild_fts=True,
        apply_source_deletions=True,
        allow_mass_delete=True,
    )

    assert events == [
        "purge",
        "address-book",
        "source",
        "chats",
        "messages",
        "contacts",
        "fts",
        "watermarks",
        "chunks",
        "save",
        "embed",
        "checkpoint",
        "success",
        "close",
    ]
    assert captured["message_args"] == {
        "full": True,
        "since_rowid": 0,
        "since_edited": 0,
        "purge_cutoff": 25.0,
        "apply_source_deletions": True,
        "allow_mass_delete": True,
        "revision_scan_from_rowid": 0,
    }
    assert captured["force_fts_rebuild"] is True
    assert captured["success_args"] == (True, source)
    assert source.closed is True


def test_sync_coordinator_no_messages_skips_chunk_rebuild_and_closes_source(mirror, monkeypatch):
    events: list[str] = []

    class FakeSource:
        closed = False

        def close(self):
            self.closed = True
            events.append("close")

    source = FakeSource()

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected phase")

    monkeypatch.setattr(config, "harden_umask", lambda: None)
    monkeypatch.setattr(sync.db, "get_conn", lambda: mirror)
    monkeypatch.setattr(
        sync,
        "_initial_sync_state",
        lambda full: {
            "last_rowid": 8,
            "last_edited_apple": 0,
            "last_message_unix": 100.0,
            "last_revision_sweep_unix": sync.time.time(),
        },
    )
    monkeypatch.setattr(sync, "_load_purge_cutoff", lambda conn: 0.0)
    monkeypatch.setattr(sync, "_load_sync_address_book", lambda conn: {})
    monkeypatch.setattr(sync, "_open_message_source", lambda: source)
    monkeypatch.setattr(
        sync,
        "_sync_contact_phase",
        lambda conn, address_book, source_conn, **_kwargs: (address_book, []),
    )
    monkeypatch.setattr(
        sync,
        "_sync_chat_phase",
        lambda conn, source_conn: [],
    )
    monkeypatch.setattr(
        sync,
        "_sync_message_phase",
        lambda conn, source_conn, **kwargs: [],
    )
    monkeypatch.setattr(sync.db, "rebuild_fts", forbidden)
    monkeypatch.setattr(sync, "_update_sync_watermarks", forbidden)
    monkeypatch.setattr(sync, "_rebuild_synced_chunks", forbidden)
    monkeypatch.setattr(sync, "save_state", forbidden)
    monkeypatch.setattr(sync, "_checkpoint_after_large_sync", forbidden)

    def fake_embed(conn, *, force_fts_rebuild):
        events.append(f"embed:{force_fts_rebuild}")
        return 1

    monkeypatch.setattr(sync, "embed_and_upsert", fake_embed)
    monkeypatch.setattr(
        sync,
        "_record_sync_success",
        lambda conn, *, full, source_conn: events.append(f"success:{full}:{source_conn is source}"),
    )

    sync.sync(rebuild_fts=True)

    assert events == ["embed:True", "success:False:True", "close"]
    assert source.closed is True


def test_cli_rejects_destructive_flags_without_required_context():
    with pytest.raises(SystemExit):
        sync._parse_cli(["--apply-source-deletions"])
    with pytest.raises(SystemExit):
        sync._parse_cli(["--allow-mass-delete", "--full"])


def test_entrypoint_sanitizes_operational_exception(monkeypatch, capsys):
    monkeypatch.setattr(
        sync,
        "main",
        lambda: (_ for _ in ()).throw(RuntimeError("secret upstream payload")),
    )
    assert sync._entrypoint() == 1
    stderr = capsys.readouterr().err
    assert "RuntimeError" in stderr
    assert "secret upstream payload" not in stderr


@pytest.mark.parametrize(
    ("error", "code", "hint"),
    [
        (
            sync.SourceUnavailableError("private source path"),
            "source_unavailable",
            "Full Disk Access",
        ),
        (
            sync.SourceIdentityConflictError("private message identity"),
            "source_identity_conflict",
            "README",
        ),
    ],
)
def test_entrypoint_reports_stable_safe_source_errors(
    monkeypatch,
    capsys,
    error,
    code,
    hint,
):
    monkeypatch.setattr(
        sync,
        "main",
        lambda: (_ for _ in ()).throw(error),
    )

    assert sync._entrypoint() == 1
    stderr = capsys.readouterr().err
    assert f"ERROR [{code}]" in stderr
    assert hint in stderr
    assert str(error) not in stderr
