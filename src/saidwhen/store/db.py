"""SQLite mirror schema and helpers.

Maintains a local copy of relevant iMessage data so searches do not reread
``chat.db``. The schema includes source messages/chats/participants, contact
identities and aliases, local FTS/chunks, durable chunk-rebuild work,
action-extraction/idempotency records, and integration/retention state.
"""

from __future__ import annotations

import dataclasses as _dataclasses
import functools as _functools
import hashlib as _hashlib
import itertools as _itertools
import json as _json
import os as _os
import re as _re
import sqlite3
import sys as _sys
import threading as _threading
import time as _time
import unicodedata as _unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import closing as _closing
from contextlib import suppress as _suppress
from datetime import datetime as _datetime
from pathlib import Path
from typing import Any, TypeVar

from saidwhen import config
from saidwhen.integrations import bounded_subprocess, google_api
from saidwhen.store import message_types, typedstream

# Thread-local connection cache; sqlite3 connections can't cross threads.
_local = _threading.local()
_open_conns_lock = _threading.Lock()
_open_conns: set[sqlite3.Connection] = set()

# FTS5 parses ``check-in`` / ``re: dinner`` as column filters, so ordinary
# punctuation surfaces as "no such column". Store-damage errors such as
# "fts5: missing row" deliberately stay out of this list.
_FTS_QUERY_ERROR_MARKERS = (
    "fts5: syntax error",
    "fts5: parser stack overflow",
    "malformed match expression",
    "unterminated string",
    "no such column",
    "unknown special query",
    "expected integer, got",
)


def is_fts_query_error(error: sqlite3.OperationalError) -> bool:
    """Return whether an OperationalError is limited to user MATCH syntax."""
    message = str(error).casefold()
    return any(marker in message for marker in _FTS_QUERY_ERROR_MARKERS)


def close_conn() -> None:
    """Close and forget the mirror connection owned by the current thread."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        with _open_conns_lock:
            _open_conns.discard(conn)
        try:
            conn.close()
        finally:
            _local.conn = None
            _local.db_path = None


def close_all_conns() -> None:
    """Close and forget mirror connections opened across all threads."""
    with _open_conns_lock:
        conns = list(_open_conns)
        _open_conns.clear()
    _local.conn = None
    _local.db_path = None
    for conn in conns:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def put_integration_state(
    conn: sqlite3.Connection,
    key: str,
    value: object,
    *,
    updated_unix: float | None = None,
) -> None:
    """Upsert one JSON status value in the caller's SQLite transaction."""
    conn.execute(
        "INSERT INTO integration_state(key,value,updated_unix) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        "updated_unix=excluded.updated_unix",
        (
            key,
            _json.dumps(value, sort_keys=True, allow_nan=False),
            _time.time() if updated_unix is None else updated_unix,
        ),
    )


def get_integration_state_row(conn: sqlite3.Connection, key: str) -> tuple[object, float] | None:
    """Return one decoded status value with its ``updated_unix``; None when absent.

    Raises ``ValueError`` when the stored value is not valid JSON so callers
    can fail closed.
    """
    row = conn.execute(
        "SELECT value,updated_unix FROM integration_state WHERE key=?", (key,)
    ).fetchone()
    if row is None:
        return None
    try:
        return _json.loads(row[0]), float(row[1] or 0.0)
    except (TypeError, _json.JSONDecodeError) as error:
        raise ValueError(f"integration state {key!r} is not valid JSON") from error


def get_integration_state(conn: sqlite3.Connection, key: str) -> object:
    """Return one decoded status value, or None when absent or JSON ``null``.

    Raises ``ValueError`` like ``get_integration_state_row``.
    """
    row = get_integration_state_row(conn, key)
    return None if row is None else row[0]


def get_integration_state_dict(conn: sqlite3.Connection, key: str) -> dict[str, Any]:
    """Return one status object; empty when absent, malformed, or not an object."""
    try:
        state = get_integration_state(conn, key)
    except ValueError:
        return {}
    return state if isinstance(state, dict) else {}


def _local_date(value: Any) -> str | None:
    """Return the configured-zone calendar date of a Unix timestamp (SQL ``LOCAL_DATE``).

    NULL, and a value no calendar can represent (NaN, an infinity, a
    non-number, or an out-of-range year left by an earlier version), is NULL,
    so an aggregate skips the row instead of failing the whole statement.
    """
    if value is None:
        return None
    try:
        return _datetime.fromtimestamp(float(value), tz=config.TZ).date().isoformat()
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def get_conn(db_path: Path | None = None) -> sqlite3.Connection:
    """Return a connection to the mirror database, creating tables if needed.

    Uses thread-local storage so each thread gets its own connection
    (required by SQLite — objects can't cross thread boundaries).
    """
    config.harden_umask()
    raw_db_path = Path(db_path or config.SQLITE_DB).expanduser()
    # Normalize ``..`` without resolving symlinks; private-path validation
    # must inspect the configured path rather than silently following it.
    db_path = Path(_os.path.abspath(raw_db_path))  # noqa: PTH100  # keep symlinks
    conn: sqlite3.Connection | None = getattr(_local, "conn", None)
    cached_path: Path | None = getattr(_local, "db_path", None)
    if conn is not None:
        try:
            if cached_path == db_path:
                conn.execute("SELECT 1")
                return conn
            with _open_conns_lock:
                _open_conns.discard(conn)
            conn.close()
        except sqlite3.Error as error:
            # Dead connection (lock timeout, interrupted write, etc.).
            # Drop it so we reopen below.
            print(
                f"[db] cached connection dropped ({type(error).__name__}); reopening",
                file=_sys.stderr,
            )
            with _open_conns_lock:
                _open_conns.discard(conn)
            try:
                conn.close()
            except sqlite3.Error:
                pass
        _local.conn = None
        _local.db_path = None

    config.secure_dir(db_path.parent)
    siblings = (
        db_path.parent / f"{db_path.name}-wal",
        db_path.parent / f"{db_path.name}-shm",
        db_path.parent / f"{db_path.name}-journal",
    )

    def harden() -> None:
        """Keep the mirror and its WAL siblings owner-only, refusing symlinks."""
        for private_file in (db_path, *siblings):
            config.secure_file(private_file)

    # Refuse pre-positioned file/WAL symlinks before SQLite can follow them.
    harden()
    try:
        fd = _os.open(db_path, _os.O_RDWR | _os.O_CREAT | _os.O_EXCL | _os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        pass
    else:
        _os.close(fd)
    config.secure_file(db_path)
    # Apply the configured timeout to the initial WAL/schema setup too; setting
    # only ``PRAGMA busy_timeout`` after connecting leaves those first writes
    # on sqlite3's shorter default timeout.
    timeout_seconds = config.SQLITE_BUSY_TIMEOUT_MS / 1000
    # Each thread still owns its own connection through ``_local``; allowing
    # shutdown cleanup (``close_all_conns``) from the main thread prevents
    # worker-thread connections from leaking when an async server exits.
    conn = sqlite3.connect(str(db_path), timeout=timeout_seconds, check_same_thread=False)
    wal_entered = False
    try:
        conn.row_factory = sqlite3.Row
        # Unicode-aware casefold for contact queries; SQLite's own LOWER()
        # only folds ASCII. Registered once per connection instead of at each
        # query site.
        conn.create_function(
            "CASEFOLD",
            1,
            lambda value: str(value).casefold() if value is not None else "",
            deterministic=True,
        )
        # Comparison form of a name (see ``fold_name``) for contact matching.
        conn.create_function(
            "FOLD_NAME",
            1,
            lambda value: fold_name(str(value)) if value is not None else "",
            deterministic=True,
        )
        conn.create_function("LOCAL_DATE", 1, _local_date, deterministic=True)
        # Refuse a mirror created by newer code before journal-mode changes or
        # any schema-ensuring DDL can mutate it.
        current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current_version > _LATEST_SCHEMA_VERSION:
            raise MirrorSchemaTooNewError
        # WAL = concurrent readers + a single writer; busy_timeout is generous
        # because Messages.app can hold write locks on chat.db during sync.
        conn.execute("PRAGMA journal_mode=WAL")
        wal_entered = True
        harden()
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        # Negative ``cache_size`` is in KiB (positive would be pages).
        conn.execute(f"PRAGMA cache_size=-{config.SQLITE_CACHE_SIZE_KB}")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(f"PRAGMA busy_timeout={config.SQLITE_BUSY_TIMEOUT_MS}")
        _ensure_schema(conn)
        _run_migrations(conn)
    except BaseException:
        conn.close()
        if wal_entered:
            with _suppress(OSError, config.PrivateFileError):
                harden()
        raise
    # SQLite WAL mode creates -wal/-shm siblings; harden them too.
    harden()
    with _open_conns_lock:
        _open_conns.add(conn)
    _local.conn = conn
    _local.db_path = db_path
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create v1 schema for a fresh mirror.

    For existing mirrors, this is a no-op (tables already exist); newer
    columns / indexes / tokenizer changes are applied by ``_run_migrations``.
    """
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS messages (
            rowid          INTEGER PRIMARY KEY,
            guid           TEXT UNIQUE,
            date_apple     INTEGER,
            date_unix      REAL,
            sender_handle  TEXT,
            is_from_me     INTEGER,
            text           TEXT,
            chat_id        INTEGER,
            service        TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_msg_chat      ON messages(chat_id);
        CREATE INDEX IF NOT EXISTS idx_msg_date      ON messages(date_unix);
        CREATE INDEX IF NOT EXISTS idx_msg_sender    ON messages(sender_handle);
        CREATE INDEX IF NOT EXISTS idx_msg_chat_date ON messages(chat_id, date_unix);

        CREATE TABLE IF NOT EXISTS contacts (
            handle_id      INTEGER PRIMARY KEY,
            address        TEXT UNIQUE,
            display_name   TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_contact_name ON contacts(display_name);

        CREATE TABLE IF NOT EXISTS chats (
            chat_id        INTEGER PRIMARY KEY,
            guid           TEXT,
            display_name   TEXT,
            participants   TEXT
        );

        CREATE TABLE IF NOT EXISTS chunks (
            chunk_id        TEXT PRIMARY KEY,
            chat_id         INTEGER,
            chunk_index     INTEGER,
            start_date_unix REAL,
            end_date_unix   REAL,
            participants    TEXT,
            document        TEXT,
            embedded        INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_chunk_chat       ON chunks(chat_id);
        CREATE INDEX IF NOT EXISTS idx_chunk_embedded   ON chunks(embedded);
        CREATE INDEX IF NOT EXISTS idx_chunk_chat_date  ON chunks(chat_id, start_date_unix);

        CREATE TABLE IF NOT EXISTS action_log (
            fingerprint    TEXT PRIMARY KEY,
            source_rowids  TEXT NOT NULL,
            action_type    TEXT NOT NULL,
            status         TEXT NOT NULL,
            external_id    TEXT,
            updated_unix   REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_action_log_status ON action_log(status);

        -- FTS5 index on messages.text. Tokenizer below uses
        -- ``remove_diacritics 2`` so "cafe" matches "café".
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
        USING fts5(text, content='messages', content_rowid='rowid',
                   tokenize='unicode61 remove_diacritics 2');
    """)

    # Create triggers to keep FTS in sync (only if they don't exist yet).
    # If they already exist with a different schema, SQLite raises
    # OperationalError — log rather than swallow silently.
    try:
        conn.executescript("""
            CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
            END;
            CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text)
                    VALUES('delete', old.rowid, old.text);
            END;
            CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text)
                    VALUES('delete', old.rowid, old.text);
                INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
            END;
        """)
    except sqlite3.OperationalError as e:
        print(
            f"Warning: FTS trigger creation failed ({type(e).__name__})",
            file=_sys.stderr,
        )
        raise


# Migrations: ordered, idempotent. Each is applied exactly once, bumping
# ``PRAGMA user_version``. Never reorder or mutate a shipped migration; add
# a new one instead.


def _migrate_v1_extended_message_columns(conn: sqlite3.Connection) -> None:
    """Add columns surfaced by newer iMessage versions.

    - ``date_edited`` / ``date_retracted``: Apple's edit/unsend epochs.
    - ``associated_message_guid`` / ``associated_message_type``: tapbacks
      and reactions; a row with a non-null associated_message_guid is a
      reaction targeted at the referenced parent.
    - ``expressive_send_style_id``: the "Invisible Ink / Slam" effect tag.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
    # Whitelist column names + types so f-string interpolation here can never
    # become an injection sink even if a future contributor adds env-sourced
    # columns. SQLite has no parameterized DDL.
    identifier_pattern = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    allowed_types = {"INTEGER", "TEXT", "REAL", "BLOB", "NUMERIC"}
    to_add = [
        ("date_edited", "INTEGER"),
        ("date_retracted", "INTEGER"),
        ("associated_message_guid", "TEXT"),
        ("associated_message_type", "INTEGER"),
        ("expressive_send_style_id", "TEXT"),
    ]
    for col, typ in to_add:
        if col not in cols:
            if not identifier_pattern.match(col) or typ not in allowed_types:
                raise ValueError(f"unsafe DDL identifier: col={col!r} typ={typ!r}")
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_edited ON messages(date_edited)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_retracted ON messages(date_retracted)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_msg_associated ON messages(associated_message_guid)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_from_date ON messages(is_from_me, date_unix)")


def _migrate_v2_fts_tokenizer(conn: sqlite3.Connection) -> None:
    """Drop + recreate ``messages_fts`` with diacritic folding.

    Issues each statement via ``execute`` (not ``executescript``) so they
    run inside the caller's transaction — a mid-migration failure rolls back
    cleanly instead of leaving the table half-rebuilt.
    """
    stmts = [
        "DROP TRIGGER IF EXISTS messages_ai",
        "DROP TRIGGER IF EXISTS messages_ad",
        "DROP TRIGGER IF EXISTS messages_au",
        "DROP TABLE IF EXISTS messages_fts",
        (
            "CREATE VIRTUAL TABLE messages_fts "
            "USING fts5(text, content='messages', content_rowid='rowid', "
            "tokenize='unicode61 remove_diacritics 2')"
        ),
        (
            "CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN "
            "INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text); END"
        ),
        (
            "CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN "
            "INSERT INTO messages_fts(messages_fts, rowid, text) "
            "VALUES('delete', old.rowid, old.text); END"
        ),
        (
            "CREATE TRIGGER messages_au AFTER UPDATE ON messages BEGIN "
            "INSERT INTO messages_fts(messages_fts, rowid, text) "
            "VALUES('delete', old.rowid, old.text); "
            "INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text); END"
        ),
        "INSERT INTO messages_fts(messages_fts) VALUES('rebuild')",
    ]
    for s in stmts:
        conn.execute(s)


def split_handles(participants_str: str) -> list[str]:
    """Split a comma-joined participants string into stripped, non-empty handles."""
    if not participants_str:
        return []
    return [h for h in (p.strip() for p in participants_str.split(",")) if h]


_split_handles = split_handles


_T = TypeVar("_T")


def batched(items: list[_T], size: int | None = None) -> Iterator[list[_T]]:
    """Yield consecutive slices of ``items`` small enough for one ``IN (...)`` list.

    ``size`` defaults to the live ``config.DELETE_BATCH_SIZE``.
    """
    step = config.DELETE_BATCH_SIZE if size is None else size
    for start in range(0, len(items), step):
        yield items[start : start + step]


def sql_placeholders(seq: Collection[object]) -> str:
    """Return ``?,?,?`` placeholders for use in ``WHERE x IN (...)`` clauses."""
    return ",".join("?" for _ in seq)


_sql_placeholders = sql_placeholders


# Longest value list bound one ``?`` per value. It stays under SQLite's
# historical 999-variable default with room for a statement's other parameters.
MAX_INLINE_IN_VALUES = 500


def sql_in_list(values: Sequence[int | str]) -> tuple[str, list[Any]]:
    """Return the right-hand side of an ``IN`` test and its bound parameters.

    For a statement that cannot be split into batches (one ``ORDER BY`` /
    ``LIMIT`` or aggregate over every value). A short list binds one ``?``
    per value, as before. A longer one is bound as a single JSON array read
    through ``json_each``, so the number of values can never exceed the
    library's bound-variable limit. Values are always bound, never
    interpolated.
    """
    if len(values) <= MAX_INLINE_IN_VALUES:
        return f"({_sql_placeholders(values)})", list(values)
    return "(SELECT value FROM json_each(?))", [_json.dumps(list(values))]


def like_escape(s: str) -> str:
    r"""Escape LIKE wildcards (``%``/``_``/``\\``) for safe ``LIKE ? ESCAPE '\\\\'``.

    Caller must include ``ESCAPE '\\\\'`` in the SQL clause for the escapes to
    be recognized.
    """
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _migrate_v3_chat_participants(conn: sqlite3.Connection) -> None:
    """Materialize a ``(chat_id, handle)`` junction table.

    Previously search queries used ``chats.participants LIKE '%handle%'``,
    which false-matches prefixes (``+15551212`` matches ``+15551212345``)
    and defeats indexing. This junction supports EXISTS/IN queries that
    behave correctly and use an index.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chat_participants ("
        "chat_id INTEGER, handle TEXT, "
        "PRIMARY KEY (chat_id, handle))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_participants_handle ON chat_participants(handle)"
    )
    # Backfill from the existing chats.participants string.
    rows = conn.execute(
        "SELECT chat_id, participants FROM chats WHERE participants IS NOT NULL"
    ).fetchall()
    for r in rows:
        chat_id = r["chat_id"]
        for h in _split_handles(r["participants"]):
            conn.execute(
                "INSERT OR IGNORE INTO chat_participants(chat_id, handle) VALUES (?, ?)",
                (chat_id, h),
            )


