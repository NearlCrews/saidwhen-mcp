"""``db.upsert_messages`` / ``db.upsert_chunks`` — batched executemany."""

import os
import re
import sqlite3
import stat

import pytest

from saidwhen import config
from saidwhen.store import contacts, db, message_types
from tests._helpers import mirror_message
from tests._provider_contacts import nth_address


def test_contact_migration_clears_synthetic_legacy_handle_ids():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE contacts (
            handle_id INTEGER PRIMARY KEY,
            address TEXT UNIQUE,
            display_name TEXT
        );
        CREATE INDEX idx_contact_name ON contacts(display_name);
        INSERT INTO contacts(handle_id,address,display_name)
        VALUES(NULL,'first@example.com','First');
        INSERT INTO contacts(handle_id,address,display_name)
        VALUES(NULL,'second@example.com','Second');
        """
    )
    assert [
        row["handle_id"] for row in conn.execute("SELECT handle_id FROM contacts ORDER BY address")
    ] == [1, 2]

    db._migrate_v8_address_keyed_contacts(conn)

    columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(contacts)")}
    assert columns["address"]["pk"] == 1
    assert [
        row["handle_id"] for row in conn.execute("SELECT handle_id FROM contacts ORDER BY address")
    ] == [None, None]


def test_migrations_refuse_newer_unknown_schema():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA user_version=999")

    with pytest.raises(db.MirrorSchemaTooNewError, match="newer than this checkout"):
        db._run_migrations(conn)


def test_v12_migration_seeds_message_and_chunk_chat_mismatches():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE messages (rowid INTEGER PRIMARY KEY, chat_id INTEGER);
        CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY, chat_id INTEGER);
        INSERT INTO messages(rowid,chat_id) VALUES(1,10);
        INSERT INTO chunks(chunk_id,chat_id) VALUES('stale',20);
        """
    )

    db._migrate_v12_chunk_rebuild_queue(conn)
    first = [
        (row["chat_id"], row["reason"], row["queued_unix"])
        for row in conn.execute(
            "SELECT chat_id,reason,queued_unix FROM chunk_rebuild_queue ORDER BY chat_id"
        )
    ]
    db._migrate_v12_chunk_rebuild_queue(conn)
    second = [
        (row["chat_id"], row["reason"], row["queued_unix"])
        for row in conn.execute(
            "SELECT chat_id,reason,queued_unix FROM chunk_rebuild_queue ORDER BY chat_id"
        )
    ]

    assert [row[:2] for row in first] == [
        (10, "schema_upgrade"),
        (20, "schema_upgrade"),
    ]
    assert second == first


_MINIMAL_ACTION_LOG = """
    CREATE TABLE action_log (
        fingerprint TEXT PRIMARY KEY,
        source_rowids TEXT,
        action_type TEXT,
        status TEXT,
        external_id TEXT,
        updated_unix REAL,
        candidate_key TEXT,
        trigger_rowid INTEGER,
        candidate_ordinal INTEGER NOT NULL DEFAULT 0,
        payload_json TEXT
    )
"""

_V15_INDEX_TABLES = """
    CREATE TABLE messages (
        rowid INTEGER PRIMARY KEY,
        chat_id INTEGER,
        date_unix REAL,
        is_from_me INTEGER,
        associated_message_guid TEXT,
        associated_message_type INTEGER
    );
    CREATE TABLE contact_aliases (
        address TEXT,
        source TEXT,
        is_current INTEGER,
        last_seen REAL,
        person_key TEXT
    );
"""