def _migrate_v4_contact_aliases(conn: sqlite3.Connection) -> None:
    """Preserve source-aware contact names, including former names.

    ``contacts.display_name`` remains the compatibility/preferred-name field.
    Aliases let background refreshes record Apple/Google disagreements and
    renames without losing the older name people may still search for.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS contact_aliases ("
        "address TEXT NOT NULL, alias TEXT NOT NULL, source TEXT NOT NULL, "
        "is_current INTEGER NOT NULL DEFAULT 1, last_seen REAL NOT NULL, "
        "PRIMARY KEY(address, alias, source))"
    )


def _migrate_v5_contact_person_keys(conn: sqlite3.Connection) -> None:
    """Attach provider person IDs so equal names do not merge identities."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(contact_aliases)")}
    if "person_key" not in cols:
        conn.execute("ALTER TABLE contact_aliases ADD COLUMN person_key TEXT")
    # Legacy aliases have no proof that two addresses belong to one person.
    # Keep them address-specific until the next provider refresh supplies IDs.
    conn.execute(
        "UPDATE contact_aliases SET person_key=source || ':' || address "
        "WHERE person_key IS NULL OR person_key=''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contact_alias_person ON contact_aliases(source,person_key)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contact_alias_name ON contact_aliases(alias COLLATE NOCASE)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_contact_alias_address ON contact_aliases(address)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS integration_state ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_unix REAL NOT NULL)"
    )
    # Seed existing resolved names as legacy aliases. A later provider refresh
    # will add authoritative current aliases without discarding these.
    now = _time.time()
    conn.execute(
        "INSERT OR IGNORE INTO contact_aliases"
        "(address, alias, source, is_current, last_seen, person_key) "
        "SELECT address, display_name, 'legacy', 1, ?, 'legacy:' || address "
        "FROM contacts "
        "WHERE display_name IS NOT NULL AND display_name != '' "
        "AND display_name != address",
        (now,),
    )


def _migrate_v6_attachment_metadata(conn: sqlite3.Connection) -> None:
    """Preserve attachment MIME types separately from body markers."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if "attachment_types" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN attachment_types TEXT")


def _migrate_v7_chunk_query_indexes(conn: sqlite3.Connection) -> None:
    """Add covering indexes for conversation reads and embedding work queues."""
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chunk_chat_end ON chunks(chat_id, end_date_unix)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chunk_unembedded_order "
        "ON chunks(embedded, chat_id, chunk_index)"
    )


def _migrate_v8_address_keyed_contacts(conn: sqlite3.Connection) -> None:
    """Key contacts by stable address, not an optional source ROWID.

    SQLite auto-assigned ``handle_id`` values when CLI/provider-only contacts
    supplied NULL under the legacy ``INTEGER PRIMARY KEY`` schema. Those
    synthetic IDs could later collide with real Apple handle ROWIDs. Source
    IDs are derived metadata, so clear legacy values and repopulate them on
    the next direct sync.
    """
    columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(contacts)").fetchall()}
    if columns.get("address") and columns["address"]["pk"] == 1:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_contact_handle_id "
            "ON contacts(handle_id) WHERE handle_id IS NOT NULL"
        )
        return

    conn.execute("DROP INDEX IF EXISTS idx_contact_name")
    conn.execute("ALTER TABLE contacts RENAME TO contacts_legacy_v8")
    conn.execute(
        "CREATE TABLE contacts ("
        "address TEXT PRIMARY KEY NOT NULL, "
        "display_name TEXT, "
        "handle_id INTEGER)"
    )
    conn.execute(
        "INSERT INTO contacts(address,display_name,handle_id) "
        "SELECT address,display_name,NULL FROM contacts_legacy_v8 "
        "WHERE address IS NOT NULL AND TRIM(address) != ''"
    )
    conn.execute("DROP TABLE contacts_legacy_v8")
    conn.execute("CREATE INDEX idx_contact_name ON contacts(display_name)")
    conn.execute(
        "CREATE UNIQUE INDEX idx_contact_handle_id "
        "ON contacts(handle_id) WHERE handle_id IS NOT NULL"
    )


def _legacy_action_candidate_key(
    source_rowids: list[int],
    action_type: str,
    ordinal: int,
) -> str:
    """Reproduce the scanner's model-independent candidate key."""
    payload = {
        "candidate_ordinal": ordinal,
        "source_rowids": sorted(set(source_rowids)),
        "type": action_type,
    }
    encoded = _json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return _hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _migrate_v9_durable_action_candidates(conn: sqlite3.Connection) -> None:
    """Persist stable action identity and the exact accepted model payload.

    Older rows used model-controlled title/date fields in their primary key.
    Assign deterministic ordinals within each trigger/type group so completed
    legacy writes remain deduplicated after the scanner switches to stable
    trigger/type/ordinal keys. An unresolved legacy write has no saved payload,
    so mark it for review rather than risk replaying a changed model result.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(action_log)").fetchall()}
    additions = (
        ("candidate_key", "TEXT"),
        ("trigger_rowid", "INTEGER"),
        ("candidate_ordinal", "INTEGER NOT NULL DEFAULT 0"),
        ("payload_json", "TEXT"),
    )
    for column, column_type in additions:
        if column not in columns:
            conn.execute(f"ALTER TABLE action_log ADD COLUMN {column} {column_type}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS action_candidate_aliases (
            candidate_key TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL
        )
        """
    )

    rows = conn.execute(
        """
        SELECT fingerprint, source_rowids, action_type, status
        FROM action_log
        WHERE candidate_key IS NULL OR candidate_key = ''
        ORDER BY updated_unix ASC, fingerprint ASC
        """
    ).fetchall()
    next_ordinal: dict[tuple[tuple[int, ...], str], int] = {}
    for row in rows:
        try:
            parsed_rowids = _json.loads(row["source_rowids"])
        except (TypeError, _json.JSONDecodeError):
            parsed_rowids = []
        source_rowids = (
            sorted({value for value in parsed_rowids if type(value) is int and value > 0})
            if isinstance(parsed_rowids, list)
            else []
        )
        action_type = str(row["action_type"] or "")
        if source_rowids and action_type:
            group = (tuple(source_rowids), action_type)
            ordinal = next_ordinal.get(group, 0)
            next_ordinal[group] = ordinal + 1
            candidate_key = _legacy_action_candidate_key(
                source_rowids,
                action_type,
                ordinal,
            )
            trigger_rowid = source_rowids[0] if len(source_rowids) == 1 else None
        else:
            # Malformed historical metadata cannot safely be correlated with
            # a new extraction. Preserve uniqueness and fail closed.
            candidate_key = row["fingerprint"]
            trigger_rowid = None
            ordinal = 0
        status = row["status"] if row["status"] == "created" else "needs_review"
        conn.execute(
            """
            UPDATE action_log
            SET candidate_key = ?, trigger_rowid = ?,
                candidate_ordinal = ?, status = ?
            WHERE fingerprint = ?
            """,
            (
                candidate_key,
                trigger_rowid,
                ordinal,
                status,
                row["fingerprint"],
            ),
        )
        # Pre-v9 extraction associated every row in a model batch with each
        # action, so the actual trigger row was not recoverable. Alias every
        # possible singleton trigger to the historical record. This can
        # conservatively suppress a new candidate, but it cannot duplicate an
        # already completed external write.
        for source_rowid in source_rowids:
            alias_key = _legacy_action_candidate_key(
                [source_rowid],
                action_type,
                ordinal,
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO action_candidate_aliases
                    (candidate_key, fingerprint)
                VALUES (?, ?)
                """,
                (alias_key, row["fingerprint"]),
            )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_action_log_candidate ON action_log(candidate_key)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_action_log_trigger_status "
        "ON action_log(trigger_rowid, status)"
    )


def _migrate_v10_action_extraction_snapshots(conn: sqlite3.Connection) -> None:
    """Freeze each trigger's accepted candidate set before external delivery."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS action_extraction_batches (
            trigger_rowid INTEGER PRIMARY KEY,
            candidate_keys_json TEXT NOT NULL,
            updated_unix REAL NOT NULL
        )
        """
    )
    triggers = conn.execute(
        """
        SELECT DISTINCT trigger_rowid
        FROM action_log
        WHERE trigger_rowid IS NOT NULL AND trigger_rowid > 0
        ORDER BY trigger_rowid
        """
    )
    for trigger in triggers:
        trigger_rowid = int(trigger["trigger_rowid"])
        keys = [
            str(row["candidate_key"])
            for row in conn.execute(
                """
                SELECT candidate_key
                FROM action_log
                WHERE trigger_rowid = ? AND candidate_key IS NOT NULL
                ORDER BY action_type, candidate_ordinal, candidate_key
                """,
                (trigger_rowid,),
            )
            if row["candidate_key"]
        ]
        conn.execute(
            """
            INSERT OR IGNORE INTO action_extraction_batches
                (trigger_rowid, candidate_keys_json, updated_unix)
            VALUES (?, ?, ?)
            """,
            (
                trigger_rowid,
                _json.dumps(keys, separators=(",", ":")),
                _time.time(),
            ),
        )


def _migrate_v11_action_attempt_states(conn: sqlite3.Connection) -> None:
    """Separate safe reservations from possibly attempted external writes.

    Pre-v11 ``pending`` reminder/todo rows may have crossed the process
    boundary, so conservatively classify them as ``attempting``. Calendar
    writes use deterministic event IDs and remain safe to retry.
    """
    conn.execute(
        """
        UPDATE action_log
        SET status = CASE
            WHEN action_type = 'calendar_event' THEN 'reserved'
            ELSE 'attempting'
        END
        WHERE status = 'pending'
        """
    )


def _migrate_v12_chunk_rebuild_queue(conn: sqlite3.Connection) -> None:
    """Persist rebuild work and conservatively repair pre-v12 crash gaps."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chunk_rebuild_queue (
            chat_id INTEGER PRIMARY KEY,
            reason TEXT NOT NULL,
            queued_unix REAL NOT NULL
        )
        """
    )
    queued_unix = _time.time()
    conn.execute(
        """
        INSERT OR IGNORE INTO chunk_rebuild_queue(chat_id,reason,queued_unix)
        SELECT chat_id,'schema_upgrade',?
        FROM (
            SELECT chat_id FROM messages WHERE chat_id IS NOT NULL
            UNION
            SELECT chat_id FROM chunks WHERE chat_id IS NOT NULL
        )
        WHERE chat_id > 0
        """,
        (queued_unix,),
    )


def _migrate_v13_ensure_action_candidate_aliases(conn: sqlite3.Connection) -> None:
    """Repair mirrors that upgraded past v9 before it created this table.

    ``action_candidate_aliases`` was added to migration v9 retroactively, so
    a mirror already stamped >= 9 at that point never created it and the
    first action-bearing reservation fails with ``no such table``. The DDL
    matches v9 exactly and is a no-op on healthy mirrors.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS action_candidate_aliases (
            candidate_key TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL
        )
        """
    )


def _migrate_v14_action_change_columns(conn: sqlite3.Connection) -> None:
    """Track plan-change targets and human-readable review reasons.

    ``change_target_id`` records the calendar event a change row PATCHed;
    ``external_id`` keeps meaning "the event this row created" and stays
    NULL on change rows. ``review_reason`` explains parked/skipped
    candidates in ``--review-actions``.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(action_log)").fetchall()}
    for column in ("change_target_id", "review_reason"):
        if column not in columns:
            conn.execute(f"ALTER TABLE action_log ADD COLUMN {column} TEXT")


def _migrate_v15_query_indexes(conn: sqlite3.Connection) -> None:
    """Add deterministic latest-message and preferred-alias indexes."""
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_msg_chat_latest "
        "ON messages(chat_id,date_unix DESC,rowid DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_msg_direction_chat_latest "
        "ON messages(is_from_me,chat_id,date_unix DESC,rowid DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contact_alias_preferred "
        "ON contact_aliases(address,source,is_current,last_seen DESC,person_key)"
    )


def _migrate_v16_chunk_rebuild_deletion_floor(conn: sqlite3.Connection) -> None:
    """Record the earliest removed-message time for queued chat rebuilds.

    Rebuilds keep chunks that no mirrored message can regenerate. Once a
    deleted or moved-out message is gone, its chunk looks the same, so the
    floor keeps it eligible for replacement. The table DDL matches v12 so a
    mirror missing it is repaired rather than failing.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chunk_rebuild_queue (
            chat_id INTEGER PRIMARY KEY,
            reason TEXT NOT NULL,
            queued_unix REAL NOT NULL
        )
        """
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(chunk_rebuild_queue)")}
    if "deleted_from_unix" not in columns:
        conn.execute("ALTER TABLE chunk_rebuild_queue ADD COLUMN deleted_from_unix REAL")


def _migrate_v17_queue_duplicate_chunk_chats(conn: sqlite3.Connection) -> None:
    """Queue chats left with duplicate ``(chat_id, chunk_index)`` chunks.

    Before the rebuild fix that shipped with v16, a rename synced with a new
    message rebuilt a chat from index 0 while deleting only its tail, leaving
    old-header copies beside their replacements. The next sync's queued
    full-chat rebuild replaces every regenerable chunk. Existing entries (and
    their removal floors) are left untouched, so rerunning is a no-op.
    """
    has_chunks = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks'"
    ).fetchone()
    if has_chunks is None:
        return
    conn.execute(
        """
        INSERT OR IGNORE INTO chunk_rebuild_queue(chat_id,reason,queued_unix)
        SELECT DISTINCT chat_id,'schema_upgrade',?
        FROM (
            SELECT chat_id FROM chunks
            WHERE chat_id IS NOT NULL AND chat_id > 0
            GROUP BY chat_id,chunk_index
            HAVING COUNT(*) > 1
        )
        """,
        (_time.time(),),
    )


def _migrate_v18_pending_vector_deletions(conn: sqlite3.Connection) -> None:
    """Queue semantic-vector deletions for chunks removed from the mirror.

    With semantic indexing off, routine syncs never load LanceDB, so vectors
    of replaced or deleted chunks are recorded here and removed the next time
    LanceDB is used, instead of resetting (and re-uploading) the whole store.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS semantic_pending_deletions (
            chunk_id TEXT PRIMARY KEY,
            queued_unix REAL NOT NULL
        ) WITHOUT ROWID
        """
    )


def _queue_schema_upgrade_chats(conn: sqlite3.Connection, chat_ids: Iterable[object]) -> None:
    """Queue repaired chats for a whole-chat rebuild, keeping existing entries."""
    queued_unix = _time.time()
    conn.executemany(
        "INSERT OR IGNORE INTO chunk_rebuild_queue(chat_id,reason,queued_unix) "
        "VALUES(?,'schema_upgrade',?)",
        ((chat_id, queued_unix) for chat_id in _positive_chat_ids(chat_ids)),
    )


# A whole body that is only a leaked typedstream attribute key, such as
# "kIMMessagePartAttributeName". Case-sensitive on purpose: "Kim" is a name.
_LEAKED_ATTRIBUTE_KEY_BODY = typedstream.ATTRIBUTE_KEY_RE


def _migrate_v19_blank_attribute_key_bodies(conn: sqlite3.Connection) -> None:
    """Blank archive bodies that are only a leaked attribute-key name.

    An old decoder fallback stored the key name as the text of messages whose
    attributed body was blank. Current syncs store no body for those, and
    rows still in chat.db were fixed by a full resync, so NULL the archive-only
    copies (the FTS triggers drop the token) and queue their chats so the next
    sync rebuilds those chunks. GLOB preselects case-sensitively; Python
    confirms the exact whole-body match. Rerunning finds nothing.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if not {"text", "chat_id"} <= columns:
        return
    candidates = conn.execute(
        "SELECT rowid,chat_id,text FROM messages WHERE text GLOB '*kIM*AttributeName*'"
    ).fetchall()
    matched = [
        row
        for row in candidates
        if isinstance(row[2], str) and _LEAKED_ATTRIBUTE_KEY_BODY.fullmatch(row[2].strip())
    ]
    if not matched:
        return
    conn.executemany(
        "UPDATE messages SET text=NULL WHERE rowid=?",
        ((row[0],) for row in matched),
    )
    _queue_schema_upgrade_chats(conn, (row[1] for row in matched))


_ATTACHMENT_TYPE_WORDS = frozenset({"image", "video", "audio"})


def _attachment_mime_types(raw: object) -> list[str]:
    """Return the stored attachment MIME types of one mirrored message."""
    try:
        values = _json.loads(raw) if isinstance(raw, str) else []
    except ValueError:
        return []
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, str) and value]


def _attachment_families(raw: object) -> set[str]:
    """Return MIME families (``image``, ``video``…) from stored attachment types."""
    return {mime_type.split("/", 1)[0] for mime_type in _attachment_mime_types(raw)}


def _repaired_attribute_key_body(text: str, attachment_types: object) -> str | None:
    """Apply the v20 cleanup rule to one body that contains an attribute key."""
    cleaned = typedstream.strip_archive_metadata(text)
    if cleaned in _ATTACHMENT_TYPE_WORDS:
        return f"[{cleaned}]" if cleaned in _attachment_families(attachment_types) else None
    return typedstream.strip_scavenged_length_prefix(cleaned) or None


def _migrate_v20_strip_attribute_key_tokens(conn: sqlite3.Connection) -> None:
    """Strip leaked archive metadata from bodies that mix it with real content.

    v19 blanked bodies that were only an attribute key; the same decoder bug
    also left keys inside longer bodies. For every body containing a
    case-sensitive ``_*kIM[A-Za-z]{1,64}AttributeName`` key:

    - remove each key, each ``at_<n>_<UUID>`` transfer GUID, and a bare UUID
      directly after a key; each removed run becomes one space, and
      whitespace/U+FFFC are trimmed at the ends (user text is otherwise kept);
    - nothing left: NULL, as in v19;
    - bracketed markers such as "[image]" stay, because that is what the
      current decoder stores for an attachment-only message;
    - a bare "image"/"video"/"audio" left alone becomes that marker when the
      row's ``attachment_types`` confirms it, else NULL;
    - otherwise keep the text, dropping a ``+<len>`` prefix only when the
      byte equals the remaining UTF-8 length.

    Bodies without a key are never touched. FTS follows through the update
    triggers, changed chats are queued for a chunk rebuild, and a rerun finds
    nothing to change.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if not {"text", "chat_id"} <= columns:
        return
    attachment_column = "attachment_types" if "attachment_types" in columns else "NULL"
    candidates = conn.execute(
        f"SELECT rowid,chat_id,text,{attachment_column} FROM messages "
        "WHERE text GLOB '*kIM*AttributeName*'"
    ).fetchall()
    updates: list[tuple[str | None, int]] = []
    chat_ids: set[int] = set()
    for rowid, chat_id, text, attachment_types in candidates:
        if not isinstance(text, str) or not typedstream.ATTRIBUTE_KEY_RE.search(text):
            continue
        repaired = _repaired_attribute_key_body(text, attachment_types)
        if repaired == text:
            continue
        updates.append((repaired, rowid))
        if type(chat_id) is int and chat_id > 0:
            chat_ids.add(chat_id)
    if not updates:
        return
    conn.executemany("UPDATE messages SET text=? WHERE rowid=?", updates)
    _queue_schema_upgrade_chats(conn, chat_ids)


# Exactly quote, space, "$" (the 0x24 = 36 length byte), then a UUID. A "$"
# glued to letters (structured blobs) or without the '" ' prefix is left alone.
_QUOTED_TRANSFER_GUID_RE = _re.compile(r'" \$' + typedstream.UUID_RE.pattern)
# Reference run form frozen by the migration goldens; the linear form below
# is what runs (see ``typedstream.token_run_pattern``).
_QUOTED_TRANSFER_GUID_RUN_RE = _re.compile(rf"(?:\s*{_QUOTED_TRANSFER_GUID_RE.pattern})+\s*")
_QUOTED_TRANSFER_GUID_LINEAR_RE = typedstream.token_run_pattern(_QUOTED_TRANSFER_GUID_RE.pattern)
# ASCII punctuation, whitespace, and U+FFFC; emoji and letters are content.
_MARKER_FILLER_RE = _re.compile(r"[\s\ufffc!-/:-@\[-`{-~]+")


def _repaired_transfer_guid_body(text: str, attachment_types: object) -> str | None:
    """Apply the v21 cleanup rule to one body holding a quoted transfer GUID."""
    remainder = _QUOTED_TRANSFER_GUID_LINEAR_RE.sub(" ", text).strip(typedstream.EDGE_FILLER)
    core = _MARKER_FILLER_RE.sub("", remainder)
    if core and core not in _ATTACHMENT_TYPE_WORDS:
        return remainder
    markers = message_types.attachment_marker_text(_attachment_mime_types(attachment_types))
    if markers:
        return markers
    return f"[{core}]" if core else None


def _migrate_v21_strip_quoted_transfer_guids(conn: sqlite3.Connection) -> None:
    """Strip leaked ``" $<UUID>`` transfer GUIDs from message bodies.

    The old scavenger stored a transfer GUID ("$" is its typedstream length
    byte, preceded by the archive bytes '" ') ahead of sync's own attachment
    marker, e.g. '" $<UUID> [image]'. For every body containing that exact
    token:

    - remove each token; each removed run becomes one space and whitespace/
      U+FFFC are trimmed at the ends;
    - if only attachment metadata remains (ignoring ASCII punctuation,
      brackets, whitespace, and U+FFFC: nothing, or exactly image/video/audio),
      store exactly what a sync stores today: the markers derived from the
      row's ``attachment_types`` (e.g. "[image]"), else the leftover type word
      as its marker, else NULL;
    - otherwise keep the remainder, e.g. 'See you at 5 [image]'.

    "$" followed by a UUID inside other text (no '" ' prefix) is never
    touched. FTS follows through the update triggers, changed chats are
    queued for a chunk rebuild, and a rerun finds nothing to change.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if not {"text", "chat_id"} <= columns:
        return
    attachment_column = "attachment_types" if "attachment_types" in columns else "NULL"
    candidates = conn.execute(
        f"SELECT rowid,chat_id,text,{attachment_column} FROM messages WHERE text GLOB '*\" $*'"
    ).fetchall()
    updates: list[tuple[str | None, int]] = []
    chat_ids: set[int] = set()
    for rowid, chat_id, text, attachment_types in candidates:
        if not isinstance(text, str) or not _QUOTED_TRANSFER_GUID_RE.search(text):
            continue
        repaired = _repaired_transfer_guid_body(text, attachment_types)
        if repaired == text:
            continue
        updates.append((repaired, rowid))
        if type(chat_id) is int and chat_id > 0:
            chat_ids.add(chat_id)
    if not updates:
        return
    conn.executemany("UPDATE messages SET text=? WHERE rowid=?", updates)
    _queue_schema_upgrade_chats(conn, chat_ids)


# ``WHERE`` clause of the partial index on tapbacks, frozen as the migration
# shipped it: a mirror that already ran v22 has exactly this text, and SQLite
# uses the index only for a query that implies it. ``message_types.tapback_sql``
# must keep producing it.
_V22_TAPBACK_INDEX_WHERE = (
    "associated_message_guid IS NOT NULL "
    "AND associated_message_type>=2000 AND associated_message_type<4000"
)


def _migrate_v22_tapback_count_index(conn: sqlite3.Connection) -> None:
    """Index tapbacks per chat so a message count need not read every row.

    A chat's visible message count is its row count (a covering index) minus
    its tapbacks (this partial index); see ``contacts._CHAT_MESSAGE_COUNT_SQL``.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_msg_chat_tapback ON messages(chat_id) "
        f"WHERE {_V22_TAPBACK_INDEX_WHERE}"
    )


def _migrate_v23_queue_four_participant_chats(conn: sqlite3.Connection) -> None:
    """Queue chats whose chunk headers say "and 1 others".

    A chat with four participants was summarized as "A, B, C, and 1 others";
    the label is now "and 1 other". The next sync's queued rebuild rewrites
    those chats' regenerable chunks. Existing entries are left untouched, so
    rerunning is a no-op.
    """
    has_chunks = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks'"
    ).fetchone()
    if has_chunks is None:
        return
    conn.execute(
        """
        INSERT OR IGNORE INTO chunk_rebuild_queue(chat_id,reason,queued_unix)
        SELECT chat_id,'schema_upgrade',?
        FROM chat_participants
        WHERE chat_id > 0 AND chat_id IN (SELECT chat_id FROM chunks)
        GROUP BY chat_id
        HAVING COUNT(*) = 4
        """,
        (_time.time(),),
    )


def _v24_repaired_reaction(
    text: str,
    sender_handle: str | None,
    *,
    is_from_me: bool,
    parent_unsent: bool,
) -> str:
    """Return a stored reaction with the right owner name and no unsent quote.

    Text that is not in the form sync renders, "NAME reacted (KIND) to: 'QUOTE'"
    or the same with "removed reaction", is returned unchanged.
    """
    sender = next(
        (
            name
            for name in (sender_handle, "Me", "Someone")
            if name and text.startswith((f"{name} reacted (", f"{name} removed reaction ("))
        ),
        None,
    )
    if sender is None:
        return text
    if is_from_me and sender == sender_handle:
        text = "Me" + text[len(sender) :]
    if parent_unsent:
        head, separator, _quote = text.partition(") to: ")
        text = f"{head})" if separator else text
    return text