def test_v13_repairs_mirror_missing_action_candidate_aliases():
    # Regression: v9 gained this table retroactively, so a mirror already
    # stamped v12 could lack it and fail every action-bearing reservation.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(_MINIMAL_ACTION_LOG)
    conn.executescript(_V15_INDEX_TABLES)
    conn.execute("PRAGMA user_version=12")

    db._run_migrations(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 13
    conn.execute("INSERT INTO action_candidate_aliases(candidate_key,fingerprint) VALUES('k','f')")
    db._migrate_v13_ensure_action_candidate_aliases(conn)
    rows = conn.execute("SELECT candidate_key,fingerprint FROM action_candidate_aliases").fetchall()
    assert [(r["candidate_key"], r["fingerprint"]) for r in rows] == [("k", "f")]


def test_v14_adds_change_columns_idempotently():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(_MINIMAL_ACTION_LOG)
    conn.executescript(_V15_INDEX_TABLES)
    conn.execute("PRAGMA user_version=12")

    db._run_migrations(conn)

    columns = {row["name"] for row in conn.execute("PRAGMA table_info(action_log)")}
    assert {"change_target_id", "review_reason"} <= columns
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 14
    db._migrate_v14_action_change_columns(conn)


def test_v15_adds_query_indexes_idempotently():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_V15_INDEX_TABLES)

    db._migrate_v15_query_indexes(conn)
    db._migrate_v15_query_indexes(conn)

    indexes = {
        row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert {
        "idx_msg_chat_latest",
        "idx_msg_direction_chat_latest",
        "idx_contact_alias_preferred",
    } <= indexes


def test_get_conn_refuses_future_schema_before_ensuring_tables(
    tmp_path,
    monkeypatch,
):
    path = tmp_path / "future.db"
    future = sqlite3.connect(path)
    future.execute("PRAGMA user_version=999")
    future.commit()
    future.close()
    monkeypatch.setattr(config, "SQLITE_DB", path)
    db.close_conn()

    with pytest.raises(db.MirrorSchemaTooNewError, match="newer than this checkout"):
        db.get_conn()

    inspected = sqlite3.connect(path)
    try:
        assert (
            inspected.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name='messages'"
            ).fetchone()[0]
            == 0
        )
    finally:
        inspected.close()


def test_contact_upsert_never_allocates_or_collides_source_handle_ids(mirror):
    db.upsert_contact(mirror, "first@example.com", "First")
    db.upsert_contact(mirror, "second@example.com", "Second")
    assert [
        row["handle_id"]
        for row in mirror.execute("SELECT handle_id FROM contacts ORDER BY address")
    ] == [None, None]

    db.upsert_contact(mirror, "third@example.com", "Third", 1)
    db.upsert_contact(mirror, "first@example.com", "First", 1)
    rows = {
        row["address"]: row["handle_id"]
        for row in mirror.execute("SELECT address,handle_id FROM contacts")
    }
    assert rows["first@example.com"] == 1
    assert rows["third@example.com"] is None


def _contact_rows(conn: sqlite3.Connection) -> list[tuple[str, str | None, int | None]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT address,display_name,handle_id FROM contacts ORDER BY address"
        )
    ]


def test_batched_contact_upsert_equals_one_upsert_per_handle(mirror):
    stored = [
        ("named@example.com", "Named Example", 1),
        ("placeholder@example.com", "placeholder@example.com", 2),
        ("empty@example.com", "", 3),
        ("null@example.com", None, 4),
        ("no-handle@example.com", "No Handle", None),
        ("moved-away@example.com", "Moved Away", 5),
        ("two-handles@example.com", "Two Handles", 6),
    ]
    offered = [
        # Nothing an upsert could change.
        ("named@example.com", "Other Name", 1),
        ("named@example.com", "named@example.com", None),
        ("placeholder@example.com", "placeholder@example.com", 2),
        ("empty@example.com", "empty@example.com", 3),
        ("no-handle@example.com", "no-handle@example.com", None),
        # A name for a placeholder, a NULL name, a first handle ID, a new row.
        ("placeholder@example.com", "Placeholder Example", 2),
        ("null@example.com", "null@example.com", 4),
        ("no-handle@example.com", "no-handle@example.com", 9),
        ("new@example.com", "new@example.com", 10),
        # Handle 5 now belongs to another address; a second, higher handle.
        ("moved-here@example.com", "moved-here@example.com", 5),
        ("moved-away@example.com", "moved-away@example.com", 5),
        ("two-handles@example.com", "two-handles@example.com", 8),
        # Offered again after this batch changed the row.
        ("new@example.com", "New Example", 10),
        (" named@example.com ", "Named Example", 1),
    ]
    insert = "INSERT INTO contacts(address,display_name,handle_id) VALUES(?,?,?)"
    one_by_one = sqlite3.connect(":memory:")
    one_by_one.row_factory = sqlite3.Row
    for (sql,) in mirror.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='contacts' AND sql IS NOT NULL"
    ).fetchall():
        one_by_one.execute(sql)
    for conn in (mirror, one_by_one):
        conn.executemany(insert, stored)
        conn.commit()
    for address, display_name, handle_id in offered:
        db.upsert_contact(one_by_one, address, display_name, handle_id)

    db.upsert_contacts(mirror, offered)

    assert _contact_rows(mirror) == _contact_rows(one_by_one)
    assert _contact_rows(mirror) != sorted(stored)