def _migrate_v24_repair_reaction_text(conn: sqlite3.Connection) -> None:
    """Correct the sender and drop unsent text in stored reactions.

    In a direct chat Messages stores the other person's handle on the owner's
    own reactions, and sync named that person as the one who reacted. A
    reaction also quotes its parent, and the quote stayed when the parent was
    unsent. Reactions whose parent the mirror does not hold keep their quote.
    FTS follows through the update triggers, changed chats are queued for a
    chunk rebuild, and a rerun finds nothing to change.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
    if not {"guid", "text", "chat_id", "sender_handle", "is_from_me", "date_retracted"} <= columns:
        return
    unsent_guids = {
        row[0]
        for row in conn.execute(
            "SELECT guid FROM messages WHERE date_retracted>0 AND guid IS NOT NULL"
        )
    }
    updates: list[tuple[str, int]] = []
    chat_ids: set[int] = set()
    for rowid, chat_id, text, sender_handle, is_from_me, parent in conn.execute(
        "SELECT rowid,chat_id,text,sender_handle,is_from_me,associated_message_guid "
        f"FROM messages WHERE {_V22_TAPBACK_INDEX_WHERE} "
        "AND typeof(text)='text' AND typeof(associated_message_guid)='text'"
    ):
        # Apple may prefix the parent's GUID with a part number: "p:0/GUID".
        repaired = _v24_repaired_reaction(
            text,
            sender_handle,
            is_from_me=bool(is_from_me),
            parent_unsent=parent.rpartition("/")[2] in unsent_guids,
        )
        if repaired != text:
            updates.append((repaired, rowid))
            if chat_id is not None:
                chat_ids.add(chat_id)
    conn.executemany("UPDATE messages SET text=? WHERE rowid=?", updates)
    _queue_schema_upgrade_chats(conn, chat_ids)


_MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "extended message columns", _migrate_v1_extended_message_columns),
    (2, "FTS5 diacritic-folding tokenizer", _migrate_v2_fts_tokenizer),
    (3, "chat_participants junction table", _migrate_v3_chat_participants),
    (4, "source-aware contact aliases", _migrate_v4_contact_aliases),
    (5, "provider contact identity keys", _migrate_v5_contact_person_keys),
    (6, "structured attachment metadata", _migrate_v6_attachment_metadata),
    (7, "chunk query indexes", _migrate_v7_chunk_query_indexes),
    (8, "address-keyed contacts", _migrate_v8_address_keyed_contacts),
    (9, "durable action candidates", _migrate_v9_durable_action_candidates),
    (10, "action extraction snapshots", _migrate_v10_action_extraction_snapshots),
    (11, "action attempt states", _migrate_v11_action_attempt_states),
    (12, "durable chunk rebuild queue", _migrate_v12_chunk_rebuild_queue),
    (13, "ensure action_candidate_aliases", _migrate_v13_ensure_action_candidate_aliases),
    (14, "action change-tracking columns", _migrate_v14_action_change_columns),
    (15, "latest-message and preferred-alias indexes", _migrate_v15_query_indexes),
    (16, "chunk rebuild deletion floor", _migrate_v16_chunk_rebuild_deletion_floor),
    (17, "queue chats with duplicate chunks", _migrate_v17_queue_duplicate_chunk_chats),
    (18, "pending semantic vector deletions", _migrate_v18_pending_vector_deletions),
    (19, "blank leaked attribute-key bodies", _migrate_v19_blank_attribute_key_bodies),
    (20, "strip leaked archive metadata from bodies", _migrate_v20_strip_attribute_key_tokens),
    (21, "strip quoted transfer GUIDs from bodies", _migrate_v21_strip_quoted_transfer_guids),
    (22, "tapback count index", _migrate_v22_tapback_count_index),
    (23, "queue four-participant chats", _migrate_v23_queue_four_participant_chats),
    (24, "repair reaction senders and unsent quotes", _migrate_v24_repair_reaction_text),
]


_LATEST_SCHEMA_VERSION = _MIGRATIONS[-1][0]


class MirrorSchemaTooNewError(RuntimeError):
    """A newer version of the application already migrated this mirror."""

    def __init__(self) -> None:
        super().__init__("mirror schema is newer than this checkout; upgrade the application")


def _run_migrations(conn: sqlite3.Connection) -> None:
    latest = _LATEST_SCHEMA_VERSION
    # Read the stamp outside any write transaction first. A connection opened
    # while a sync holds its long IMMEDIATE transaction (the MCP server, the
    # action scanner) must not queue behind it just to learn that nothing is
    # pending, then fail with "database is locked" after the busy timeout.
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current > latest:
        raise MirrorSchemaTooNewError
    if current >= latest:
        return
    while True:
        conn.execute("BEGIN IMMEDIATE")
        # Re-read under the write lock: another process may have migrated
        # the mirror between the unlocked check and this point.
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > latest:
            conn.rollback()
            raise MirrorSchemaTooNewError
        pending = next(
            ((version, label, fn) for version, label, fn in _MIGRATIONS if version > current),
            None,
        )
        if pending is None:
            conn.commit()
            return
        version, label, fn = pending
        try:
            fn(conn)
            conn.execute(f"PRAGMA user_version = {version}")
            conn.commit()
            print(f"[db] migration v{version}: {label}", file=_sys.stderr)
        except BaseException as e:
            conn.rollback()
            print(
                f"[db] migration v{version} ({label}) FAILED ({type(e).__name__})",
                file=_sys.stderr,
            )
            raise


def queue_chunk_rebuilds(
    conn: sqlite3.Connection,
    chat_ids: Collection[int],
    *,
    reason: str,
) -> None:
    """Queue chat rebuilds in the caller's current SQLite transaction.

    A chat that is already queued keeps its deletion time; see
    :func:`chunk_rebuild_deletion_floors`.
    """
    if not _re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
        raise ValueError("chunk rebuild reason must be a bounded internal identifier")
    normalized = _positive_chat_ids(chat_ids)
    if not normalized:
        return
    queued_unix = _time.time()
    conn.executemany(
        """
        INSERT INTO chunk_rebuild_queue(chat_id,reason,queued_unix)
        VALUES(?,?,?)
        ON CONFLICT(chat_id) DO UPDATE SET
            reason=excluded.reason,
            queued_unix=MIN(chunk_rebuild_queue.queued_unix,excluded.queued_unix)
        """,
        ((chat_id, reason, queued_unix) for chat_id in normalized),
    )


def chunk_rebuild_deletion_floors(conn: sqlite3.Connection) -> dict[int, float]:
    """Return the deletion time an older version queued for each chat.

    Nothing writes one now: a removed message's chunk is deleted together
    with the message. Older versions left that chunk to the rebuild, so an
    entry one of them left behind still names a time whose chunk may hold
    deleted text.
    """
    return {
        int(row["chat_id"]): float(row["deleted_from_unix"])
        for row in conn.execute(
            "SELECT chat_id,deleted_from_unix FROM chunk_rebuild_queue "
            "WHERE deleted_from_unix IS NOT NULL ORDER BY chat_id"
        )
    }


def pending_chunk_rebuild_chat_ids(conn: sqlite3.Connection) -> list[int]:
    """Return queued chat IDs in deterministic order."""
    return [
        int(row["chat_id"])
        for row in conn.execute("SELECT chat_id FROM chunk_rebuild_queue ORDER BY chat_id")
    ]


def _positive_chat_ids(chat_ids: Iterable[object]) -> list[int]:
    """Return the distinct positive integer chat IDs, sorted; anything else is dropped."""
    return sorted({chat_id for chat_id in chat_ids if type(chat_id) is int and chat_id > 0})


def delete_chunk_rebuilds(
    conn: sqlite3.Connection,
    chat_ids: Collection[int],
) -> None:
    """Delete completed queue entries without committing the caller's work."""
    normalized = _positive_chat_ids(chat_ids)
    for batch in batched(normalized):
        placeholders = _sql_placeholders(batch)
        conn.execute(
            f"DELETE FROM chunk_rebuild_queue WHERE chat_id IN ({placeholders})",
            batch,
        )


def clear_chunk_rebuild_queue(conn: sqlite3.Connection) -> None:
    """Mark every queued rebuild complete in the caller's transaction."""
    conn.execute("DELETE FROM chunk_rebuild_queue")


def has_pending_chunk_rebuilds(conn: sqlite3.Connection) -> bool:
    """Return whether any durable derived-index work remains."""
    return conn.execute("SELECT 1 FROM chunk_rebuild_queue LIMIT 1").fetchone() is not None


# What FTS5's integrity check raises when index and content disagree.
_FTS_MISMATCH_ERROR_CODES = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_CORRUPT_VTAB})
# When the index was last compared with the messages, and by which SQLite.
_FTS_CHECK_KEY = "fts_content_check"


def fts_index_matches_messages(conn: sqlite3.Connection) -> bool:
    """Return whether the FTS index agrees with the message text it indexes.

    An index written by another SQLite version can disagree without any data
    being lost: the tokenizer's treatment of newly assigned code points
    changes between versions. The check runs in a savepoint, so it leaves no
    open transaction and persists nothing. It reads the whole index and
    needs the write lock; any error other than a mismatch (a locked
    database, for one) is raised, not reported as one.
    """
    conn.execute("SAVEPOINT fts_content_check")
    try:
        conn.execute("INSERT INTO messages_fts(messages_fts,rank) VALUES('integrity-check',1)")
    except sqlite3.DatabaseError as error:
        if error.sqlite_errorcode not in _FTS_MISMATCH_ERROR_CODES:
            raise
        return False
    finally:
        conn.execute("ROLLBACK TO fts_content_check")
        conn.execute("RELEASE fts_content_check")
    return True


def record_fts_check(conn: sqlite3.Connection) -> None:
    """Record, in the caller's transaction, that the index matches the messages now."""
    put_integration_state(conn, _FTS_CHECK_KEY, {"sqlite": sqlite3.sqlite_version})


def fts_check_age(conn: sqlite3.Connection) -> float | None:
    """Return seconds since the index was found to match under this SQLite library.

    ``None`` when it never was, or when another SQLite version did the
    comparison: its verdict says nothing about how this one reads the index.
    """
    try:
        row = get_integration_state_row(conn, _FTS_CHECK_KEY)
    except ValueError:
        return None
    if row is None:
        return None
    state, checked_unix = row
    if not isinstance(state, dict) or state.get("sqlite") != sqlite3.sqlite_version:
        return None
    return _time.time() - checked_unix


def rebuild_fts(conn: sqlite3.Connection, *, commit: bool = True) -> None:
    """Rebuild the FTS5 index from scratch. Raises on failure.

    An index just built from the messages matches them, so the check is
    recorded with it and the next sync does not compare the two again.
    ``commit=False`` leaves the rebuild in the caller's open transaction, to
    be committed or rolled back with the rest of its work.
    """
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    record_fts_check(conn)
    if commit:
        conn.commit()


MESSAGE_COLUMNS = (
    "rowid",
    "guid",
    "date_apple",
    "date_unix",
    "sender_handle",
    "is_from_me",
    "text",
    "chat_id",
    "service",
    "date_edited",
    "date_retracted",
    "associated_message_guid",
    "associated_message_type",
    "expressive_send_style_id",
    "attachment_types",
)

# On ``rowid`` conflict every other column is overwritten.
_UPSERT_MESSAGE_SQL = (
    f"INSERT INTO messages ({', '.join(MESSAGE_COLUMNS)}) "
    f"VALUES ({', '.join(f':{column}' for column in MESSAGE_COLUMNS)}) "
    "ON CONFLICT(rowid) DO UPDATE SET "
    + ", ".join(f"{column} = excluded.{column}" for column in MESSAGE_COLUMNS[1:])
)


def _normalize_message(row: dict[str, Any]) -> dict[str, Any]:
    if row.get("rowid") is None:
        raise ValueError("message rowid is required")
    return {col: row.get(col) for col in MESSAGE_COLUMNS}