def test_batched_contact_upsert_runs_no_statement_for_unchanged_handles(mirror):
    handles = [
        ("named@example.com", "Named Example", 1),
        ("unnamed@example.com", "unnamed@example.com", 2),
        ("no-handle@example.com", "no-handle@example.com", None),
    ]
    for address, display_name, handle_id in handles:
        db.upsert_contact(mirror, address, display_name, handle_id)
    mirror.commit()
    statements: list[str] = []
    mirror.set_trace_callback(statements.append)

    db.upsert_contacts(mirror, handles)

    mirror.set_trace_callback(None)
    assert len(statements) == 1
    assert statements[0].startswith("SELECT address,handle_id")
    assert not mirror.in_transaction


def test_batched_contact_upsert_still_rejects_what_one_upsert_rejects(mirror):
    db.upsert_contact(mirror, "named@example.com", "Named Example", 1)

    with pytest.raises(ValueError, match="handle_id must be an integer"):
        db.upsert_contacts(mirror, [("named@example.com", "Named Example", True)])
    with pytest.raises(ValueError, match="address must be non-empty"):
        db.upsert_contacts(mirror, [("", "Nobody", None)])


def test_refresh_plan_folds_each_card_name_once(monkeypatch):
    cards = [
        db.ContactCard(key=f"apple:icloud:{index}", name=name, addresses=(nth_address(index),))
        for index, name in enumerate(["Alice Example", "Bram Example", "Alice Example"])
    ]
    folded: list[str] = []
    real_fold = db.fold_name
    monkeypatch.setattr(db, "fold_name", lambda name: folded.append(name) or real_fold(name))

    plan = db._plan_contact_aliases({"apple": db.ProviderSnapshot(tuple(cards), ok=True)})

    assert sorted(folded) == ["Alice Example", "Bram Example"]
    assert {aliases.name for aliases in plan["apple"].values()} == {"Alice Example", "Bram Example"}


def _make_chunk(idx: int, doc: str = "lorem", chat_id: int = 1) -> dict:
    return {
        "chunk_id": f"{chat_id}_{idx}",
        "chat_id": chat_id,
        "chunk_index": idx,
        "start_date_unix": float(idx),
        "end_date_unix": float(idx + 1),
        "participants": "+15551112222",
        "document": doc,
    }


def test_upsert_messages_batch(mirror):
    rows = [mirror_message(i, "hello") for i in range(50)]
    db.upsert_messages(mirror, rows)
    mirror.commit()
    n = mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert n == 50


def test_upsert_messages_dedupes(mirror):
    """Re-running the batch with same rowids must not duplicate."""
    rows = [mirror_message(i, "hello") for i in range(10)]
    db.upsert_messages(mirror, rows)
    db.upsert_messages(mirror, rows)
    mirror.commit()
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 10


def test_upsert_messages_updates_text_on_conflict(mirror):
    db.upsert_messages(mirror, [mirror_message(1, "first")])
    db.upsert_messages(mirror, [mirror_message(1, "edited")])
    mirror.commit()
    row = mirror.execute("SELECT text FROM messages WHERE rowid = 1").fetchone()
    assert row["text"] == "edited"


def test_upsert_messages_empty_is_noop(mirror):
    db.upsert_messages(mirror, [])
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_upsert_message_rejects_missing_rowid(mirror):
    row = mirror_message(1, "hello")
    row.pop("rowid")
    with pytest.raises(ValueError, match="rowid"):
        db.upsert_messages(mirror, [row])


def test_upsert_chunks_batch(mirror):
    chunks = [_make_chunk(i) for i in range(25)]
    db.upsert_chunks(mirror, chunks)
    mirror.commit()
    assert mirror.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 25


def test_unembedded_chunks_requires_a_positive_limit(mirror):
    with pytest.raises(ValueError, match="positive integer"):
        db.get_unembedded_chunks(mirror, 0)
    with pytest.raises(ValueError, match="positive integer"):
        db.get_unembedded_chunks(mirror, True)  # noqa: FBT003  # bool limit must be rejected


def test_contact_name_lookup_batches_large_address_sets(mirror, monkeypatch):
    monkeypatch.setattr(config, "DELETE_BATCH_SIZE", 2)
    addresses = [f"person-{index}@example.com" for index in range(7)]
    for index, address in enumerate(addresses):
        db.upsert_contact(mirror, address, f"Person {index}")

    names = db.get_contact_names(mirror, addresses)

    assert names == {address: f"Person {index}" for index, address in enumerate(addresses)}


def test_upsert_chunks_preserves_embedded_when_doc_unchanged(mirror):
    """Re-upserting with identical document must keep embedded=1."""
    db.upsert_chunks(mirror, [_make_chunk(0, doc="abc")])
    mirror.execute("UPDATE chunks SET embedded = 1 WHERE chunk_id = '1_0'")
    db.upsert_chunks(mirror, [_make_chunk(0, doc="abc")])
    mirror.commit()
    row = mirror.execute("SELECT embedded FROM chunks WHERE chunk_id = '1_0'").fetchone()
    assert row["embedded"] == 1


def test_upsert_chunks_resets_embedded_when_doc_changes(mirror):
    db.upsert_chunks(mirror, [_make_chunk(0, doc="abc")])
    mirror.execute("UPDATE chunks SET embedded = 1 WHERE chunk_id = '1_0'")
    db.upsert_chunks(mirror, [_make_chunk(0, doc="def")])
    mirror.commit()
    row = mirror.execute("SELECT embedded FROM chunks WHERE chunk_id = '1_0'").fetchone()
    assert row["embedded"] == 0


def test_upsert_chunks_updates_all_metadata(mirror):
    db.upsert_chunks(mirror, [_make_chunk(0, doc="abc")])
    mirror.execute("UPDATE chunks SET embedded = 1 WHERE chunk_id = '1_0'")
    updated = _make_chunk(0, doc="abc", chat_id=2)
    updated.update(
        {
            "chunk_id": "1_0",
            "chunk_index": 7,
            "start_date_unix": 10.0,
            "end_date_unix": 20.0,
            "participants": "+15559999999",
        }
    )
    db.upsert_chunks(mirror, [updated])
    row = mirror.execute("SELECT * FROM chunks WHERE chunk_id = '1_0'").fetchone()
    assert dict(row) == {
        "chunk_id": "1_0",
        "chat_id": 2,
        "chunk_index": 7,
        "start_date_unix": 10.0,
        "end_date_unix": 20.0,
        "participants": "+15559999999",
        "document": "abc",
        "embedded": 0,
    }


def test_get_conn_reopens_when_path_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_local", type("L", (), {})())
    first = db.get_conn(tmp_path / "first.db")
    second = db.get_conn(tmp_path / "second.db")
    try:
        assert first is not second
        second.execute("INSERT INTO contacts(address, display_name) VALUES ('a', 'A')")
        second.commit()
        assert second.execute("SELECT COUNT(*) FROM contacts").fetchone()[0] == 1
    finally:
        second.close()