def upsert_messages(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    """Insert or update messages in the mirror.

    On ``rowid`` conflict, ALL non-key columns are updated so a source-side
    edit (text rewrite, service SMS→iMessage, chat re-association, etc.)
    propagates into the mirror.
    """
    if not rows:
        return
    conn.executemany(_UPSERT_MESSAGE_SQL, (_normalize_message(r) for r in rows))


def delete_messages(conn: sqlite3.Connection, rowids: list[int]) -> int:
    """Remove messages and their FTS entries, scrubbing derived action text."""
    if not rowids:
        return 0
    total = 0
    for batch in batched(rowids):
        placeholders = _sql_placeholders(batch)
        _redact_action_payloads(
            conn,
            f"trigger_rowid IN ({placeholders})",
            batch,
        )
        cur = conn.execute(f"DELETE FROM messages WHERE rowid IN ({placeholders})", batch)
        total += cur.rowcount
    return total


def redact_action_payloads_before(
    conn: sqlite3.Connection,
    cutoff_unix: float,
) -> int:
    """Scrub action text derived from messages older than a retention cutoff."""
    return _redact_action_payloads(
        conn,
        "trigger_rowid IN (SELECT rowid FROM messages WHERE date_unix < ?)",
        (cutoff_unix,),
    )


def _redact_action_payloads(
    conn: sqlite3.Connection,
    trigger_predicate: str,
    parameters: Collection[Any],
) -> int:
    """Retain idempotency metadata while removing source-derived private text.

    Candidate keys, extraction snapshots, and external IDs are deliberately
    retained so a deleted source message cannot recreate an already attempted
    action. Any unresolved row becomes manual-review-only because its payload
    is no longer available for a safe retry.
    """
    cursor = conn.execute(
        f"""
        UPDATE action_log
        SET payload_json = NULL,
            status = CASE
                WHEN status IN ('reserved', 'attempting', 'pending')
                THEN 'needs_review'
                ELSE status
            END,
            updated_unix = ?
        WHERE {trigger_predicate}
          AND (
              payload_json IS NOT NULL
              OR status IN ('reserved', 'attempting', 'pending')
          )
        """,
        (_time.time(), *parameters),
    )
    return cursor.rowcount


# Merge rules for ``upsert_contact``: a real name replaces a placeholder
# (address, NULL, or empty) and is otherwise kept; the lowest known source
# handle ROWID wins. Both expressions reference ``contacts`` and ``excluded``.
_CONTACT_DISPLAY_NAME_MERGE_SQL = """CASE
    WHEN excluded.display_name != excluded.address
         AND (contacts.display_name = contacts.address
              OR contacts.display_name IS NULL
              OR contacts.display_name = '')
    THEN excluded.display_name
    ELSE COALESCE(contacts.display_name, excluded.display_name)
END"""
_CONTACT_HANDLE_ID_MERGE_SQL = """CASE
    WHEN excluded.handle_id IS NULL THEN contacts.handle_id
    WHEN contacts.handle_id IS NULL THEN excluded.handle_id
    ELSE MIN(contacts.handle_id, excluded.handle_id)
END"""


def upsert_contact(
    conn: sqlite3.Connection,
    address: str,
    display_name: str,
    handle_id: int | None = None,
) -> None:
    """Insert/update a contact without inventing source handle IDs.

    An address reachable through several source handles (iMessage and SMS)
    keeps its lowest handle ROWID, so the stored ``handle_id`` is the same
    whichever handle a sync processes last. The upsert writes nothing when
    the row would not change, so a routine sync leaves unchanged contacts
    untouched.
    """
    address = str(address or "").strip()
    if not address:
        raise ValueError("contact address must be non-empty")
    display_name = str(display_name or "").strip() or address
    if handle_id is not None:
        if isinstance(handle_id, bool):
            raise ValueError("contact handle_id must be an integer")
        handle_id = int(handle_id)
        # A source ROWID can move to a corrected address. Release any stale
        # association first so the partial unique index cannot block repair.
        conn.execute(
            "UPDATE contacts SET handle_id=NULL WHERE handle_id=? AND address<>?",
            (handle_id, address),
        )
    conn.execute(
        f"""
        INSERT INTO contacts (address, display_name, handle_id)
        VALUES (?, ?, ?)
        ON CONFLICT(address) DO UPDATE SET
            display_name = {_CONTACT_DISPLAY_NAME_MERGE_SQL},
            handle_id    = {_CONTACT_HANDLE_ID_MERGE_SQL}
        WHERE contacts.display_name IS NOT {_CONTACT_DISPLAY_NAME_MERGE_SQL}
           OR contacts.handle_id IS NOT {_CONTACT_HANDLE_ID_MERGE_SQL}
    """,
        (address, display_name, handle_id),
    )


def upsert_contacts(
    conn: sqlite3.Connection, handles: Iterable[tuple[str, str, int | None]]
) -> None:
    """Run ``upsert_contact`` for each ``(address, display_name, handle_id)``.

    A sync offers every source handle again on every run, and almost none of
    them can change its row. Those are recognized from one read of the
    stored rows and cost no statement: the row has the offered handle ID (or
    none is offered) and either a real name, which an upsert never replaces,
    or a placeholder that the offered name would not replace either.
    """
    stored_rows = conn.execute(
        f"SELECT address,handle_id,{named_contact_sql()} AS named,"
        "display_name IS NOT NULL AS has_name FROM contacts LIMIT ?",
        (config.MIRROR_CONTACT_MAX_ROWS + 1,),
    ).fetchall()
    if len(stored_rows) > config.MIRROR_CONTACT_MAX_ROWS:
        raise RuntimeError("contact snapshot exceeds the mirror contact row limit")
    stored = {
        row["address"]: (row["handle_id"], bool(row["named"]), bool(row["has_name"]))
        for row in stored_rows
    }
    handle_owners = {
        row["handle_id"]: row["address"] for row in stored_rows if row["handle_id"] is not None
    }
    # Handle IDs an upsert below may have taken away from another address,
    # whose stored row is then no longer what was read.
    moved_handle_ids: set[int] = set()
    for address, display_name, handle_id in handles:
        state = stored.get(address)
        if state is not None and address == address.strip():
            stored_handle_id, named, has_name = state
            same_handle = handle_id is None or (
                type(handle_id) is int
                and stored_handle_id is not None
                and handle_id >= stored_handle_id
                and handle_id not in moved_handle_ids
                and handle_owners.get(handle_id) in (None, address)
            )
            offers_no_name = (display_name or "").strip() in ("", address)
            if same_handle and (named or (has_name and offers_no_name)):
                continue
        upsert_contact(conn, address, display_name, handle_id)
        stripped = address.strip()
        stored.pop(stripped, None)
        if handle_id is not None:
            moved_handle_ids.add(handle_id)
            handle_owners[handle_id] = stripped


def upsert_chat(
    conn: sqlite3.Connection, chat_id: int, guid: str, display_name: str, participants: str
) -> None:
    """Upsert a chat and rebuild its ``chat_participants`` rows.

    ``participants`` is the raw comma-joined string we store on ``chats``
    for display purposes; the junction rows derived from it power
    contact-filter queries with correct handle-exact semantics.
    """
    conn.execute(
        """
        INSERT INTO chats (chat_id, guid, display_name, participants)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            guid         = excluded.guid,
            display_name = excluded.display_name,
            participants = excluded.participants
    """,
        (chat_id, guid, display_name, participants),
    )

    # Rebuild junction for this chat. Participant sets change when someone
    # is added/removed from a group; safest to recompute, not merge.
    conn.execute("DELETE FROM chat_participants WHERE chat_id = ?", (chat_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO chat_participants(chat_id, handle) VALUES (?, ?)",
        ((chat_id, handle) for handle in _split_handles(participants)),
    )


def named_contact_sql(alias: str = "") -> str:
    """Return the SQL predicate for a ``contacts`` row that has a real name.

    A display name equal to the address is a placeholder, not a name.
    ``alias`` is the ``contacts`` table alias the predicate applies to.
    """
    prefix = f"{alias}." if alias else ""
    name = f"{prefix}display_name"
    return f"({name} IS NOT NULL AND {name}!='' AND {name}!={prefix}address)"


def chat_participant_count_sql(chat_id_sql: str) -> str:
    """Return the SQL counting the participants of the chat ``chat_id_sql`` names.

    ``chat_id_sql`` is a column reference such as ``cp.chat_id``, never a
    value. ``=1`` is a one-on-one chat and ``>1`` a group, wherever a query
    draws that line.
    """
    return f"(SELECT COUNT(*) FROM chat_participants counted WHERE counted.chat_id={chat_id_sql})"


def chats_with_handles(
    conn: sqlite3.Connection,
    handles: list[str],
    scope: str = "all",
) -> list[int]:
    """Return chat_ids that include any handle, optionally by thread scope.

    Uses the junction table so matches are handle-exact (no substring
    false positives from ``participants LIKE '%+15551212%'`` matching
    ``+15551212345``).
    """
    if not handles:
        return []
    scope_clause = ""
    if scope == "direct":
        scope_clause = f"AND {chat_participant_count_sql('cp.chat_id')}=1"
    elif scope == "groups":
        scope_clause = f"AND {chat_participant_count_sql('cp.chat_id')}>1"
    elif scope != "all":
        raise ValueError("scope must be 'direct', 'groups', or 'all'")
    chat_ids: set[int] = set()
    unique_handles = sorted({handle for handle in handles if handle})
    for batch in batched(unique_handles):
        placeholders = _sql_placeholders(batch)
        rows = conn.execute(
            f"SELECT DISTINCT cp.chat_id FROM chat_participants cp "
            f"WHERE cp.handle IN ({placeholders}) {scope_clause}",
            batch,
        ).fetchall()
        chat_ids.update(int(row[0]) for row in rows)
    return sorted(chat_ids)


def chats_showing_handles(conn: sqlite3.Connection, handles: Collection[str]) -> list[int]:
    """Return every chat whose chunks print the name of one of ``handles``.

    A chunk names its senders as well as the participants, and someone who
    left a group is still a sender there but no longer a participant.
    """
    chat_ids = set(chats_with_handles(conn, sorted(handles)))
    for batch in batched(sorted(handles)):
        chat_ids.update(
            int(row[0])
            for row in conn.execute(
                "SELECT DISTINCT chat_id FROM messages "
                f"WHERE chat_id IS NOT NULL AND sender_handle IN ({_sql_placeholders(batch)})",
                batch,
            )
        )
    return sorted(chat_ids)


_UPSERT_CHUNK_SQL = """
    INSERT INTO chunks (chunk_id, chat_id, chunk_index,
                        start_date_unix, end_date_unix,
                        participants, document, embedded)
    VALUES (:chunk_id, :chat_id, :chunk_index,
            :start_date_unix, :end_date_unix,
            :participants, :document, 0)
    ON CONFLICT(chunk_id) DO UPDATE SET
        document        = excluded.document,
        chat_id         = excluded.chat_id,
        chunk_index     = excluded.chunk_index,
        start_date_unix = excluded.start_date_unix,
        end_date_unix   = excluded.end_date_unix,
        participants    = excluded.participants,
        embedded        = 0
    WHERE excluded.document IS NOT chunks.document
       OR excluded.chat_id IS NOT chunks.chat_id
       OR excluded.chunk_index IS NOT chunks.chunk_index
       OR excluded.start_date_unix IS NOT chunks.start_date_unix
       OR excluded.end_date_unix IS NOT chunks.end_date_unix
       OR excluded.participants IS NOT chunks.participants
"""


def upsert_chunks(conn: sqlite3.Connection, chunks: list[dict[str, Any]]) -> int:
    """Insert or update chunks; return rows inserted or changed.

    An identical chunk is left untouched (keeping ``embedded``), so no-op
    syncs neither rewrite rows nor trigger paid re-embedding.
    """
    if not chunks:
        return 0
    return max(0, conn.executemany(_UPSERT_CHUNK_SQL, chunks).rowcount)


def queue_vector_deletions(conn: sqlite3.Connection, chunk_ids: Collection[str]) -> None:
    """Durably record removed chunks whose semantic vectors must be deleted."""
    queued_unix = _time.time()
    conn.executemany(
        "INSERT OR IGNORE INTO semantic_pending_deletions(chunk_id,queued_unix) VALUES(?,?)",
        ((chunk_id, queued_unix) for chunk_id in sorted(set(chunk_ids))),
    )


def has_pending_vector_deletions(conn: sqlite3.Connection) -> bool:
    """Return whether removed chunks still await semantic-vector deletion."""
    return conn.execute("SELECT 1 FROM semantic_pending_deletions LIMIT 1").fetchone() is not None


def doomed_vector_deletions(conn: sqlite3.Connection, chunk_ids: Collection[str]) -> list[str]:
    """Return which of ``chunk_ids`` are queued for deletion and no longer live.

    A queued ID that was re-created has identical content, so its vector is
    still valid and is left out. Callers pass one bounded batch of stored
    IDs at a time, so the queue itself is never loaded into memory.
    """
    ordered = sorted(set(chunk_ids))
    doomed: list[str] = []
    for batch in batched(ordered):
        doomed.extend(
            str(row[0])
            for row in conn.execute(
                "SELECT p.chunk_id FROM semantic_pending_deletions p "
                f"WHERE p.chunk_id IN ({_sql_placeholders(batch)}) "
                "AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.chunk_id=p.chunk_id) "
                "ORDER BY p.chunk_id",
                batch,
            )
        )
    return doomed


def clear_all_vector_deletions(conn: sqlite3.Connection) -> None:
    """Forget every queued vector deletion (drained, or the store was replaced)."""
    conn.execute("DELETE FROM semantic_pending_deletions")


def get_unembedded_chunks(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """Return one bounded, deterministic batch of pending chunks."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("unembedded chunk limit must be a positive integer")
    return conn.execute(
        "SELECT * FROM chunks WHERE embedded = 0 ORDER BY chat_id, chunk_index LIMIT ?",
        (limit,),
    ).fetchall()


# Chunk and message times are copied from the same float; the tolerance only
# absorbs representation noise.
CHUNK_TIME_TOLERANCE_SECONDS = 1e-6
# True when a mirrored message of chunk ``c``'s chat lies inside the chunk's
# time span, so a rebuild can regenerate it. Chunks where this is false are
# kept history: rebuilds preserve them and --rebuild-local-index refuses to
# drop them. Needs the chunk alias ``c``; bind ``CHUNK_SPAN_PARAMS``.
CHUNK_HAS_MIRRORED_MESSAGE_SQL = """EXISTS (
    SELECT 1 FROM messages m
    WHERE m.chat_id=c.chat_id
      AND m.date_unix BETWEEN c.start_date_unix - ? AND c.end_date_unix + ?
)"""
CHUNK_SPAN_PARAMS = (CHUNK_TIME_TOLERANCE_SECONDS, CHUNK_TIME_TOLERANCE_SECONDS)


def count_unregenerable_chunks(conn: sqlite3.Connection) -> int:
    """Count chunks no mirrored message can regenerate (kept history)."""
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM chunks c WHERE NOT {CHUNK_HAS_MIRRORED_MESSAGE_SQL}",
            CHUNK_SPAN_PARAMS,
        ).fetchone()[0]
    )


def mark_chunks_embedded(conn: sqlite3.Connection, chunk_ids: list[str]) -> None:
    """Flag the given chunks as having current vectors in the semantic store."""
    if not chunk_ids:
        return
    unique_ids = sorted(set(chunk_ids))
    for batch in batched(unique_ids):
        placeholders = _sql_placeholders(batch)
        conn.execute(
            f"UPDATE chunks SET embedded = 1 WHERE chunk_id IN ({placeholders})",
            batch,
        )
    conn.commit()


def get_contact_names(conn: sqlite3.Connection, addresses: list[str]) -> dict[str, str]:
    """Return ``{address: display_name}`` for every given address, in batches.

    An address with no contact row, or whose display name is just the
    address, maps to itself.
    """
    if not addresses:
        return {}
    unique = sorted({a for a in addresses if a})
    if not unique:
        return {}
    out = {a: a for a in unique}
    for batch in batched(unique):
        placeholders = _sql_placeholders(batch)
        rows = conn.execute(
            f"SELECT address,substr(display_name,1,512) AS display_name "
            f"FROM contacts WHERE address IN ({placeholders})",
            batch,
        ).fetchall()
        for row in rows:
            if row["display_name"] and row["display_name"] != row["address"]:
                out[row["address"]] = row["display_name"]
    return out


def iter_bounded_contact_rows(
    conn: sqlite3.Connection,
    *,
    resolved_only: bool = False,
) -> Iterator[tuple[str, str | None]]:
    """Stream a complete, explicitly bounded mirror-contact snapshot."""
    row_limit = config.MIRROR_CONTACT_MAX_ROWS
    field_limit = config.MIRROR_CONTACT_MAX_FIELD_CHARS
    cursor = conn.execute(
        """
        SELECT typeof(address) AS address_type,
               typeof(display_name) AS display_name_type,
               substr(address,1,?) AS address,
               substr(display_name,1,?) AS display_name,
               length(address) AS address_chars,
               length(display_name) AS display_name_chars
        FROM contacts
        ORDER BY address
        LIMIT ?
        """,
        (field_limit + 1, field_limit + 1, row_limit + 1),
    )
    for index, row in enumerate(cursor):
        if index >= row_limit:
            raise RuntimeError("contact snapshot exceeds the mirror contact row limit")
        if (
            row["address_type"] != "text"
            or not isinstance(row["address"], str)
            or not row["address"]
            or int(row["address_chars"]) > field_limit
        ):
            raise RuntimeError("contact snapshot contains an invalid address")
        display_name = row["display_name"]
        if (
            row["display_name_type"] not in {"null", "text"}
            or (display_name is not None and not isinstance(display_name, str))
            or (
                row["display_name_chars"] is not None
                and int(row["display_name_chars"]) > field_limit
            )
        ):
            raise RuntimeError("contact snapshot contains an invalid display name")
        if resolved_only and (not display_name or display_name == row["address"]):
            continue
        yield row["address"], display_name


# Apostrophe forms dropped by ``fold_name`` so "O'Hara" and "O’Hara" agree.
_NAME_APOSTROPHES = frozenset("'\u2019\u2018\u02bc`\u00b4")
# The same folding for ASCII, as one ``str.translate`` table: most names are
# plain ASCII, and folding runs once per stored name in a contact lookup.
_ASCII_NAME_FOLD = {
    code: None
    if chr(code) in _NAME_APOSTROPHES
    else chr(code).lower()
    if chr(code).isalnum()
    else " "
    for code in range(128)
}


def fold_name(value: str) -> str:
    """Return the comparison form of a person's name.

    Case, Latin accents, apostrophe style, punctuation, and spacing are
    ignored, so ``"José O’Hara-Sample"`` and ``"jose ohara sample"`` compare
    equal. The result is words joined by single spaces; it is never shown to
    a user or stored as a display name. A value with no letter or digit (an
    emoji-only name) has nothing to fold and is returned trimmed and
    casefolded, so such names still compare equal to themselves.
    """
    if value.isascii():
        folded = value.translate(_ASCII_NAME_FOLD)
    else:
        text = _unicodedata.normalize("NFKD", value)
        text = "".join(ch for ch in text if not "\u0300" <= ch <= "\u036f")
        text = _unicodedata.normalize("NFKC", text).casefold()
        folded = "".join(
            ch if _unicodedata.category(ch)[0] in "LMN" else " "
            for ch in text
            # Variation selectors only style the preceding symbol ("❤" +
            # U+FE0F); kept, one would survive on its own as a word.
            if ch not in _NAME_APOSTROPHES and not "\ufe00" <= ch <= "\ufe0f"
        )
    return " ".join(folded.split()) or " ".join(value.split()).casefold()


_PHONE_RE = _re.compile(r"\D")
_ASCII_LETTER_RE = _re.compile(r"[A-Za-z]")
_PHONE_EXTENSION_RE = _re.compile(
    r"(?i)(?:[,;]+\s*\d+|(?:\bext\.?|\bextension|#|\bx)\s*\d+)(?=\s*(?:\([^)]*\)|\b[A-Za-z]+\b)?\s*$)"
)
# Fewest digits treated as a phone number; shorter values are service codes.
PHONE_MIN_DIGITS = 7
# Longest text handed to the phone parser. A real number with its formatting
# and extension is far shorter; anything longer is free text.
_PHONE_PARSE_MAX_CHARS = 64
# International dialling prefixes read whatever the default region is: "00"
# (the ITU recommendation, used by most countries) and "011" (North America).
# The parser itself only knows the prefix of the region it is given.
_INTERNATIONAL_PREFIXES = ("00", "011")
# Distinct (text, region) parses kept. A parse is slow, and sync normalizes
# the same few handles once per message.
_PHONE_CACHE_SIZE = 8192


def phone_digits(value: str) -> str:
    """Return only the decimal digits of ``value``."""
    return _PHONE_RE.sub("", value)


def address_key(address: str) -> str:
    """Return the comparison key for one handle: lowercase email or normalized phone."""
    return address.lower() if "@" in address else normalize_phone(address)


def normalize_phone(phone: str) -> str:
    """Return the form of a phone number that compares equal to its handle.

    Messages stores handles as E.164 (``+15551234567``), so an address-book
    number has to reach the same text to be matched to one. In order:

    1. An email address, or a value with fewer than ``PHONE_MIN_DIGITS``
       digits (service codes, masked values), is returned as trimmed text.
    2. Anything else is read as a phone number written the way it is dialled
       in ``config.DEFAULT_REGION``: ``07700 900123`` is ``+447700900123``
       when the region is GB. A number written with ``+``, or with the
       international prefix ``00`` or ``011``, carries its own country code
       and reads the same in every region. Trunk zeros (``+44 (0)7700…``)
       and extensions (``x89``, ``,,123``) are dropped.
    3. A value that cannot be read as one complete number (wrong length for
       its country, an unknown country code, text over
       ``_PHONE_PARSE_MAX_CHARS``) becomes ``+<digits>``. Letters are a label,
       never keypad digits.

    Never raises for any text. The result is a comparison key: do not show
    it to a user or store it in place of the handle.
    """
    text = phone.strip()
    if "@" in text:
        return text
    digits = phone_digits(text)
    if len(digits) < PHONE_MIN_DIGITS:
        return text
    if len(text) <= _PHONE_PARSE_MAX_CHARS:
        e164 = _parse_phone(text, config.DEFAULT_REGION)
        if e164 is not None:
            return e164
    return f"+{digits}"


@_functools.lru_cache(maxsize=_PHONE_CACHE_SIZE)
def _parse_phone(text: str, region: str) -> str | None:
    """Return ``text`` as E.164 when it reads as one complete number, else None.

    "Complete" is the library's length check and nothing stricter: the number
    has a length a full national number can have in its country. Validity is
    deliberately not required, because it tracks which ranges are assigned
    today (the reserved 555 and 07700 900xxx ranges are not), and a
    local-only length is refused, because a number without its area code can
    never equal a handle and would let ``12345`` become ``+4412345``.
    """
    # Imported on first use: the MCP server and local search start without it.
    import phonenumbers

    # The parser reads three or more letters as keypad digits, so a label
    # ("555-123-4567 cell") is removed first instead of adding digits. The
    # regex only spares most numbers the slower library check.
    if _ASCII_LETTER_RE.search(text) and phonenumbers.is_alpha_number(text):
        text = _PHONE_EXTENSION_RE.sub("", text)
        text = _ASCII_LETTER_RE.sub("", text)
    candidates = [text]
    candidates.extend(
        "+" + text[len(prefix) :] for prefix in _INTERNATIONAL_PREFIXES if text.startswith(prefix)
    )
    for candidate in candidates:
        try:
            number = phonenumbers.parse(candidate, region)
        except phonenumbers.NumberParseException:
            continue
        possible = phonenumbers.is_possible_number_with_reason(number)
        if possible == phonenumbers.ValidationResult.IS_POSSIBLE:
            e164: str = phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
            return e164
    return None


# TTL cache for Google contacts. Lock it because sync/library callers can run
# on different threads; MCP request handlers themselves stay mirror-only.
_GOOGLE_CACHE_TTL: float = 300.0
_google_contacts_lock = _threading.Lock()


@_dataclasses.dataclass(frozen=True, slots=True)
class ContactCard:
    """One contact record as a provider stores it.

    ``key`` identifies the record: ``apple:<source dir>:<Z_PK>`` or
    ``google:<resourceName>``. ``addresses`` are its phone numbers and
    emails as distinct comparison keys (``address_key``). ``nicknames`` are
    extra searchable aliases and never become a display name. Names and
    nicknames are non-empty and trimmed.
    """

    key: str
    name: str
    addresses: tuple[str, ...]
    nicknames: tuple[str, ...] = ()


@_dataclasses.dataclass(frozen=True, slots=True)
class ProviderSnapshot:
    """Everything one contact provider returned in one refresh attempt.

    ``ok`` is false when the provider could not be read; the aliases stored
    from its last good read then stay current. A successful read of an empty
    address book is ``ok=True`` with no cards and retires those aliases.
    ``complete`` is false for a successful read that covers only part of the
    address book: its names are stored, but nothing it omits is retired.
    """

    cards: tuple[ContactCard, ...] = ()
    ok: bool = False
    complete: bool = True

    @classmethod
    def from_apple_phone_names(cls, names: Mapping[str, str]) -> ProviderSnapshot:
        """Build the AppleScript fallback's snapshot from ``{phone: name}`` pairs.

        The fallback reports no record IDs, emails, or nicknames: every phone
        becomes its own record and the snapshot is not ``complete``.
        """
        by_key: dict[str, str] = {}
        for phone, raw_name in names.items():
            name = raw_name.strip()
            if name:
                by_key[address_key(phone)] = name
        cards = [
            ContactCard(key=f"apple:{key}", name=name, addresses=(key,))
            for key, name in by_key.items()
        ]
        return cls(tuple(cards), ok=True, complete=False)

    @property
    def address_count(self) -> int:
        """Return how many distinct addresses the cards carry."""
        return len({address for card in self.cards for address in card.addresses})


# The cached Google snapshot. ``_google_contacts_ts == 0`` means none yet.
_google_contacts_cache: ProviderSnapshot = ProviderSnapshot()
_google_contacts_ts: float = 0.0


# Limits on one read of either provider: how many people (Google) or address
# rows (Apple) it may return, and the UTF-8 size of any one text field.
_PROVIDER_CONTACT_MAX_ITEMS = 100_000
_PROVIDER_CONTACT_FIELD_MAX_BYTES = 16 * 1024

_GOOGLE_CONTACTS_PAGE_SIZE = 1000  # max permitted by People API
_GOOGLE_CONTACTS_MAX_PAGES = 100
_GOOGLE_CONTACTS_MAX_VALUES_PER_PERSON = 100
_GOOGLE_CONTACTS_MAX_RUNTIME_SECONDS = 120.0


def _contact_field_too_long(value: str) -> bool:
    """Whether one provider text field exceeds the byte limit."""
    return len(value.encode("utf-8")) > _PROVIDER_CONTACT_FIELD_MAX_BYTES


# Malformed responses plus every API-call failure: HttpError, the
# runtime-deadline TimeoutError (an OSError), and offline/refresh failures
# that are not OSError subclasses.
_GOOGLE_PEOPLE_ERRORS: tuple[type[Exception], ...] = (
    AttributeError,
    TypeError,
    ValueError,
    *google_api.API_CALL_ERRORS,
)


def _google_contact_text(value: object, *, field: str) -> str:
    """Validate and byte-bound one People API string field."""
    if not isinstance(value, str):
        raise TypeError(f"Google People {field} was not text")
    if _contact_field_too_long(value):
        raise ValueError(f"Google People {field} exceeded its byte limit")
    return value.strip()


def _google_contact_values(person: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """Return one bounded array of People API value objects."""
    values = person.get(key) or []
    if not isinstance(values, list):
        raise TypeError(f"Google People {key} was not a list")
    if len(values) > _GOOGLE_CONTACTS_MAX_VALUES_PER_PERSON:
        raise ValueError(f"Google People {key} exceeded its item limit")
    if not all(isinstance(value, dict) for value in values):
        raise TypeError(f"Google People {key} contained a non-object")
    return values


def _google_contact_card(person: dict[str, Any]) -> ContactCard | None:
    """Validate one People API person; None when it has no name or no address."""
    names = _google_contact_values(person, "names")
    nicknames = _google_contact_values(person, "nicknames")
    phones = _google_contact_values(person, "phoneNumbers")
    emails = _google_contact_values(person, "emailAddresses")
    if not names or (not phones and not emails):
        return None
    name = _google_contact_text(names[0].get("displayName", ""), field="display name")
    resource_name = _google_contact_text(
        person.get("resourceName") or "",
        field="resource name",
    )
    if not name:
        return None
    addresses: list[str] = []
    for values, field, normalize in (
        (phones, "phone", normalize_phone),
        (emails, "email", str.lower),
    ):
        for value in values:
            raw = _google_contact_text(value.get("value", ""), field=field)
            if raw:
                addresses.append(normalize(raw))
    if not addresses:
        return None
    aliases = [
        _google_contact_text(value.get("value", ""), field="nickname") for value in nicknames
    ]
    fallback_key = f"{min(addresses)}:{fold_name(name) or name.casefold()}"
    return ContactCard(
        # Every real People record has a resourceName; without one the record
        # is still one person, keyed by its lowest address and folded name.
        key=f"google:{resource_name or fallback_key}",
        name=name,
        addresses=tuple(dict.fromkeys(addresses)),
        nicknames=tuple(dict.fromkeys(alias for alias in aliases if alias)),
    )


def _load_google_contacts() -> ProviderSnapshot:
    """Load Google contacts without ever starting an OAuth browser flow.

    Uses only the project's explicitly configured People API credentials.
    The snapshot is cached for five minutes, including an empty or failed one.
    """
    global _google_contacts_cache, _google_contacts_ts
    with _google_contacts_lock:
        if _google_contacts_ts > 0 and _time.time() - _google_contacts_ts < _GOOGLE_CACHE_TTL:
            return _google_contacts_cache

        cards: list[ContactCard] = []
        deadline = _time.monotonic() + _GOOGLE_CONTACTS_MAX_RUNTIME_SECONDS
        people_count = 0
        # Resolved per call: tests reload ``google_api``, replacing the class.
        refresh_errors: tuple[type[Exception], ...] = (
            google_api.GoogleAuthError,
            *_GOOGLE_PEOPLE_ERRORS,
        )
        try:
            service = google_api.get_people_service(interactive=False)
            request = (
                service.people()
                .connections()
                .list(
                    resourceName="people/me",
                    personFields="names,nicknames,phoneNumbers,emailAddresses",
                    pageSize=_GOOGLE_CONTACTS_PAGE_SIZE,
                )
            )
            page_count = 0
            while request is not None:
                if _time.monotonic() >= deadline:
                    raise TimeoutError("Google People refresh exceeded its runtime limit")
                page_count += 1
                if page_count > _GOOGLE_CONTACTS_MAX_PAGES:
                    raise ValueError("Google People response exceeded page limit")
                response = request.execute()
                if _time.monotonic() >= deadline:
                    raise TimeoutError("Google People refresh exceeded its runtime limit")
                if not isinstance(response, dict):
                    raise TypeError("Google People response was not an object")
                people = response.get("connections", [])
                if not isinstance(people, list):
                    raise TypeError("Google People connections was not a list")
                if len(people) > _GOOGLE_CONTACTS_PAGE_SIZE:
                    raise ValueError("Google People page exceeded its item limit")
                for person in people:
                    if not isinstance(person, dict):
                        raise TypeError("Google People connection was not an object")
                    people_count += 1
                    if people_count > _PROVIDER_CONTACT_MAX_ITEMS:
                        raise ValueError("Google People response exceeded its item limit")
                    card = _google_contact_card(person)
                    if card is not None:
                        cards.append(card)
                request = (
                    service.people()
                    .connections()
                    .list_next(
                        request,
                        response,
                    )
                )
        except refresh_errors as e:
            outcome = "unavailable" if isinstance(e, google_api.GoogleAuthError) else "failed"
            print(f"Google People API {outcome} ({type(e).__name__})", file=_sys.stderr)
            _google_contacts_cache = ProviderSnapshot()
        else:
            _google_contacts_cache = ProviderSnapshot(tuple(cards), ok=True)
        _google_contacts_ts = _time.time()
        return _google_contacts_cache


_APPLE_CONTACTS_SCRIPT = """\
tell application "Contacts"
    set resultList to {}
    repeat with p in (get every person)
        try
            set pname to name of p
            set pphones to value of every phone of p
            repeat with ph in pphones
                if ph is not "" then
                    set end of resultList to ph & "|" & pname
                end if
            end repeat
        end try
    end repeat
    set AppleScript's text item delimiters to linefeed
    return resultList as text
end tell
"""
_OSASCRIPT = "/usr/bin/osascript"
_APPLE_ADDRESSBOOK_ROOT = Path("~/Library/Application Support/AddressBook/Sources").expanduser()
_APPLE_ADDRESSBOOK_DB_GLOB = "AddressBook-v*.abcddb"
_APPLE_CONTACT_DB_MAX_FILES = 256
_APPLE_CONTACT_SEPARATOR_RE = _re.compile(r",\s+(?=[+(\d])")
_APPLE_CONTACT_LINE_SEPARATOR_RE = _re.compile(r"\r?\n")


def _bounded_contact_text(value: str, *, field: str) -> str:
    """Validate one contact field before normalization or accumulation."""
    if _contact_field_too_long(value):
        raise RuntimeError(f"Apple contact {field} exceeded its byte limit")
    return value


def _iter_bounded_applescript_items(
    output: str,
    *,
    separator: _re.Pattern[str],
    max_items: int,
) -> Iterator[str]:
    """Yield delimited AppleScript values without allocating an unbounded list."""
    if max_items < 1:
        raise ValueError("Apple contact item limit must be positive")
    start = 0
    item_count = 0
    for match in separator.finditer(output):
        item_count += 1
        if item_count > max_items:
            raise RuntimeError("AppleScript contact output exceeded its item limit")
        yield output[start : match.start()]
        start = match.end()
    if output or start:
        item_count += 1
        if item_count > max_items:
            raise RuntimeError("AppleScript contact output exceeded its item limit")
        yield output[start:]


def _parse_applescript_contact_list(output: str) -> dict[str, str]:
    """Parse AppleScript list output into a contacts dict.

    AppleScript returns list items as comma-separated text on a single line.
    Items use '|' as the phone|name delimiter. We need to handle names that
    contain commas (e.g. "Arlo Example, Sr") by splitting only on ', ' followed
    by a phone-number-like character (+, (, or digit).
    """
    contacts: dict[str, str] = {}
    output = output.strip()
    if not output:
        return contacts

    # Current AppleScript output joins items with linefeeds so commas inside a
    # name never split an entry; legacy single-line comma lists still parse.
    separator = (
        _APPLE_CONTACT_LINE_SEPARATOR_RE
        if ("\n" in output or "\r" in output)
        else _APPLE_CONTACT_SEPARATOR_RE
    )
    for item in _iter_bounded_applescript_items(
        output,
        separator=separator,
        max_items=_PROVIDER_CONTACT_MAX_ITEMS,
    ):
        if len(item.encode("utf-8")) > 2 * _PROVIDER_CONTACT_FIELD_MAX_BYTES + 1:
            raise RuntimeError("AppleScript contact item exceeded its byte limit")
        entry = item.strip()
        if "|" not in entry:
            continue
        phone, cname = entry.rsplit("|", 1)
        phone = _bounded_contact_text(phone, field="phone").strip()
        cname = _bounded_contact_text(cname, field="name").strip()
        if cname and phone:
            contacts[normalize_phone(phone)] = cname

    return contacts


def _run_osascript_bounded(
    argv: list[str],
    *,
    max_output_bytes: int,
) -> tuple[int, str]:
    """Run the fixed AppleScript executable with a hard combined-output cap."""
    try:
        result = bounded_subprocess.run(
            [_OSASCRIPT, *argv],
            timeout=30,
            max_output_bytes=max_output_bytes,
        )
    except bounded_subprocess.ProcessOutputLimitError as error:
        raise RuntimeError("osascript output exceeded its safety limit") from error
    return result.returncode, result.stdout.decode("utf-8", errors="replace")


def _decode_addressbook_blob(value: Any, *, field: str) -> str:
    """Decode one SQL-capped AddressBook TEXT field."""
    if value is None:
        return ""
    if not isinstance(value, bytes):
        raise RuntimeError(f"AddressBook {field} had an invalid storage type")
    if len(value) > _PROVIDER_CONTACT_FIELD_MAX_BYTES:
        raise RuntimeError(f"AddressBook {field} exceeded its byte limit")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RuntimeError(f"AddressBook {field} was not valid UTF-8") from error


# ``(table, address column, is_email)`` of the two AddressBook address kinds.
_ABCDDB_ADDRESS_SOURCES = (
    ("ZABCDPHONENUMBER", "ZFULLNUMBER", False),
    ("ZABCDEMAILADDRESS", "ZADDRESS", True),
)
# ``(result column prefix, error label)`` of each bounded text field, in
# placeholder order.
_ABCDDB_TEXT_FIELDS = (
    ("address", "address"),
    ("first", "first name"),
    ("last", "last name"),
    ("org", "organization"),
    ("nick", "nickname"),
)
# ``{nickname}`` is ``r.ZNICKNAME``, or ``NULL`` where that column is absent.
_ABCDDB_ADDRESS_SQL = """
    SELECT substr(CAST(a.{column} AS BLOB),1,?) AS address_blob,
           substr(CAST(r.ZFIRSTNAME AS BLOB),1,?) AS first_blob,
           substr(CAST(r.ZLASTNAME AS BLOB),1,?) AS last_blob,
           substr(CAST(r.ZORGANIZATION AS BLOB),1,?) AS org_blob,
           substr(CAST({nickname} AS BLOB),1,?) AS nick_blob,
           CAST(r.Z_PK AS INTEGER) AS person_id
    FROM {table} a
    JOIN ZABCDRECORD r ON a.ZOWNER = r.Z_PK
    WHERE a.{column} IS NOT NULL
    LIMIT ?
"""
# At most one row: whether this AddressBook version stores nicknames.
_ABCDDB_HAS_NICKNAME_SQL = (
    "SELECT 1 FROM pragma_table_info('ZABCDRECORD') WHERE name='ZNICKNAME' COLLATE NOCASE LIMIT 1"
)


def _read_abcddb_snapshot(
    db_path: Path,
    *,
    max_rows: int,
) -> tuple[list[ContactCard], int]:
    """Read one AddressBook DB with bounded rows and SQL-capped TEXT fields.

    Returns one card per named record that has an address, plus the number
    of address rows read. The record key is ``apple:<source dir>:<Z_PK>``.
    """
    if max_rows < 0:
        raise ValueError("AddressBook row limit must not be negative")
    # ``Z_PK`` -> (name, nickname, addresses in row order).
    people: dict[int, tuple[str, str, list[str]]] = {}
    row_count = 0
    field_limit = _PROVIDER_CONTACT_FIELD_MAX_BYTES
    uri = db_path.resolve().as_uri() + "?mode=ro"
    # ``Connection.__exit__`` only ends a transaction; ``closing`` releases
    # the file handle even when validation aborts the snapshot.
    with _closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        has_nickname = conn.execute(_ABCDDB_HAS_NICKNAME_SQL).fetchone() is not None
        for table, column, is_email in _ABCDDB_ADDRESS_SOURCES:
            remaining = max_rows - row_count
            rows = conn.execute(
                _ABCDDB_ADDRESS_SQL.format(
                    table=table,
                    column=column,
                    nickname="r.ZNICKNAME" if has_nickname else "NULL",
                ),
                (*[field_limit + 1] * len(_ABCDDB_TEXT_FIELDS), remaining + 1),
            )
            for row in rows:
                row_count += 1
                if row_count > max_rows:
                    raise RuntimeError("AddressBook response exceeded its row limit")
                address, first, last, organization, nickname = (
                    _decode_addressbook_blob(row[f"{name}_blob"], field=label).strip()
                    for name, label in _ABCDDB_TEXT_FIELDS
                )
                parts = [part for part in (first, last) if part]
                contact_name = " ".join(parts) if parts else organization
                contact_name = _bounded_contact_text(
                    contact_name,
                    field="name",
                )
                if not address or not contact_name:
                    continue
                person_id = row["person_id"]
                if isinstance(person_id, bool) or not isinstance(person_id, int):
                    raise RuntimeError("AddressBook person id was invalid")
                _name, _nickname, addresses = people.setdefault(
                    person_id,
                    (contact_name, nickname, []),
                )
                addresses.append(address.lower() if is_email else normalize_phone(address))
    source_dir = db_path.parent.name
    cards = [
        ContactCard(
            key=f"apple:{source_dir}:{person_id}",
            name=name,
            addresses=tuple(dict.fromkeys(addresses)),
            nicknames=(nickname,) if nickname else (),
        )
        for person_id, (name, nickname, addresses) in people.items()
    ]
    return cards, row_count


def _addressbook_databases() -> list[Path]:
    """Return the AddressBook databases under the root, sorted.

    A database is in the root or in one source directory below it, never
    deeper, so only those two levels are listed: a source directory also
    holds thousands of image files in directories of its own. Raises
    ``RuntimeError`` when there are more databases than the loader accepts.
    """
    discovered = sorted(
        _itertools.islice(
            _itertools.chain(
                _APPLE_ADDRESSBOOK_ROOT.glob(_APPLE_ADDRESSBOOK_DB_GLOB),
                _APPLE_ADDRESSBOOK_ROOT.glob(f"*/{_APPLE_ADDRESSBOOK_DB_GLOB}"),
            ),
            _APPLE_CONTACT_DB_MAX_FILES + 1,
        )
    )
    if len(discovered) > _APPLE_CONTACT_DB_MAX_FILES:
        raise RuntimeError("AddressBook discovery exceeded its database limit")
    return discovered


def apple_addressbook_fingerprint() -> str | None:
    """Return a digest of the AddressBook files' names, sizes, and mtimes.

    Covers the databases ``_load_apple_contacts`` reads and their ``-wal``
    files, where SQLite puts a change before it reaches the database itself.
    No file is opened. Returns None when the files cannot be listed or
    stat'ed (no Contacts access, no AddressBook, too many databases), so a
    caller comparing fingerprints then sees no change.

    Reading the address book must leave the result unchanged, or every
    refresh would cause the next one. The loader's read-only connection
    rewrites ``-shm`` and can leave an empty ``-wal`` behind, so ``-shm`` is
    not covered and an empty ``-wal`` counts the same as none.
    """
    entries: list[tuple[str, int, int, int, int]] = []
    try:
        databases = _addressbook_databases()
        for database in databases:
            status = database.stat()
            wal_size = wal_mtime_ns = 0
            try:
                wal = database.with_name(database.name + "-wal").stat()
            except FileNotFoundError:
                pass
            else:
                if wal.st_size:
                    wal_size, wal_mtime_ns = wal.st_size, wal.st_mtime_ns
            entries.append(
                (
                    database.relative_to(_APPLE_ADDRESSBOOK_ROOT).as_posix(),
                    status.st_size,
                    status.st_mtime_ns,
                    wal_size,
                    wal_mtime_ns,
                )
            )
    except (OSError, RuntimeError, ValueError):
        return None
    if not entries:
        return None
    return _hashlib.sha256(_json.dumps(entries).encode("utf-8")).hexdigest()


def _load_apple_contacts() -> ProviderSnapshot:
    """Load Apple contacts from the local AddressBook mirror.

    The versioned read-only SQLite mirror is fast and avoids blocking a
    LaunchAgent on Contacts.app automation. AppleScript remains a fallback for
    macOS versions where the known AddressBook schema is unavailable; it
    reports phone numbers and names only, with no record IDs or nicknames.
    """
    cards: dict[str, ContactCard] = {}
    remaining_rows = _PROVIDER_CONTACT_MAX_ITEMS
    discovered: list[Path] = []
    try:
        if _APPLE_ADDRESSBOOK_ROOT.exists():
            discovered = _addressbook_databases()
            for db_path in discovered:
                source_cards, rows_read = _read_abcddb_snapshot(
                    db_path,
                    max_rows=remaining_rows,
                )
                for card in source_cards:
                    # Two database versions in one source directory describe
                    # the same record; the first keeps its name.
                    earlier = cards.get(card.key)
                    cards[card.key] = (
                        card
                        if earlier is None
                        else _dataclasses.replace(
                            earlier,
                            addresses=tuple(dict.fromkeys(earlier.addresses + card.addresses)),
                            nicknames=tuple(dict.fromkeys(earlier.nicknames + card.nicknames)),
                        )
                    )
                remaining_rows -= rows_read
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as e:
        print(
            f"Warning: direct AddressBook load failed ({type(e).__name__}); "
            "using bounded Contacts fallback",
            file=_sys.stderr,
        )
    else:
        if discovered:
            return ProviderSnapshot(tuple(cards.values()), ok=True)

    try:
        returncode, stdout = _run_osascript_bounded(
            ["-e", _APPLE_CONTACTS_SCRIPT],
            max_output_bytes=16 * 1024 * 1024,
        )
        if returncode == 0:
            return ProviderSnapshot.from_apple_phone_names(_parse_applescript_contact_list(stdout))
    except (OSError, RuntimeError) as e:
        # A missing executable and a timeout are both ``OSError``s.
        print(
            f"Warning: osascript Contacts query failed ({type(e).__name__})",
            file=_sys.stderr,
        )

    return ProviderSnapshot()


# Alias rows of one address shared by differently named cards carry this key
# instead of a person's, so the address joins nobody's identity.
_SHARED_PERSON_KEY_PREFIX = "shared:"
# Most differently named cards one address may have and still get a combined
# "A or B" label. More than this is a switchboard and stays unnamed.
_SHARED_ADDRESS_MAX_NAMES = 3


def _shared_label_sql(alias: str = "") -> str:
    """Return the SQL predicate for a ``contact_aliases`` row holding a combined label.

    ``alias`` is the ``contact_aliases`` table alias the predicate applies to.
    """
    prefix = f"{alias}." if alias else ""
    return (
        f"substr({prefix}person_key,1,{len(_SHARED_PERSON_KEY_PREFIX)})"
        f"='{_SHARED_PERSON_KEY_PREFIX}'"
    )


@_dataclasses.dataclass(frozen=True, slots=True)
class _AddressAliases:
    """What one provider says about one address: name, identity, nicknames."""

    name: str
    person_key: str
    nicknames: tuple[str, ...] = ()

    @property
    def shared(self) -> bool:
        """Whether ``name`` is the combined label of differently named cards."""
        return self.person_key.startswith(_SHARED_PERSON_KEY_PREFIX)


def _card_account(person_key: str) -> str:
    """Return the account holding a card: ``apple:<source dir>`` or the provider."""
    provider, _, record = person_key.partition(":")
    if provider == "apple" and ":" in record:
        return f"apple:{record.rpartition(':')[0]}"
    return provider


def _person_key_rank(person_key: str) -> tuple[bool, str]:
    """Order person keys so an Apple key, then the lowest key, comes first."""
    return (not person_key.startswith("apple:"), person_key)


def _fold_card_names(cards: Iterable[ContactCard]) -> dict[str, str]:
    """Return ``{card name: folded name}``, folding each distinct name once."""
    return {name: fold_name(name) for name in {card.name for card in cards}}


def _link_contact_cards(
    cards: Collection[ContactCard], folded: Mapping[str, str]
) -> dict[str, str]:
    """Return ``{card key: canonical person key}`` for cards that are one person.

    Two cards are the same person when

    * they share an address and have the same name, or
    * they are in different accounts and have the same non-empty name, and
      no account holds two people with that name. Same-named cards inside
      one account are deliberately separate people (unless the first rule
      already joined them), so that name is not linked across accounts.

    Names compare under ``fold_name``; ``folded`` is ``_fold_card_names`` of
    the cards. Every card of a linked group gets the group's canonical key:
    an Apple key when it has one, then the lowest. The result does not
    depend on the order of ``cards``.
    """
    parent = {card.key: card.key for card in cards}

    def find(key: str) -> str:
        root = key
        while parent[root] != root:
            root = parent[root]
        while parent[key] != root:
            parent[key], key = root, parent[key]
        return root

    def union(first: str, second: str) -> None:
        first_root, second_root = find(first), find(second)
        parent[second_root] = first_root

    first_holder: dict[tuple[str, str], str] = {}
    for card in cards:
        for address in card.addresses:
            union(first_holder.setdefault((address, folded[card.name]), card.key), card.key)

    # Folded name -> account -> the people (linked groups) it holds.
    accounts_by_name: dict[str, dict[str, set[str]]] = {}
    for card in cards:
        accounts = accounts_by_name.setdefault(folded[card.name], {})
        accounts.setdefault(_card_account(card.key), set()).add(find(card.key))
    for accounts in accounts_by_name.values():
        if len(accounts) > 1 and all(len(people) == 1 for people in accounts.values()):
            first, *others = (next(iter(people)) for people in accounts.values())
            for other in others:
                union(first, other)

    canonical: dict[str, str] = {}
    for card in cards:
        root = find(card.key)
        canonical[root] = min(canonical.get(root, card.key), card.key, key=_person_key_rank)
    return {card.key: canonical[find(card.key)] for card in cards}


def _plan_contact_aliases(
    snapshots: Mapping[str, ProviderSnapshot],
) -> dict[str, dict[str, _AddressAliases]]:
    """Return ``{source: {address key: aliases}}`` for the given snapshots.

    Cards are linked into people across all given snapshots, then each
    provider's addresses are named from that provider's own cards:

    * one name (however many same-named cards): that name, the person's
      canonical key, and the cards' nicknames;
    * two or three different names: one combined label such as
      ``"Alice Example or Bram Example"`` under a ``shared:<address>`` key,
      with no nicknames, so the address belongs to neither person (stored
      only when nothing else names the address; see ``_store_shared_labels``);
    * more names, or a label too long to store: nothing.
    """
    ordered = {
        source: sorted(snapshot.cards, key=lambda card: (card.key, card.name))
        for source, snapshot in snapshots.items()
    }
    all_cards = [card for cards in ordered.values() for card in cards]
    folded = _fold_card_names(all_cards)
    person_keys = _link_contact_cards(all_cards, folded)
    plan: dict[str, dict[str, _AddressAliases]] = {}
    for source, cards in ordered.items():
        # Address -> folded name -> cards, lowest key first.
        claims: dict[str, dict[str, list[ContactCard]]] = {}
        for card in cards:
            for address in card.addresses:
                claims.setdefault(address, {}).setdefault(folded[card.name], []).append(card)
        planned: dict[str, _AddressAliases] = {}
        for address, by_name in claims.items():
            if len(by_name) == 1:
                ((folded_name, same_named),) = by_name.items()
                nicknames = {nick for card in same_named for nick in card.nicknames}
                planned[address] = _AddressAliases(
                    name=same_named[0].name,
                    person_key=person_keys[same_named[0].key],
                    nicknames=tuple(
                        sorted(nick for nick in nicknames if fold_name(nick) != folded_name)
                    ),
                )
            elif len(by_name) <= _SHARED_ADDRESS_MAX_NAMES:
                label = " or ".join(
                    sorted(
                        (same_named[0].name for same_named in by_name.values()),
                        key=lambda name: (name.casefold(), name),
                    )
                )
                if len(label) <= config.MIRROR_CONTACT_MAX_FIELD_CHARS:
                    planned[address] = _AddressAliases(
                        name=label,
                        person_key=f"{_SHARED_PERSON_KEY_PREFIX}{address}",
                    )
        plan[source] = planned
    return plan


def join_participant_names(names: Sequence[str]) -> str:
    """Return a readable participant list; more than three are summarized."""
    if not names:
        return "Unknown"
    if len(names) <= 3:
        return ", ".join(names)
    extra = len(names) - 3
    return f"{', '.join(names[:3])}, and {extra} {'other' if extra == 1 else 'others'}"


def lookup_contact_name(book: Mapping[str, str], address: str) -> str | None:
    """Return the name an address book holds for one handle, or None.

    ``book`` is keyed the way ``contacts.build_address_book_from_mirror``
    builds it: by each named handle as stored and by its ``address_key``.
    The handle is tried both ways, so a number finds its name however it is
    punctuated and an email however it is capitalized.
    """
    return book.get(address) or book.get(address_key(address))


def format_participants(participants_str: str, contacts: Mapping[str, str]) -> str:
    """Return a chat's comma-joined handles as a readable list of names.

    ``contacts`` is the mirror address book; a handle it does not name stays
    as it is.
    """
    return join_participant_names(
        [
            lookup_contact_name(contacts, handle) or handle
            for handle in _split_handles(participants_str)
        ]
    )


# Alias sources whose alias can be a display name: a provider's card name or
# combined label, and a name from before sources were tracked. Nickname
# sources are in neither list.
_PROVIDER_NAME_SOURCES_SQL = "'apple','google'"
_NAME_SOURCES_SQL = f"{_PROVIDER_NAME_SOURCES_SQL},'legacy'"
# Which current alias speaks for an address: Apple's name, then Google's, then
# any other source's, and a combined label only when there is nothing else.
# The label has to rank last here, not only be withheld when it is stored: the
# provider that stored it can be unreadable, and its aliases kept, while the
# other provider names the address. ``contacts`` ranks identities by the same
# expression.
ALIAS_SOURCE_RANK_SQL = (
    f"CASE WHEN {_shared_label_sql()} THEN 3 "
    "WHEN source='apple' THEN 0 WHEN source='google' THEN 1 ELSE 2 END"
)
# A refresh that would strip the name from more contacts than both this floor
# and this share of all named contacts looks like a damaged or half-loaded
# address book, not an edit. It is applied only with ``allow_mass_clear``.
_CONTACT_MASS_CLEAR_MIN_CONTACTS = 25
_CONTACT_MASS_CLEAR_PERCENT = 10
_CONTACT_ROW_LIMIT_ERROR = "contact refresh exceeds the mirror contact row limit"
# Digest of what the last applied refresh stored; see ``skip_if_unchanged``.
_CONTACT_PLAN_DIGEST_KEY = "contacts_refresh_plan"
# Integration-state keys: the last refresh that stored names, and the outcome
# of the last attempt (which may have stored nothing).
CONTACT_REFRESH_KEY = "contacts_refresh"
CONTACT_REFRESH_ATTEMPT_KEY = "contacts_refresh_attempt"

# Stores one current alias; ``{row}`` is the ``VALUES`` or ``SELECT`` giving it.
_UPSERT_ALIAS_SQL = """
    INSERT INTO contact_aliases(address, alias, source, is_current, last_seen, person_key)
    {row}
    ON CONFLICT(address, alias, source) DO UPDATE SET
        is_current=1, last_seen=excluded.last_seen, person_key=excluded.person_key
"""
_ALIAS_ROW_SQL = ":address, :alias, :source, 1, :now, :person_key"
_UPSERT_PROVIDER_ALIAS_SQL = _UPSERT_ALIAS_SQL.format(row=f"VALUES ({_ALIAS_ROW_SQL})")
# A combined label is a last resort: it is stored only for an address that
# nothing names on its own (no single card name of either provider, no
# legacy alias, and no label already stored by Apple).
_UPSERT_SHARED_LABEL_SQL = _UPSERT_ALIAS_SQL.format(
    row=f"""SELECT {_ALIAS_ROW_SQL}
    WHERE NOT EXISTS (
        SELECT 1 FROM contact_aliases a
        WHERE a.address=:address AND a.is_current=1 AND a.source IN ({_NAME_SOURCES_SQL})
    )"""
)
# A card name replaces both last resorts for its address. A legacy alias
# predates source tracking: once retired, a number later removed from the card
# does not fall back to the legacy name. A label can still be current here
# because the provider that stored it could not be read this time.
_RETIRE_REPLACED_NAMES_SQL = f"""
    UPDATE contact_aliases SET is_current=0
    WHERE is_current=1 AND (source='legacy' OR {_shared_label_sql()})
      AND EXISTS (
        SELECT 1 FROM contact_aliases named
        WHERE named.address=contact_aliases.address AND named.is_current=1
          AND named.source IN ({_PROVIDER_NAME_SOURCES_SQL})
          AND NOT {_shared_label_sql("named")}
      )
"""


def _alias_row(
    address: str, alias: str, source: str, person_key: str, now: float
) -> dict[str, object]:
    """Return the parameters of ``_UPSERT_ALIAS_SQL`` for one alias."""
    return {
        "address": address,
        "alias": alias,
        "source": source,
        "now": now,
        "person_key": person_key,
    }


def _nickname_source(source: str) -> str:
    """Return the alias source holding one provider's nicknames."""
    return f"{source}-nickname"


def _held_person_keys(
    conn: sqlite3.Connection,
    source: str,
    unavailable_source: str,
) -> dict[tuple[str, str, str], str]:
    """Return the links from ``source`` aliases to people of an unreadable provider.

    While ``unavailable_source`` cannot be read its cards cannot be linked
    again, so a current ``source`` alias that already carries one of its
    person keys keeps that key instead of splitting the person in two.
    Keyed by ``(address, alias, alias source)``.
    """
    prefix = f"{unavailable_source}:"
    row_limit = config.MIRROR_CONTACT_MAX_ROWS
    field_limit = config.MIRROR_CONTACT_MAX_FIELD_CHARS
    rows = conn.execute(
        "SELECT address,alias,source,person_key FROM contact_aliases "
        "WHERE is_current=1 AND source IN (?,?) AND substr(person_key,1,?)=? "
        "AND length(address)<=? AND length(alias)<=? AND length(person_key)<=? "
        "LIMIT ?",
        (
            source,
            _nickname_source(source),
            len(prefix),
            prefix,
            field_limit,
            field_limit,
            field_limit,
            row_limit + 1,
        ),
    ).fetchall()
    if len(rows) > row_limit:
        raise RuntimeError(_CONTACT_ROW_LIMIT_ERROR)
    return {(row["address"], row["alias"], row["source"]): row["person_key"] for row in rows}


def _store_provider_names(
    conn: sqlite3.Connection,
    source: str,
    planned: Mapping[str, _AddressAliases],
    mirror_addresses: Mapping[str, list[str]],
    *,
    retire_unlisted: bool,
    held_person_keys: Mapping[tuple[str, str, str], str],
    now: float,
) -> None:
    """Store one provider's card names and nicknames, retiring those it no longer lists.

    ``retire_unlisted`` is false for a snapshot that is not complete. Shared
    labels are stored afterwards by ``_store_shared_labels``.
    """
    nickname_source = _nickname_source(source)
    if retire_unlisted:
        conn.execute(
            "UPDATE contact_aliases SET is_current = 0 WHERE source IN (?,?)",
            (source, nickname_source),
        )

    # If any address of a planned card already carries an unambiguous held key
    # from the unreadable provider, keep the whole card under that key so a
    # newly added phone/email on the card does not split the person in two.
    group_held_keys: dict[str, set[str]] = {}
    if held_person_keys:
        for address, aliases in planned.items():
            if aliases.shared:
                continue
            named = [
                (source, aliases.name),
                *((nickname_source, nickname) for nickname in aliases.nicknames),
            ]
            for mirror_address in mirror_addresses.get(address, ()):
                for alias_source, alias in named:
                    held = held_person_keys.get((mirror_address, alias, alias_source))
                    if held is not None:
                        group_held_keys.setdefault(aliases.person_key, set()).add(held)

    def alias_rows() -> Iterator[dict[str, object]]:
        for address, aliases in planned.items():
            if aliases.shared:
                continue
            group_held = group_held_keys.get(aliases.person_key, set())
            fallback_person_key = (
                next(iter(group_held)) if len(group_held) == 1 else aliases.person_key
            )
            named = [
                (source, aliases.name),
                *((nickname_source, nickname) for nickname in aliases.nicknames),
            ]
            for mirror_address in mirror_addresses.get(address, ()):
                for alias_source, alias in named:
                    if not alias or alias == mirror_address:
                        continue
                    person_key = held_person_keys.get(
                        (mirror_address, alias, alias_source), fallback_person_key
                    )
                    yield _alias_row(mirror_address, alias, alias_source, person_key, now)

    conn.executemany(_UPSERT_PROVIDER_ALIAS_SQL, alias_rows())


def _store_shared_labels(
    conn: sqlite3.Connection,
    source: str,
    planned: Mapping[str, _AddressAliases],
    mirror_addresses: Mapping[str, list[str]],
    *,
    now: float,
) -> None:
    """Label the addresses that only differently named cards of ``source`` name."""
    conn.executemany(
        _UPSERT_SHARED_LABEL_SQL,
        (
            _alias_row(mirror_address, aliases.name, source, aliases.person_key, now)
            for address, aliases in planned.items()
            if aliases.shared
            for mirror_address in mirror_addresses.get(address, ())
        ),
    )


def _apply_preferred_contact_names(conn: sqlite3.Connection) -> tuple[set[str], int, int]:
    """Set every display name from the current aliases.

    A name is the current Apple name, else the current Google name, else a
    current legacy alias, else a combined label, else the raw address.
    Nicknames are never chosen.
    Returns the changed addresses, how many named contacts fell back to
    their raw address, and how many contacts were named beforehand.
    """
    field_limit = config.MIRROR_CONTACT_MAX_FIELD_CHARS
    preferred = conn.execute(
        f"""
        WITH preferred_names AS (
            SELECT c.address,
                   c.display_name AS old_name,
                   COALESCE(
                     (SELECT alias FROM contact_aliases
                      WHERE address=c.address AND is_current=1
                        AND source IN ({_NAME_SOURCES_SQL})
                      ORDER BY {ALIAS_SOURCE_RANK_SQL},last_seen DESC LIMIT 1),
                     c.address
                   ) AS preferred_name
            FROM contacts c
        )
        SELECT substr(address,1,?) AS address,
               substr(old_name,1,?) AS old_name,
               substr(preferred_name,1,?) AS preferred_name,
               length(address) AS address_chars,
               length(old_name) AS old_name_chars,
               length(preferred_name) AS preferred_name_chars,
               typeof(preferred_name) AS preferred_name_type
        FROM preferred_names
        ORDER BY address
        LIMIT ?
        """,
        (
            field_limit + 1,
            field_limit + 1,
            field_limit + 1,
            config.MIRROR_CONTACT_MAX_ROWS + 1,
        ),
    )
    changed: set[str] = set()
    cleared = 0
    named = 0
    for index, row in enumerate(preferred):
        if index >= config.MIRROR_CONTACT_MAX_ROWS:
            raise RuntimeError(_CONTACT_ROW_LIMIT_ERROR)
        if any(
            row[column] is not None and int(row[column]) > field_limit
            for column in (
                "address_chars",
                "old_name_chars",
                "preferred_name_chars",
            )
        ):
            raise RuntimeError("contact refresh contains an oversized field")
        if (
            not isinstance(row["address"], str)
            or (row["old_name"] is not None and not isinstance(row["old_name"], str))
            or row["preferred_name_type"] != "text"
            or not isinstance(row["preferred_name"], str)
        ):
            raise RuntimeError("contact refresh contains an invalid field")
        was_named = bool(row["old_name"]) and row["old_name"] != row["address"]
        named += was_named
        if row["preferred_name"] != row["old_name"]:
            conn.execute(
                "UPDATE contacts SET display_name=? WHERE address=?",
                (row["preferred_name"], row["address"]),
            )
            changed.add(row["address"])
            cleared += was_named and row["preferred_name"] == row["address"]
    return changed, cleared, named


def _contact_plan_digest(
    plan: Mapping[str, Mapping[str, _AddressAliases]],
    snapshots: Mapping[str, ProviderSnapshot],
    mirror_addresses: Mapping[str, list[str]],
) -> str:
    """Return a digest of everything that decides what a refresh stores."""
    payload = {
        "providers": {
            source: (snapshot.ok, snapshot.complete) for source, snapshot in snapshots.items()
        },
        "plan": {
            source: sorted(
                (address, aliases.name, aliases.person_key, aliases.nicknames)
                for address, aliases in planned.items()
            )
            for source, planned in plan.items()
        },
        "addresses": sorted(a for addresses in mirror_addresses.values() for a in addresses),
    }
    return _hashlib.sha256(_json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _refresh_is_unchanged(conn: sqlite3.Connection, digest: str) -> bool:
    """Whether ``digest`` is that of the last refresh that stored its result."""
    try:
        row = get_integration_state_row(conn, _CONTACT_PLAN_DIGEST_KEY)
    except ValueError:
        return False
    return row is not None and row[0] == digest


def _record_refresh_attempt(
    conn: sqlite3.Connection, attempt: dict[str, object], *, now: float | None = None
) -> int:
    """End a refresh that stores nothing: keep only the record of how it ended.

    Returns 0, the number of display names such a refresh changed.
    """
    conn.rollback()
    put_integration_state(conn, CONTACT_REFRESH_ATTEMPT_KEY, attempt, updated_unix=now)
    conn.commit()
    return 0


def refresh_contact_names(
    conn: sqlite3.Connection,
    *,
    changed_addresses: set[str] | None = None,
    allow_mass_clear: bool = False,
    skip_if_unchanged: bool = False,
) -> int:
    """Refresh source-aware aliases and preferred names in the mirror.

    External providers are consulted only here, in the background sync path.
    Exact normalized handle matching prevents different people with partially
    overlapping phone numbers from being merged.

    Every provider that was read successfully replaces its aliases; an
    address it no longer lists loses that alias (kept, searchable, with
    ``is_current=0``) and its display name falls back to the next source or
    to the raw address. A provider that could not be read keeps its last
    known-good aliases.

    Returns the number of display names changed. Returns 0 and changes
    nothing when the refresh would remove the name from more contacts than
    the mass-clear threshold and ``allow_mass_clear`` is false; the attempt
    is then recorded as ``mass_clear_blocked``. With ``skip_if_unchanged``,
    a refresh whose providers, cards, and mirror handles all equal those of
    the last refresh that stored its result writes nothing either (attempt
    ``unchanged``), however long ago that refresh was: the caller decides
    when a refresh has to store its result whatever it finds.
    """
    snapshots = {"apple": _load_apple_contacts(), "google": _load_google_contacts()}
    readable = {source: snapshot for source, snapshot in snapshots.items() if snapshot.ok}
    if not readable:
        return _record_refresh_attempt(conn, {"status": "no_provider_data"})
    unreadable = next((source for source in snapshots if source not in readable), None)
    # Planned before the write lock is taken: it needs only the snapshots.
    plan = _plan_contact_aliases(readable)
    now = _time.time()
    # Several mirror handles can share one comparison key ("+15551234567"
    # and "5551234567", or emails differing only in case); each gets the name.
    mirror_addresses: dict[str, list[str]] = {}

    try:
        conn.execute("BEGIN IMMEDIATE")
        for address, _display_name in iter_bounded_contact_rows(conn):
            mirror_addresses.setdefault(address_key(address), []).append(address)
        digest = _contact_plan_digest(plan, snapshots, mirror_addresses)
        if skip_if_unchanged and _refresh_is_unchanged(conn, digest):
            return _record_refresh_attempt(conn, {"status": "unchanged"}, now=now)
        conn.execute(
            "UPDATE contact_aliases SET person_key=source || ':' || address "
            "WHERE person_key IS NULL OR person_key=''"
        )
        # Aliases are retired only after a complete provider response. A valid
        # empty snapshot removes stale aliases; an auth/network failure
        # retains the last known-good names.
        for source, planned in plan.items():
            _store_provider_names(
                conn,
                source,
                planned,
                mirror_addresses,
                retire_unlisted=readable[source].complete,
                held_person_keys=(
                    _held_person_keys(conn, source, unreadable) if unreadable else {}
                ),
                now=now,
            )
        conn.execute(_RETIRE_REPLACED_NAMES_SQL)
        for source, planned in plan.items():
            _store_shared_labels(conn, source, planned, mirror_addresses, now=now)

        # Apple is authoritative for this Mac; Google fills any gaps.
        observed_changed_addresses, cleared, named = _apply_preferred_contact_names(conn)
        threshold = max(
            _CONTACT_MASS_CLEAR_MIN_CONTACTS,
            named * _CONTACT_MASS_CLEAR_PERCENT // 100,
        )
        if cleared > threshold and not allow_mass_clear:
            _record_refresh_attempt(
                conn,
                {
                    "status": "mass_clear_blocked",
                    "would_clear": cleared,
                    "named": named,
                    "threshold": threshold,
                },
                now=now,
            )
            print(
                f"Warning: contact refresh not applied: it would remove the name from "
                f"{cleared} of {named} named contacts (limit {threshold}). "
                "Run .venv/bin/saidwhen-sync --refresh-names to apply it.",
                file=_sys.stderr,
            )
            return 0
        queue_chunk_rebuilds(
            conn,
            chats_showing_handles(conn, observed_changed_addresses),
            reason="contact_rename",
        )
        status = {
            "apple_count": snapshots["apple"].address_count,
            "google_count": snapshots["google"].address_count,
            "matched_aliases": conn.execute(
                "SELECT COUNT(*) FROM contact_aliases WHERE is_current=1"
            ).fetchone()[0],
        }
        put_integration_state(conn, CONTACT_REFRESH_KEY, status, updated_unix=now)
        put_integration_state(conn, CONTACT_REFRESH_ATTEMPT_KEY, {"status": "ok"}, updated_unix=now)
        put_integration_state(conn, _CONTACT_PLAN_DIGEST_KEY, digest, updated_unix=now)
        conn.commit()
        if changed_addresses is not None:
            changed_addresses.update(observed_changed_addresses)
        return len(observed_changed_addresses)
    # Any exit, an interrupt included, must release the write lock and leave
    # nothing for a later commit on this connection to pick up.
    except BaseException:
        conn.rollback()
        raise