def test_get_conn_refuses_symlinked_private_parent(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "linked-data"
    link.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(db, "_local", type("L", (), {})())

    with pytest.raises(RuntimeError, match="symlink component"):
        db.get_conn(link / "private.db")

    assert not (target / "private.db").exists()


def test_get_conn_creates_owner_only_files_before_schema_work(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(db, "_local", type("L", (), {})())
    db_path = tmp_path / "private" / "mirror.db"
    old_umask = os.umask(0o022)
    try:
        conn = db.get_conn(db_path)
    finally:
        os.umask(old_umask)
    try:
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        for suffix in ("-wal", "-shm"):
            sibling = db_path.parent / f"{db_path.name}{suffix}"
            if sibling.exists():
                assert stat.S_IMODE(sibling.stat().st_mode) == 0o600
    finally:
        conn.close()


def test_v22_counts_a_chats_messages_without_reading_every_row(mirror):
    reads = [
        row["detail"]
        for row in mirror.execute(
            "EXPLAIN QUERY PLAN SELECT "
            + contacts._CHAT_MESSAGE_COUNT_SQL
            + " FROM chat_participants cp"
        )
        if re.match(r"(SEARCH|SCAN) m\b", row["detail"])
    ]

    # All rows are counted from an index; only tapback rows are visited.
    # Newer SQLite versions answer the second read from the index alone too.
    all_rows, tapbacks = reads
    assert "USING COVERING INDEX" in all_rows
    assert re.search(r"USING (COVERING )?INDEX idx_msg_chat_tapback\b", tapbacks)


def test_v22_rerun_leaves_the_index_as_it_is(mirror):
    def tapback_indexes() -> list[tuple[str, str]]:
        return [
            tuple(row)
            for row in mirror.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='messages' "
                "AND sql LIKE '%associated_message_type%' ORDER BY name"
            )
        ]

    before = tapback_indexes()
    assert [name for name, _sql in before] == ["idx_msg_chat_tapback"]
    changes = mirror.total_changes

    db._migrate_v22_tapback_count_index(mirror)

    assert tapback_indexes() == before
    assert mirror.total_changes == changes


@pytest.mark.parametrize("alias", ["", "m"])
def test_tapback_predicates_select_complementary_rows(alias):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE messages(associated_message_guid TEXT, associated_message_type INTEGER)"
    )
    rows = [
        (guid, reaction_type)
        for guid in (None, "guid-1")
        for reaction_type in (None, 1999, 2000, 3999, 4000)
    ]
    conn.executemany("INSERT INTO messages VALUES(?,?)", rows)

    def selected(predicate: str) -> set[tuple[str | None, int | None]]:
        return set(conn.execute(f"SELECT * FROM messages {alias} WHERE {predicate}"))

    tapbacks = selected(message_types.tapback_sql(alias))
    others = selected(message_types.non_tapback_sql(alias))

    # Every row is selected by exactly one of the two, NULLs included.
    assert tapbacks == {("guid-1", 2000), ("guid-1", 3999)}
    assert others == set(rows) - tapbacks


def test_v23_queues_only_four_participant_chats_with_chunks(mirror):
    handles = [nth_address(index) for index in range(5)]
    for chat_id, size in ((1, 3), (2, 4), (3, 5), (4, 4)):
        db.upsert_chat(mirror, chat_id, f"guid-{chat_id}", "", ",".join(handles[:size]))
    # Chat 4 has four participants but nothing to rebuild.
    for chat_id in (1, 2, 3):
        mirror.execute(
            "INSERT INTO chunks(chunk_id,chat_id,chunk_index,document) VALUES(?,?,0,'text')",
            (f"chunk-{chat_id}", chat_id),
        )
    mirror.commit()
    assert db.pending_chunk_rebuild_chat_ids(mirror) == []

    db._migrate_v23_queue_four_participant_chats(mirror)
    db._migrate_v23_queue_four_participant_chats(mirror)

    assert db.pending_chunk_rebuild_chat_ids(mirror) == [2]
