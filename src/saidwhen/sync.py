"""Sync the read-only Messages source into a local SQLite search mirror.

SQLite FTS is always local. LanceDB chunks/vectors are maintained only when
semantic indexing is explicitly enabled; that opt-in uploads bounded message
chunks to the configured embedding provider.

Usage:
    .venv/bin/saidwhen-sync              # incremental sync
    .venv/bin/saidwhen-sync --full       # full re-sync
    .venv/bin/saidwhen-sync --rebuild-fts  # rebuild the optional LanceDB FTS index
    .venv/bin/saidwhen-sync --refresh-names  # refresh local Apple + optional Google names
"""

from __future__ import annotations

import argparse
import fcntl
import functools
import hashlib
import itertools
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
import warnings
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from saidwhen import config
from saidwhen.config import apple_to_unix
from saidwhen.integrations import google_api, openai_client
from saidwhen.store import db, message_types, typedstream
from saidwhen.store.contacts import build_address_book_from_mirror, format_participants

if TYPE_CHECKING:
    import pyarrow as pa
    from lancedb.db import DBConnection
    from lancedb.table import Table


class SourceUnavailableError(RuntimeError):
    """The Messages database could not be opened for reading."""


class SourceIdentityConflictError(RuntimeError):
    """A source ROWID now identifies a different message than the archive."""


class ChunkHistoryLossError(RuntimeError):
    """A rebuild would delete indexed history no mirrored message can regenerate."""

    def __init__(self, chunk_count: int) -> None:
        super().__init__(f"{chunk_count} indexed chunks cannot be regenerated")
        self.chunk_count = chunk_count


def _try_direct(chat_db: Path) -> sqlite3.Connection | None:
    """Try opening chat.db directly (needs Full Disk Access).

    Opens read-only so SQLite includes committed data from the ``-wal`` file
    while Messages.app is running. A read-only SQLite connection never takes
    a write lock, and the timeout handles a brief checkpoint lock.
    """
    conn: sqlite3.Connection | None = None
    try:
        if not chat_db.exists():
            return None
        # ``as_uri`` percent-encodes ``?``, ``#``, spaces, and non-ASCII path
        # characters so SQLite cannot misinterpret a valid filename as URI
        # query syntax.
        uri = chat_db.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(
            uri,
            uri=True,
            timeout=config.SQLITE_BUSY_TIMEOUT_MS / 1000,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={config.SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("SELECT 1 FROM message LIMIT 1")
        return conn
    except (OSError, sqlite3.Error):
        if conn is not None:
            conn.close()
        return None


def _iter_handles_direct(conn: sqlite3.Connection) -> Iterator[dict[str, Any]]:
    """Stream source handles so a large address book is not duplicated in RAM."""
    metadata_limit = _DIRECT_MESSAGE_METADATA_MAX_BYTES
    cursor = conn.execute(
        """
        SELECT ROWID AS handle_id,
               typeof(id) AS address_storage_type,
               substr(CAST(id AS BLOB),1,?) AS address_blob
        FROM handle
        ORDER BY ROWID
        """,
        (metadata_limit + 1,),
    )
    while rows := cursor.fetchmany(config.CHAT_DB_READ_BATCH_SIZE):
        for row in rows:
            address = _decode_required_source_text(
                row["address_blob"],
                storage_type=row["address_storage_type"],
                field="handle id",
                max_bytes=metadata_limit,
            )
            yield {"handle_id": int(row["handle_id"]), "address": address}


_DIRECT_CHAT_METADATA_MAX_BYTES = 16 * 1024
_DIRECT_CHAT_PARTICIPANTS_MAX_BYTES = 64 * 1024
_DIRECT_MESSAGE_METADATA_MAX_BYTES = 16 * 1024
_DIRECT_ATTACHMENT_MIME_MAX_BYTES = 1024
_DIRECT_ATTACHMENT_TYPES_MAX_BYTES = 64 * 1024
_DIRECT_ATTACHMENT_MAX_ITEMS = 256
_DIRECT_MESSAGE_BATCH_MAX_BYTES = 32 * 1024 * 1024


def _decode_bounded_source_blob(
    value: Any,
    *,
    field: str,
    max_bytes: int,
) -> str:
    """Decode one source TEXT value without materializing an oversized field."""
    if value is None:
        return ""
    if not isinstance(value, bytes):
        raise RuntimeError(f"source {field} had an invalid storage type")
    if len(value) > max_bytes:
        raise RuntimeError(f"source {field} exceeded its configured byte limit")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as error:
        raise RuntimeError(f"source {field} was not valid UTF-8") from error


def _decode_bounded_source_text(
    value: Any,
    *,
    storage_type: Any,
    field: str,
    max_bytes: int,
) -> str | None:
    """Validate and decode one nullable SQLite TEXT value."""
    if storage_type == "null":
        if value is not None:
            raise RuntimeError(f"source {field} had an invalid storage type")
        return None
    if storage_type != "text":
        raise RuntimeError(f"source {field} had an invalid storage type")
    return _decode_bounded_source_blob(value, field=field, max_bytes=max_bytes)


def _decode_required_source_text(
    value: Any,
    *,
    storage_type: Any,
    field: str,
    max_bytes: int,
) -> str:
    """Validate and decode one SQLite TEXT value that must be present and non-empty."""
    decoded = _decode_bounded_source_text(
        value,
        storage_type=storage_type,
        field=field,
        max_bytes=max_bytes,
    )
    if decoded is None:
        raise RuntimeError(f"source {field} was unexpectedly null")
    if not decoded:
        raise RuntimeError(f"source {field} was empty")
    return decoded


def _direct_source_row_bytes(row: sqlite3.Row) -> int:
    """Return a conservative content-size estimate for one SQLite row."""
    total = 0
    for value in row:
        if isinstance(value, str):
            total += len(value.encode("utf-8"))
        elif isinstance(value, (bytes, bytearray, memoryview)):
            total += len(value)
        else:
            total += 8
    return total


def _iter_bounded_direct_row_batches(
    cursor: sqlite3.Cursor,
) -> Iterator[list[sqlite3.Row]]:
    """Group rows by count/bytes; one individually bounded row may exceed the batch cap."""
    batch: list[sqlite3.Row] = []
    batch_bytes = 0
    for row in cursor:
        row_bytes = _direct_source_row_bytes(row)
        if row_bytes > _DIRECT_MESSAGE_BATCH_MAX_BYTES:
            raise RuntimeError("source row exceeded the aggregate message batch byte limit")
        if batch and (
            len(batch) >= config.CHAT_DB_READ_BATCH_SIZE
            or batch_bytes + row_bytes > _DIRECT_MESSAGE_BATCH_MAX_BYTES
        ):
            yield batch
            batch = []
            batch_bytes = 0
        batch.append(row)
        batch_bytes += row_bytes
    if batch:
        yield batch


def fetch_chats_direct(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Read source chats and participants within explicit count/byte bounds.

    Fetching participants separately avoids SQLite constructing an unbounded
    ``GROUP_CONCAT`` before Python can enforce a limit. Any overflow aborts the
    sync so a partial chat snapshot can never advance source watermarks.
    """
    chat_limit = config.IMSG_CHAT_LIMIT
    metadata_limit = _DIRECT_CHAT_METADATA_MAX_BYTES
    chat_rows = conn.execute(
        """
        SELECT c.ROWID AS chat_id,
               substr(CAST(COALESCE(c.guid,'') AS BLOB),1,?) AS guid_blob,
               substr(CAST(COALESCE(c.display_name,'') AS BLOB),1,?)
                   AS display_name_blob
        FROM chat c
        ORDER BY c.ROWID
        LIMIT ?
        """,
        (metadata_limit + 1, metadata_limit + 1, chat_limit + 1),
    )
    chats: list[dict[str, Any]] = []
    chats_by_id: dict[int, dict[str, Any]] = {}
    for row in chat_rows:
        if len(chats) >= chat_limit:
            raise RuntimeError("source chat count exceeded IMSG_CHAT_LIMIT")
        chat_id = int(row["chat_id"])
        chat: dict[str, Any] = {
            "chat_id": chat_id,
            "guid": _decode_bounded_source_blob(
                row["guid_blob"],
                field="chat guid",
                max_bytes=metadata_limit,
            ),
            "display_name": _decode_bounded_source_blob(
                row["display_name_blob"],
                field="chat display name",
                max_bytes=metadata_limit,
            ),
            "participants": "",
        }
        chats.append(chat)
        chats_by_id[chat_id] = chat

    if not chats:
        return []

    participant_limit = _DIRECT_CHAT_PARTICIPANTS_MAX_BYTES
    address_limit = min(participant_limit, _DIRECT_MESSAGE_METADATA_MAX_BYTES)
    participant_rows = conn.execute(
        """
        WITH selected_chats AS (
            SELECT ROWID AS chat_id
            FROM chat
            ORDER BY ROWID
            LIMIT ?
        )
        SELECT chj.chat_id,
               typeof(h.id) AS address_storage_type,
               substr(CAST(h.id AS BLOB),1,?) AS address_blob
        FROM selected_chats selected
        JOIN chat_handle_join chj ON chj.chat_id=selected.chat_id
        JOIN handle h ON h.ROWID=chj.handle_id
        ORDER BY chj.chat_id,h.id
        """,
        (chat_limit, address_limit + 1),
    )
    addresses_by_chat: dict[int, list[str]] = {}
    bytes_by_chat: dict[int, int] = {}
    for row in participant_rows:
        chat_id = int(row["chat_id"])
        if chat_id not in chats_by_id:
            raise RuntimeError("source participant referenced an unknown chat")
        address = _decode_required_source_text(
            row["address_blob"],
            storage_type=row["address_storage_type"],
            field="chat participant",
            max_bytes=address_limit,
        )
        addresses = addresses_by_chat.setdefault(chat_id, [])
        delimiter_bytes = 1 if addresses else 0
        total_bytes = bytes_by_chat.get(chat_id, 0) + delimiter_bytes + len(address.encode("utf-8"))
        if total_bytes > participant_limit:
            raise RuntimeError("source chat participants exceeded their configured byte limit")
        addresses.append(address)
        bytes_by_chat[chat_id] = total_bytes

    for chat_id, addresses in addresses_by_chat.items():
        chats_by_id[chat_id]["participants"] = ",".join(addresses)
    return chats


# Runs of 4+ printable characters: ASCII (space through tilde) plus
# non-control BMP/supplementary Unicode (excluding surrogates and U+FFFC).
_PRINTABLE_RUN_RE = re.compile(
    r"[\x20-\x7e\xa0-\ud7ff\ue000-\ufffb\ufffd-\uffff\U00010000-\U0010ffff]{4,}"
)
_LEADING_NON_WORD_RE = re.compile(
    r"^[^a-zA-Z0-9\xc0-\ud7ff\ue000-\ufffb\ufffd-\uffff\U00010000-\U0010ffff\"']+"
)
_SOURCE_TEXT_TRUNCATION_MARKER = (
    "\n[message truncated: source text exceeded configured character limit]"
)
_NS_SKIP_PREFIXES = (
    "NSMutable",
    "NSAttributed",
    "NSSt",
    "NSObject",
    "streamtyped",
    "NSValue",
    "NS.",
    "+NS",
    "NSColor",
    "NSRGB",
    "NSFont",
    "NSParagraph",
    "NSKern",
    "NSDictionary",
    "NSNumber",
    "NSArray",
)


def _extract_attributed_body_text(blob: bytes) -> str:
    """Extract text from an NSAttributedString (typedstream) blob.

    Primary path: strict typedstream parse, trusted even when the body is
    blank. Secondary, only when the strict parser rejects the layout:
    regex-scavenge the longest printable run once archive metadata (class
    names, attribute keys, transfer GUIDs, length prefixes) is removed.
    """
    parsed = typedstream.decode(blob)
    if parsed is not None:
        # A payload that is only archive metadata (for example a transfer
        # GUID) means the message has no text body.
        return "" if typedstream.is_archive_metadata(parsed) else parsed
    decoded = blob.decode("utf-8", errors="ignore")
    if not decoded:
        return ""
    best = ""
    for match in _PRINTABLE_RUN_RE.finditer(decoded):
        candidate = match.group()
        if candidate.startswith(_NS_SKIP_PREFIXES):
            continue
        # Remove keys and GUIDs first so the length check sees only the text
        # its prefix measured.
        cleaned = _LEADING_NON_WORD_RE.sub(
            "",
            typedstream.strip_scavenged_length_prefix(
                typedstream.strip_scavenged_metadata(candidate)
            ),
        )
        if (
            not cleaned
            or cleaned.startswith(_NS_SKIP_PREFIXES)
            or typedstream.UUID_RE.fullmatch(cleaned)
            # Stray archive punctuation such as a '"' length byte left by a
            # removed key; any letter, digit, or non-ASCII symbol is kept.
            or not any(char.isalnum() or ord(char) > 0x7F for char in cleaned)
        ):
            continue
        if len(cleaned) > len(best):
            best = cleaned
    return best


# Apple's named tapback subset. ``message_types`` classifies the complete
# reserved range, including values this renderer does not yet recognize.
_REACTION_BY_TYPE = {
    2000: "loved",
    2001: "liked",
    2002: "disliked",
    2003: "laughed at",
    2004: "emphasized",
    2005: "questioned",
}
_REACTION_PARENT_TEXT_CHARS = 80


def _reaction_parent_lookup_guid(value: object) -> str:
    """Normalize Apple's optional ``p:N/`` or ``bp:`` association prefix for lookup."""
    raw = str(value or "")
    _, separator, suffix = raw.rpartition("/")
    candidate = suffix if separator and suffix else raw
    return candidate.removeprefix("bp:")


def _extract_custom_reaction(text: object) -> str | None:
    """Extract the custom emoji from Apple's reaction or removal description."""
    raw = str(text or "")[:256]
    for prefix, delimiter in (("Reacted ", " to "), ("Removed ", " from ")):
        marker_start = raw.find(prefix)
        if marker_start >= 0:
            start = marker_start + len(prefix)
            end = raw.find(delimiter, start)
            if end > start:
                candidate = config.sanitize_untrusted_display(
                    raw[start:end],
                    max_chars=16,
                )
                if candidate and ")" not in candidate:
                    return candidate
    return None


def _render_reaction(msg: dict[str, Any], parent_by_guid: dict[str, dict[str, Any]]) -> str | None:
    """If ``msg`` is a tapback, return a rendered text line; else None.

    The reaction quotes its parent only when ``parent_by_guid`` holds it.
    """
    t = msg.get("associated_message_type")
    parent_guid = msg.get("associated_message_guid")
    if not parent_guid or not message_types.is_tapback_type(t):
        return None
    # 3000-range rows remove the matching 2000-range reaction.
    normalized_type = t if t < 3000 else t - 1000
    if normalized_type == 2006:
        verb: str | None = _extract_custom_reaction(msg.get("text")) or "custom reaction"
    else:
        verb = _REACTION_BY_TYPE.get(normalized_type)
    if not verb:
        return None
    parent = parent_by_guid.get(_reaction_parent_lookup_guid(parent_guid), {})
    snippet = (parent.get("text") or "").strip()
    if len(snippet) > _REACTION_PARENT_TEXT_CHARS:
        snippet = snippet[: _REACTION_PARENT_TEXT_CHARS - 3] + "..."
    # In a direct chat Messages stores the other person's handle on the
    # owner's own rows too, so the direction decides first.
    sender = "Me" if msg.get("is_from_me") else msg.get("sender_handle") or "Someone"
    action = "reacted" if t < 3000 else "removed reaction"
    return (
        f"{sender} {action} ({verb}) to: {snippet!r}" if snippet else f"{sender} {action} ({verb})"
    )


def _without_reaction_quote(text: str) -> str:
    """Return rendered reaction text as ``_render_reaction`` writes it with no parent.

    Neither a handle nor a reaction name can hold the separator: Apple's own
    description of a custom reaction ends its name at `` to ``.
    """
    head, separator, _quote = text.partition(") to: ")
    return f"{head})" if separator else text


# One bounded projection of ``message`` rows. ``{range_predicate}`` is always
# one of the two internal ROWID predicates below, so every run stays on the
# INTEGER PRIMARY KEY instead of scanning the whole source table. A message
# joined to several chats maps to its lowest chat ROWID so the mirrored
# ``chat_id`` is deterministic from one sync to the next.
_DIRECT_MESSAGE_SELECT_SQL = """
    SELECT m.ROWID AS rowid,
           typeof(m.guid) AS guid_storage_type,
           substr(CAST(m.guid AS BLOB),1,:metadata_limit) AS guid_blob,
           m.date AS date_apple,
           m.is_from_me,
           CAST(substr(m.text,1,:text_limit) AS BLOB) AS text_blob,
           CASE WHEN LENGTH(m.text)>:text_limit THEN 1 ELSE 0 END AS text_truncated,
           typeof(m.service) AS service_storage_type,
           substr(CAST(m.service AS BLOB),1,:metadata_limit) AS service_blob,
           m.date_edited, m.date_retracted,
           typeof(m.associated_message_guid) AS associated_guid_storage_type,
           substr(CAST(m.associated_message_guid AS BLOB),1,:metadata_limit)
               AS associated_guid_blob,
           m.associated_message_type,
           typeof(m.expressive_send_style_id) AS expressive_style_storage_type,
           substr(CAST(m.expressive_send_style_id AS BLOB),1,:metadata_limit)
               AS expressive_style_blob,
           typeof(h.id) AS sender_storage_type,
           substr(CAST(h.id AS BLOB),1,:metadata_limit) AS sender_blob,
           (
               SELECT MIN(cmj.chat_id)
               FROM chat_message_join cmj
               WHERE cmj.message_id=m.ROWID
           ) AS chat_id,
           CASE
             WHEN m.text IS NULL OR TRIM(m.text) = ''
             THEN substr(m.attributedBody,1,:body_limit)
             ELSE NULL
           END AS attributedBody,
           COALESCE(LENGTH(m.attributedBody), 0) > 0 AS has_attributed_body,
           EXISTS (
               SELECT 1
               FROM message_attachment_join maj
               WHERE maj.message_id=m.ROWID
           ) AS has_attachments
    FROM message m
    LEFT JOIN handle h ON m.handle_id = h.ROWID
    WHERE ({range_predicate})
      AND (m.text IS NOT NULL AND m.text != ''
           OR m.attributedBody IS NOT NULL
           OR m.associated_message_guid IS NOT NULL
           OR COALESCE(m.date_retracted, 0) > 0
           OR COALESCE(m.date_edited, 0) > 0
           OR EXISTS (SELECT 1 FROM message_attachment_join WHERE message_id = m.ROWID))
    ORDER BY m.ROWID
"""
# Rows appended since the ROWID watermark.
_DIRECT_NEW_ROWS_PREDICATE = "m.ROWID > :since_rowid"
# Already-synced rows whose edit or unsend stamp passed the revision
# watermark. ``revision_scan_from_rowid`` bounds the range from below so a
# routine run only inspects rows recent enough to still be editable; a sweep
# passes 0 and inspects every synced row.
_DIRECT_REVISED_ROWS_PREDICATE = (
    "m.ROWID >= :revision_scan_from_rowid AND m.ROWID <= :since_rowid"
    " AND (COALESCE(m.date_edited, 0) > :since_edited"
    " OR COALESCE(m.date_retracted, 0) > :since_edited)"
)


def _direct_message_queries(
    since_rowid: int,
    revision_scan_from_rowid: int,
) -> list[str]:
    """Return the ROWID-indexed source queries for one run, lowest ROWIDs first."""
    queries: list[str] = []
    if since_rowid > 0 and revision_scan_from_rowid <= since_rowid:
        queries.append(
            _DIRECT_MESSAGE_SELECT_SQL.format(range_predicate=_DIRECT_REVISED_ROWS_PREDICATE)
        )
    queries.append(_DIRECT_MESSAGE_SELECT_SQL.format(range_predicate=_DIRECT_NEW_ROWS_PREDICATE))
    return queries


# Already-read rows named by ``_iter_unsettled_rowids``.
_DIRECT_UNSETTLED_ROWS_PREDICATE = "m.ROWID IN (SELECT value FROM json_each(:unsettled_rowids))"


def _iter_unsettled_rowids(
    source_conn: sqlite3.Connection,
    mirror: sqlite3.Connection,
    *,
    from_rowid: int,
    through_rowid: int,
    purge_cutoff: float,
) -> Iterator[list[int]]:
    """Yield batches of read source ROWIDs the mirror lacks or holds without a chat.

    Messages can write a row before its body or its chat and fill them in
    later without an edit stamp, so neither watermark brings it back. Rows
    before the purge cutoff are missing on purpose. ``from_rowid`` keeps this
    to recent rows: only ``--full`` may import old rows the mirror lacks,
    because they can replace history that exists only in chunks.
    """
    cursor = source_conn.execute(
        "SELECT ROWID,date FROM message WHERE ROWID BETWEEN ? AND ? ORDER BY ROWID",
        (from_rowid, through_rowid),
    )
    while rows := cursor.fetchmany(_source_lookup_batch_size()):
        rowids = [
            int(row[0])
            for row in rows
            if (date_unix := _source_date_unix(row[1])) is not None
            and not _is_purged(date_unix, purge_cutoff)
        ]
        if not rowids:
            continue
        settled = {
            int(row[0])
            for row in mirror.execute(
                "SELECT rowid FROM messages WHERE chat_id IS NOT NULL "
                f"AND rowid IN ({db.sql_placeholders(rowids)})",
                rowids,
            )
        }
        if unsettled := [rowid for rowid in rowids if rowid not in settled]:
            yield unsettled


def _iter_messages_direct(
    conn: sqlite3.Connection,
    since_rowid: int = 0,
    since_edited: int = 0,
    *,
    revision_scan_from_rowid: int = 0,
    unsettled_rowids: Iterable[list[int]] = (),
    purge_cutoff: float = 0.0,
    dropped: _DroppedSourceRows | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Yield decoded chat.db messages without materializing every body blob.

    The sync coordinator consumes these bounded batches directly.
    Parent bodies needed to render reactions are looked up per batch, so a
    reaction remains readable even when its parent predates the watermark.
    A parent that was unsent or is dated before ``purge_cutoff`` is not quoted.

    Revised rows (ROWID in ``[revision_scan_from_rowid, since_rowid]`` with a
    newer edit/unsend stamp) are yielded before appended rows, so batches
    arrive in ascending ROWID order exactly as one combined query would
    produce them. Fetched rows that are not mirrored are reported to
    ``dropped`` so the caller's watermark can pass them. Any
    ``unsettled_rowids`` are read before both; the watermark passed them long
    ago, so nothing is reported for those that still render to nothing.
    """
    params = {
        "metadata_limit": _DIRECT_MESSAGE_METADATA_MAX_BYTES + 1,
        "text_limit": config.CHAT_DB_MAX_TEXT_CHARS,
        "body_limit": config.CHAT_DB_MAX_ATTRIBUTED_BODY_BYTES + 1,
        "since_rowid": since_rowid,
        "since_edited": since_edited,
        "revision_scan_from_rowid": revision_scan_from_rowid,
    }
    unsettled_query = _DIRECT_MESSAGE_SELECT_SQL.format(
        range_predicate=_DIRECT_UNSETTLED_ROWS_PREDICATE
    )
    reads: Iterator[tuple[str, dict[str, Any], _DroppedSourceRows | None]] = itertools.chain(
        (
            (unsettled_query, params | {"unsettled_rowids": json.dumps(rowids)}, None)
            for rowids in unsettled_rowids
        ),
        (
            (query, params, dropped)
            for query in _direct_message_queries(since_rowid, revision_scan_from_rowid)
        ),
    )
    for query, query_params, query_dropped in reads:
        cursor = conn.execute(query, query_params)
        for rows in _iter_bounded_direct_row_batches(cursor):
            attachment_rowids = {int(row["rowid"]) for row in rows if bool(row["has_attachments"])}
            attachments = _fetch_direct_attachment_metadata(conn, attachment_rowids)
            decoded = _decode_direct_message_rows(rows, attachments, dropped=query_dropped)
            parent_guids = {
                _reaction_parent_lookup_guid(message["associated_message_guid"])
                for message in decoded
                if message.get("associated_message_guid")
            }
            parents = _fetch_direct_parent_messages(conn, parent_guids)
            yield _finalize_direct_message_batch(
                decoded, parents, query_dropped, purge_cutoff=purge_cutoff
            )


def _revision_scan_floor_rowid(
    mirror: sqlite3.Connection,
    *,
    since_rowid: int,
    since_message_unix: float,
) -> int:
    """Return the lowest mirrored ROWID a routine run rechecks for revisions.

    Messages can be edited or unsent only shortly after they are sent, so a
    routine run rechecks edit/unsend stamps from the oldest mirrored message
    inside the revision overlap window upward instead of scanning every
    source row. The periodic sweep still rechecks every synced row, so a
    revision below this floor is at most one sweep interval late.
    """
    if since_rowid <= 0:
        return 0
    window_start = float(since_message_unix) - config.IMSG_REVISION_OVERLAP_HOURS * 3600
    floor = mirror.execute(
        "SELECT MIN(rowid) FROM messages WHERE date_unix >= ?",
        (window_start,),
    ).fetchone()[0]
    if floor is None:
        max_mirrored = mirror.execute("SELECT MAX(rowid) FROM messages").fetchone()[0]
        return 1 if max_mirrored is None else min(int(max_mirrored) + 1, since_rowid + 1)
    return min(int(floor), since_rowid + 1)


def _source_lookup_batch_size() -> int:
    """Return the ``IN (...)`` size for per-batch source lookups.

    Keeps placeholder counts below SQLite builds with the historical
    999-variable default even if the decode batch is configured larger.
    """
    return min(config.CHAT_DB_READ_BATCH_SIZE, config.DELETE_BATCH_SIZE)


def _fetch_direct_attachment_metadata(
    conn: sqlite3.Connection,
    message_rowids: set[int],
) -> dict[int, tuple[list[str], bool]]:
    """Read attachment MIME metadata for many messages with per-message caps.

    Messages are looked up in bounded ``IN (...)`` batches and their join rows
    streamed in ``message_id`` order, so one query serves a whole batch while
    the per-message item and byte limits still fail closed.
    """
    attachments: dict[int, tuple[list[str], bool]] = {}
    ordered = sorted(message_rowids)
    lookup_batch_size = _source_lookup_batch_size()
    for batch in db.batched(ordered, lookup_batch_size):
        cursor = conn.execute(
            "SELECT maj.message_id AS message_id,"
            "typeof(a.mime_type) AS mime_storage_type,"
            "substr(CAST(a.mime_type AS BLOB),1,?) AS mime_blob "
            "FROM message_attachment_join maj "
            "LEFT JOIN attachment a ON a.ROWID=maj.attachment_id "
            f"WHERE maj.message_id IN ({db._sql_placeholders(batch)}) "
            "ORDER BY maj.message_id",
            [_DIRECT_ATTACHMENT_MIME_MAX_BYTES + 1, *batch],
        )
        current_rowid: int | None = None
        mime_types: set[str] = set()
        has_generic_attachment = False
        item_count = 0
        total_bytes = 0
        while rows := cursor.fetchmany(config.CHAT_DB_READ_BATCH_SIZE):
            for row in rows:
                message_rowid = int(row["message_id"])
                if message_rowid != current_rowid:
                    if current_rowid is not None:
                        attachments[current_rowid] = (sorted(mime_types), has_generic_attachment)
                    current_rowid = message_rowid
                    mime_types = set()
                    has_generic_attachment = False
                    item_count = 0
                    total_bytes = 0
                item_count += 1
                if item_count > _DIRECT_ATTACHMENT_MAX_ITEMS:
                    raise RuntimeError("source attachment count exceeded its configured item limit")
                if row["mime_storage_type"] == "null":
                    has_generic_attachment = True
                    continue
                mime = _decode_bounded_source_text(
                    row["mime_blob"],
                    storage_type=row["mime_storage_type"],
                    field="attachment MIME type",
                    max_bytes=_DIRECT_ATTACHMENT_MIME_MAX_BYTES,
                )
                if mime is None:
                    raise RuntimeError("source attachment MIME type had an invalid storage type")
                mime = mime.strip()
                if not mime:
                    has_generic_attachment = True
                    continue
                total_bytes += len(mime.encode("utf-8"))
                if mime_types:
                    total_bytes += 1
                if total_bytes > _DIRECT_ATTACHMENT_TYPES_MAX_BYTES:
                    raise RuntimeError(
                        "source attachment MIME types exceeded their configured byte limit"
                    )
                mime_types.add(mime)
        if current_rowid is not None:
            attachments[current_rowid] = (sorted(mime_types), has_generic_attachment)
        if any(message_rowid not in attachments for message_rowid in batch):
            raise RuntimeError("source attachment metadata changed during the read")
    return attachments


@dataclass(slots=True)
class _SourceProgress:
    """Constant-space maxima of the source rows one sync pass has read."""

    rowid: int = 0
    date_unix: float = 0.0
    date_edited: int = 0
    date_retracted: int = 0

    def observe(self, message: Mapping[str, Any]) -> None:
        self.observe_rowid(int(message["rowid"]))
        self.date_unix = max(self.date_unix, float(message["date_unix"]))
        self.date_edited = max(self.date_edited, int(message.get("date_edited") or 0))
        self.date_retracted = max(self.date_retracted, int(message.get("date_retracted") or 0))

    def observe_rowid(self, rowid: int) -> None:
        self.rowid = max(self.rowid, rowid)

    def descriptor(self, *, synced_count: int | None = None) -> dict[str, Any]:
        """Build one body-free descriptor representing any number of source rows."""
        descriptor = {
            "rowid": self.rowid,
            "date_unix": self.date_unix,
            "chat_id": None,
            "sender_handle": None,
            "date_edited": self.date_edited or None,
            "date_retracted": self.date_retracted or None,
            "_watermark_only": True,
        }
        if synced_count is not None:
            descriptor["_synced_count"] = synced_count
        return descriptor


class _DroppedSourceRows:
    """Constant-space record of fetched source rows the mirror does not store.

    Dropped rows advance the ROWID watermark, so the tail of the table after
    the last mirrored message is not parsed again on every run. They render
    to nothing because their content is not message text: a reserved-range
    reaction this version cannot verbalize, a body that is only placeholders
    or archive metadata, or a date Python cannot represent. Rows with no
    content at all are never fetched, but the watermark passes them too as
    soon as a later row is read. A row that gains its text afterwards comes
    back through its ``date_edited``/``date_retracted`` stamp or, without
    one and while it is recent, through the periodic sweep (see
    :func:`_iter_unsettled_rowids`).
    """

    def __init__(self, progress: _SourceProgress) -> None:
        self.progress = progress
        self.invalid_date = 0

    def observe(self, message: dict[str, Any]) -> None:
        self.progress.observe(message)

    def observe_invalid_date(self, rowid: int) -> None:
        # Only the ROWID is trusted: the date is unusable and an edit stamp
        # on such a row is equally suspect.
        self.invalid_date += 1
        self.progress.observe_rowid(rowid)


def _is_purged(date_unix: float, purge_cutoff: float) -> bool:
    """Return whether the retention policy removed this time; a cutoff of 0 is no policy."""
    return bool(purge_cutoff) and date_unix < purge_cutoff


def _source_date_unix(date_apple: object) -> float | None:
    """Convert a source ``message.date``; ``None`` when Python cannot render it.

    A missing or zero date is the Unix epoch (``0.0``), and a value outside what
    ``datetime`` can represent is rejected instead of crashing a later chunk
    rebuild or purge.
    """
    if isinstance(date_apple, bool):
        return None
    if date_apple is None or date_apple == 0:
        return 0.0
    if (
        not isinstance(date_apple, (int, float))
        or not math.isfinite(date_apple)
        or abs(date_apple) > 10**20
    ):
        return None
    unix_value = apple_to_unix(date_apple)
    try:
        datetime.fromtimestamp(unix_value, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None
    return unix_value


# ``(message key, source column prefix, error label)`` of nullable metadata.
_DIRECT_MESSAGE_OPTIONAL_TEXT = (
    ("service", "service", "message service"),
    ("associated_message_guid", "associated_guid", "associated message guid"),
    ("expressive_send_style_id", "expressive_style", "expressive send style id"),
    ("sender_handle", "sender", "sender handle id"),
)


def _decode_direct_message_rows(
    rows: list[sqlite3.Row],
    attachments: dict[int, tuple[list[str], bool]],
    *,
    dropped: _DroppedSourceRows | None = None,
) -> list[dict[str, Any]]:
    """Decode one bounded result batch and discard attributed-body blobs."""
    decoded: list[dict[str, Any]] = []
    for r in rows:
        date_unix = _source_date_unix(r["date_apple"])
        if date_unix is None:
            if dropped is not None:
                dropped.observe_invalid_date(int(r["rowid"]))
            continue
        d = dict(r)
        d["guid"] = _decode_required_source_text(
            d.pop("guid_blob"),
            storage_type=d.pop("guid_storage_type"),
            field="message guid",
            max_bytes=_DIRECT_MESSAGE_METADATA_MAX_BYTES,
        )
        for key, column, field in _DIRECT_MESSAGE_OPTIONAL_TEXT:
            d[key] = _decode_bounded_source_text(
                d.pop(f"{column}_blob"),
                storage_type=d.pop(f"{column}_storage_type"),
                field=field,
                max_bytes=_DIRECT_MESSAGE_METADATA_MAX_BYTES,
            )
        text_blob = d.pop("text_blob")
        raw_body = _decode_source_body(text_blob, d.pop("attributedBody"))
        d["_parent_quote_text"] = raw_body[: 2 * _REACTION_PARENT_TEXT_CHARS]
        d["text"] = raw_body
        if d.pop("text_truncated", 0):
            d["text"] += _SOURCE_TEXT_TRUNCATION_MARKER

        has_attachments = bool(d.pop("has_attachments", 0))
        has_body = bool(d.pop("has_attributed_body")) or bool((text_blob or b"").strip())
        if (
            not d.get("date_retracted")
            and int(d.get("date_edited") or 0) > 0
            and not has_body
            and not has_attachments
            and not d["associated_message_guid"]
        ):
            # Messages can record an unsend as an edit that leaves no body. A
            # body that is present but cannot be read is not that: the row
            # renders to nothing and the mirror keeps the text it has.
            d["date_retracted"] = d["date_edited"]
        attachment_metadata = attachments.get(int(d["rowid"]))
        if has_attachments and attachment_metadata is None:
            raise RuntimeError("source attachment metadata changed during the read")
        mime_types, has_generic_attachment = attachment_metadata or ([], False)
        d["attachment_types"] = json.dumps(mime_types)
        att_str = message_types.attachment_marker_text(
            mime_types,
            has_generic_attachment=has_generic_attachment,
        )
        if att_str:
            d["text"] = f"{d['text']} {att_str}".strip()

        if d.get("date_retracted"):
            # Unsent message — preserve the row so the UI can show "[unsent]"
            # but clear the body, which no longer reflects what the user sees.
            d["text"] = "[unsent]"

        d["date_unix"] = date_unix
        decoded.append(d)
    return decoded


def _decode_source_body(text_blob: bytes | None, attributed_body: bytes | None) -> str:
    """Decode a message's text column or, when that is blank, its attributed body.

    Other people write these bytes, so any that are not UTF-8 become
    replacement characters: one malformed message must not stop every sync.
    Identities and other metadata are still decoded strictly. The character
    Messages stores in place of an attachment is trimmed from both ends, so a
    body that is nothing else is blank.
    """
    text = (text_blob or b"").decode("utf-8", errors="replace")
    if not text.strip() and attributed_body:
        text = _decode_bounded_attributed_body(attributed_body)
    return text.strip(typedstream.EDGE_FILLER) if "\ufffc" in text else text


def _decode_bounded_attributed_body(
    body: bytes | bytearray | memoryview,
) -> str:
    raw = bytes(body)
    if len(raw) > config.CHAT_DB_MAX_ATTRIBUTED_BODY_BYTES:
        raise RuntimeError("chat.db attributed body exceeds configured byte limit")
    return _extract_attributed_body_text(raw)


def _fetch_direct_parent_messages(
    conn: sqlite3.Connection,
    guids: set[str],
) -> dict[str, dict[str, Any]]:
    """Fetch only the bounded parent snippets needed by one reaction batch."""
    # Trimmed placeholders must not make a cut snippet look complete.
    text_limit = 2 * _REACTION_PARENT_TEXT_CHARS
    parents: dict[str, dict[str, Any]] = {}
    ordered_guids = sorted(guids)
    parent_batch_size = _source_lookup_batch_size()
    for batch in db.batched(ordered_guids, parent_batch_size):
        placeholders = db._sql_placeholders(batch)
        cursor = conn.execute(
            "SELECT typeof(guid) AS guid_storage_type,"
            "substr(CAST(guid AS BLOB),1,?) AS guid_blob,"
            "CAST(substr(text,1,?) AS BLOB) AS text_blob,"
            "CASE WHEN text IS NULL OR TRIM(text)='' "
            "THEN substr(attributedBody,1,?) ELSE NULL END AS attributedBody,"
            "date AS date_apple,date_retracted "
            f"FROM message WHERE guid IN ({placeholders})",
            [
                _DIRECT_MESSAGE_METADATA_MAX_BYTES + 1,
                text_limit,
                config.CHAT_DB_MAX_ATTRIBUTED_BODY_BYTES + 1,
                *batch,
            ],
        )
        for rows in _iter_bounded_direct_row_batches(cursor):
            for row in rows:
                guid = _decode_required_source_text(
                    row["guid_blob"],
                    storage_type=row["guid_storage_type"],
                    field="parent message guid",
                    max_bytes=_DIRECT_MESSAGE_METADATA_MAX_BYTES,
                )
                parents[guid] = {
                    "text": _decode_source_body(row["text_blob"], row["attributedBody"])[
                        :text_limit
                    ],
                    "date_unix": _source_date_unix(row["date_apple"]) or 0.0,
                    "date_retracted": row["date_retracted"],
                }
    return parents


def _finalize_direct_message_batch(
    decoded: list[dict[str, Any]],
    fetched_parents: dict[str, dict[str, Any]],
    dropped: _DroppedSourceRows | None = None,
    *,
    purge_cutoff: float = 0.0,
) -> list[dict[str, Any]]:
    """Render reactions and remove source rows with no searchable content.

    Removed rows are reported to ``dropped`` (see :class:`_DroppedSourceRows`
    for why the watermark may pass them).
    """
    # Prefer the selected row's pre-marker body over the parent lookup when
    # both are present, matching cross-batch reaction parent quotes.
    parent_by_guid = dict(fetched_parents)
    for d in decoded:
        quote_text = d.pop("_parent_quote_text", None)
        if d.get("guid"):
            parent_by_guid[d["guid"]] = {
                "text": d.get("text") if quote_text is None else quote_text,
                "date_unix": d["date_unix"],
                "date_retracted": d.get("date_retracted"),
                "_raw_quote": quote_text,
            }
            d["_raw_parent_quote"] = quote_text
    # A quote would bring back text that was unsent or purged.
    parent_by_guid = {
        guid: parent
        for guid, parent in parent_by_guid.items()
        if not parent["date_retracted"] and not _is_purged(parent["date_unix"], purge_cutoff)
    }
    result: list[dict[str, Any]] = []
    for d in decoded:
        rendered = _render_reaction(d, parent_by_guid)
        if rendered is not None:
            d["text"] = rendered
            d.pop("_raw_parent_quote", None)
        elif d.get("associated_message_guid") and message_types.is_tapback_type(
            d.get("associated_message_type")
        ):
            # Unknown values inside Apple's reserved reaction range are
            # metadata, not searchable/actionable message content.
            d.pop("_raw_parent_quote", None)
            if dropped is not None:
                dropped.observe(d)
            continue
        if d.get("text") and str(d["text"]).strip():
            result.append(d)
        else:
            d.pop("_raw_parent_quote", None)
            if dropped is not None:
                dropped.observe(d)
    return result


# Chunking: time-bounded with natural breaks.

_CHUNK_PARTICIPANTS_MAX_CHARS = 4_096
_MIRROR_SENDER_MAX_CHARS = 512
_MIRROR_DISPLAY_NAME_MAX_CHARS = 16_384
_MIRROR_PARTICIPANTS_MAX_CHARS = 65_536


def _mirror_chunk_message_cursor(
    conn: sqlite3.Connection,
    chat_id: int,
    *,
    after_ts: float | None = None,
) -> sqlite3.Cursor:
    """Select only bounded fields consumed by the chunk builder."""
    where = "chat_id=?"
    params: list[Any] = [
        _MIRROR_SENDER_MAX_CHARS,
        config.CHAT_DB_MAX_TEXT_CHARS,
        chat_id,
    ]
    if after_ts is not None:
        where += " AND date_unix>=?"
        params.append(after_ts)
    return conn.execute(
        f"""
        SELECT rowid,date_unix,is_from_me,
               substr(sender_handle,1,?) AS sender_handle,
               substr(text,1,?) AS text
        FROM messages
        WHERE {where}
        ORDER BY date_unix,rowid
        """,
        params,
    )


def _mirror_chat_metadata(conn: sqlite3.Connection, chat_id: int) -> tuple[str, str]:
    """Read bounded display metadata for one chunk-building pass."""
    row = conn.execute(
        "SELECT substr(display_name,1,?) AS display_name,"
        "substr(participants,1,?) AS participants FROM chats WHERE chat_id=?",
        (_MIRROR_DISPLAY_NAME_MAX_CHARS, _MIRROR_PARTICIPANTS_MAX_CHARS, chat_id),
    ).fetchone()
    if row is None:
        return "", ""
    return str(row["display_name"] or ""), str(row["participants"] or "")


def _truncate_chunk_component(value: str, limit: int) -> str:
    """Bound display metadata while keeping the final chunk hard-capped."""
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    if limit == 1:
        return value[:1]
    return value[: limit - 1] + "…"


def _render_message_segments(
    message: dict[str, Any],
    contacts: dict[str, str],
    line_capacity: int,
) -> list[str]:
    """Render one message into lossless body segments that each fit a line.

    A body-less message renders no line: sync never mirrors one, and archived
    rows blanked by a repair must not leave empty ``Sender:`` lines.
    """
    text = str(message.get("text") or "")
    if not text.strip():
        return []
    try:
        timestamp = datetime.fromtimestamp(message["date_unix"], tz=UTC)
    except (OSError, OverflowError, ValueError):
        # Sync no longer mirrors a row whose date Python cannot represent, but
        # one stored by an earlier version must not abort every rebuild of
        # its chat; it stays searchable through FTS and renders no line.
        return []
    sender = _resolve_sender(message, contacts)
    prefix = f"[{timestamp.strftime('%Y-%m-%d %H:%M')}] {sender}: "
    prefix = _truncate_chunk_component(prefix, min(256, max(0, line_capacity // 2)))
    body_capacity = max(1, line_capacity - len(prefix))
    return [
        prefix + text[start : start + body_capacity] for start in range(0, len(text), body_capacity)
    ]


def _iter_built_chunks(
    sorted_messages: Iterable[dict[str, Any]],
    chat_id: int,
    chat_label: str,
    participants_str: str,
    contacts: dict[str, str],
    *,
    start_chunk_index: int = 0,
) -> Iterator[dict[str, Any]]:
    """Yield chunks from messages already ordered by ``(date_unix, rowid)``."""
    max_msgs = config.CHUNK_MAX_MESSAGES
    max_secs = config.CHUNK_MAX_HOURS * 3600
    gap_secs = config.CHUNK_GAP_MINUTES * 60
    max_chars = config.CHUNK_MAX_CHARS

    # Resolved participants are constant across all chunks for a given chat;
    # compute once outside the per-chunk flush.
    resolved_participants = format_participants(participants_str, contacts)
    raw_header = f"[Chat: {chat_label} | Participants: {resolved_participants}]"
    # Keep pathological labels/participant lists from consuming the whole
    # chunk. Normal headers remain untouched; oversized metadata gets at most
    # half the document (and never more than 512 characters).
    header_budget = min(512, max(0, max_chars // 2))
    header_line = _truncate_chunk_component(raw_header, header_budget)
    header_separator = 1 if header_line else 0
    line_capacity = max(
        1,
        max_chars - len(header_line) - header_separator,
    )

    current: list[tuple[dict[str, Any], str]] = []
    chunk_start_ts: float = 0
    current_chars: int = 0
    next_chunk_index = start_chunk_index

    def _flush() -> dict[str, Any] | None:
        nonlocal current, chunk_start_ts, current_chars, next_chunk_index
        if not current:
            return None
        idx = next_chunk_index
        next_chunk_index += 1
        lines = ([header_line] if header_line else []) + [line for _, line in current]
        document = "\n".join(lines)
        # Content-addressed IDs prevent a rebuilt positional chunk from
        # accidentally reusing an old LanceDB vector for different text.
        digest = hashlib.sha256(document.encode("utf-8")).hexdigest()[:16]
        chunk = {
            "chunk_id": f"{chat_id}_{idx}_{digest}",
            "chat_id": chat_id,
            "chunk_index": idx,
            "start_date_unix": current[0][0]["date_unix"],
            "end_date_unix": current[-1][0]["date_unix"],
            "participants": _truncate_chunk_component(
                participants_str or "",
                _CHUNK_PARTICIPANTS_MAX_CHARS,
            ),
            "document": document,
        }
        current = []
        chunk_start_ts = 0
        current_chars = 0
        return chunk

    for message in sorted_messages:
        for rendered_line in _render_message_segments(message, contacts, line_capacity):
            timestamp = message["date_unix"]
            should_flush = bool(current) and (
                (timestamp - current[-1][0]["date_unix"]) > gap_secs
                or (timestamp - chunk_start_ts) > max_secs
                or len(current) >= max_msgs
                or (current_chars + 1 + len(rendered_line)) > max_chars
            )
            chunk = _flush() if should_flush else None
            if chunk is not None:
                yield chunk

            if not current:
                chunk_start_ts = timestamp
                current_chars = len(header_line)
            current_chars += (1 if current or header_line else 0) + len(rendered_line)
            current.append((message, rendered_line))

    chunk = _flush()
    if chunk is not None:
        yield chunk


def _iter_cursor_dicts(cursor: sqlite3.Cursor) -> Iterator[dict[str, Any]]:
    """Yield SQLite rows one at a time so large text rows cannot multiply."""
    for row in cursor:
        yield dict(row)


def _chat_chunk_stream(
    mirror: sqlite3.Connection,
    chat_id: int,
    address_book: dict[str, str],
    *,
    after_ts: float | None = None,
    start_chunk_index: int = 0,
) -> Iterator[dict[str, Any]]:
    """Build one chat's chunks from its mirrored messages without buffering them."""
    display_name, participants = _mirror_chat_metadata(mirror, chat_id)
    label = display_name or format_participants(participants, address_book) or f"Chat {chat_id}"
    return _iter_built_chunks(
        _iter_cursor_dicts(_mirror_chunk_message_cursor(mirror, chat_id, after_ts=after_ts)),
        chat_id,
        label,
        participants,
        address_book,
        start_chunk_index=start_chunk_index,
    )


def _upsert_chunk_stream(
    mirror: sqlite3.Connection,
    chunks: Iterable[dict[str, Any]],
    produced_ids: set[str] | None = None,
) -> int:
    """Upsert a chunk iterator without retaining all generated documents.

    Returns how many rows were inserted or changed; identical chunks are left
    untouched. ``produced_ids`` collects every generated chunk ID.
    """
    pending: list[dict[str, Any]] = []
    written = 0
    for chunk in chunks:
        pending.append(chunk)
        if produced_ids is not None:
            produced_ids.add(chunk["chunk_id"])
        if len(pending) >= config.DELETE_BATCH_SIZE:
            written += db.upsert_chunks(mirror, pending)
            pending.clear()
    if pending:
        written += db.upsert_chunks(mirror, pending)
    return written


def _resolve_sender(msg: dict[str, Any], contacts: dict[str, str]) -> str:
    """Resolve a message sender to a display name, falling back to the handle.

    ``contacts`` is the mirror address book.
    """
    if msg.get("is_from_me"):
        return "Me"
    handle = str(msg.get("sender_handle") or "")
    if not handle:
        return "Unknown"
    return db.lookup_contact_name(contacts, handle) or handle


@functools.cache
def _lance_schema(vector_dim: int) -> pa.Schema:
    """Arrow schema of the semantic table; pyarrow loads only with LanceDB."""
    import pyarrow as pa

    return pa.schema(
        [
            pa.field("chunk_id", pa.string()),
            pa.field("chat_id", pa.string()),
            pa.field("chunk_index", pa.int64()),
            pa.field("start_date_unix", pa.float64()),
            pa.field("end_date_unix", pa.float64()),
            pa.field("start_date_iso", pa.string()),
            pa.field("end_date_iso", pa.string()),
            pa.field("participants", pa.string()),
            pa.field("text", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), vector_dim)),
        ]
    )


def _semantic_store_absent() -> bool:
    """Return whether no LanceDB data can exist to scrub or replace.

    Local-only installs never opted into semantic indexing and never created
    a store. Maintenance then has nothing to delete and must neither import
    LanceDB (no macOS x86_64 wheel) nor create an empty store. A store left
    behind by an earlier opt-in is still scrubbed.

    An empty directory holds no table, so it counts as absent: earlier
    versions of ``setup.sh`` created one on every install. Anything else at
    the path (a symlink, a file, a non-empty or unreadable directory) is
    treated as a store, so maintenance still reaches it or refuses it.
    """
    if config.ENABLE_SEMANTIC_INDEX:
        return False
    try:
        if not stat.S_ISDIR(os.lstat(config.LANCEDB_DIR).st_mode):
            return False
        with os.scandir(config.LANCEDB_DIR) as entries:
            return next(entries, None) is None
    except FileNotFoundError:
        return True
    except OSError:
        return False


def get_lance_db() -> DBConnection:
    """Connect to the owner-only LanceDB directory."""
    import lancedb

    config.secure_dir(config.LANCEDB_DIR)
    return lancedb.connect(str(config.LANCEDB_DIR))


_lance_table_cache: Table | None = None


def get_lance_table(lance_db: DBConnection | None = None) -> Table:
    """Get or create the messages table. Cached when ``lance_db`` is omitted."""
    global _lance_table_cache
    if lance_db is None and _lance_table_cache is not None:
        return _lance_table_cache
    cache_result = lance_db is None
    if lance_db is None:
        lance_db = get_lance_db()
    try:
        table = lance_db.open_table("messages")
    except (FileNotFoundError, ValueError):
        table = lance_db.create_table("messages", schema=_lance_schema(config.VECTOR_DIM))
    if cache_result:
        _lance_table_cache = table
    return table


def _set_semantic_index_health(
    conn: sqlite3.Connection,
    status: str,
    operation: str,
    **details: Any,
) -> None:
    """Persist the fail-closed semantic-read gate in the mirror transaction."""
    if status not in {"blocked", "ready"}:
        raise ValueError("semantic index health must be 'blocked' or 'ready'")
    db.put_integration_state(
        conn,
        config.SEMANTIC_INDEX_HEALTH_KEY,
        {"status": status, "operation": operation, **details},
    )


def _record_lance_cleanup(conn: sqlite3.Connection, status: str, **details: Any) -> None:
    """Persist the outcome of the latest LanceDB cleanup for the status tool."""
    db.put_integration_state(conn, "lance_cleanup", {"status": status, **details})


def _read_semantic_health(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Return the persisted semantic health; malformed values read as blocked."""
    try:
        value = db.get_integration_state(conn, config.SEMANTIC_INDEX_HEALTH_KEY)
    except ValueError:
        return {"status": "blocked"}
    if value is None:
        return None
    return value if isinstance(value, dict) else {"status": "blocked"}


def _semantic_index_is_blocked(conn: sqlite3.Connection) -> bool:
    """Treat pending rebuilds and malformed or non-ready health as blocked."""
    if db.has_pending_chunk_rebuilds(conn):
        return True
    health = _read_semantic_health(conn)
    return health is not None and health.get("status") != "ready"


def _mark_semantic_index_empty(conn: sqlite3.Connection, operation: str) -> None:
    """Record an empty (or absent) store: nothing embedded, nothing to delete."""
    conn.execute("UPDATE chunks SET embedded=0 WHERE embedded!=0")
    db.clear_all_vector_deletions(conn)
    _set_semantic_index_health(conn, "ready", operation)
    conn.commit()


def _reset_semantic_index(
    conn: sqlite3.Connection,
    *,
    operation: str,
) -> None:
    """Atomically gate semantic reads, replace LanceDB, then reopen the gate."""
    if db.has_pending_chunk_rebuilds(conn):
        raise RuntimeError("cannot reset semantic index while chunk rebuilds are pending")
    global _lance_table_cache
    _lance_table_cache = None
    if _semantic_store_absent():
        _mark_semantic_index_empty(conn, operation)
        return
    _set_semantic_index_health(conn, "blocked", operation)
    conn.commit()
    try:
        lance_db = get_lance_db()
        lance_db.drop_table("messages", ignore_missing=True)
        table = lance_db.create_table("messages", schema=_lance_schema(config.VECTOR_DIM))
        if table.count_rows() != 0:
            raise RuntimeError("new semantic table was not empty")
        _mark_semantic_index_empty(conn, operation)
        _lance_table_cache = table
    except Exception as error:  # noqa: BLE001  # LanceDB raises arbitrary errors; rolled back and health recorded
        conn.rollback()
        _lance_table_cache = None
        try:
            _set_semantic_index_health(
                conn,
                "blocked",
                operation,
                error=type(error).__name__,
            )
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
        raise RuntimeError("semantic index reset failed; semantic search remains blocked") from None


# Blocked labels that earlier versions wrote while vector deletions were
# outstanding. Those deletions now live in ``semantic_pending_deletions``, and
# the next embedding pass reconciles the whole store and reopens reads, so an
# error-free legacy label needs no full reset (which would re-upload every
# chunk). Current code never writes these labels.
_LEGACY_QUEUE_BACKED_OPERATIONS = frozenset(
    {"chunk_rebuild", "pending_vector_deletion", "source_deletion"}
)


def _reset_semantic_index_if_blocked(conn: sqlite3.Connection) -> None:
    if not _semantic_index_is_blocked(conn):
        return
    if not config.ENABLE_SEMANTIC_INDEX and not _semantic_store_absent():
        # Routine syncs never load a dormant store. Queued vector deletions
        # and the closed read gate wait for the next run that uses LanceDB.
        print("  Semantic index maintenance deferred until semantic indexing is enabled")
        return
    health = _read_semantic_health(conn) or {}
    if (
        health.get("operation") in _LEGACY_QUEUE_BACKED_OPERATIONS
        and "error" not in health
        and config.ENABLE_SEMANTIC_INDEX
        and not db.has_pending_chunk_rebuilds(conn)
    ):
        return
    print("  Resetting blocked semantic index...")
    _reset_semantic_index(conn, operation="sync_recovery")


def _drain_pending_vector_deletions(
    conn: sqlite3.Connection,
    *,
    maintenance: bool = False,
) -> int:
    """Delete the queued vectors of removed chunks from LanceDB; return how many.

    Queued rows alone keep semantic reads blocked, so no health state is
    written. Routine runs load LanceDB only with semantic indexing enabled;
    maintenance commands that open the store anyway pass ``maintenance``.
    One projection scan streams the stored IDs in bounded batches; each
    batch is matched against the queue in SQLite, and only queued IDs whose
    chunk no longer exists are deleted and then verified. Neither the queue
    nor the store's ID set is ever held in memory as a whole.
    """
    if not (config.ENABLE_SEMANTIC_INDEX or maintenance):
        return 0
    if not db.has_pending_vector_deletions(conn):
        return 0
    targeted = 0
    if not _semantic_store_absent():
        try:
            table = get_lance_table()
            for stored_ids in _iter_lance_chunk_ids(table):
                doomed = db.doomed_vector_deletions(conn, stored_ids)
                if not doomed:
                    continue
                targeted += len(doomed)
                _delete_lance_chunks(table, doomed)
                if _remaining_lance_chunks(table, doomed):
                    raise RuntimeError("semantic rows remain after deletion")
        except Exception as error:  # noqa: BLE001  # LanceDB raises arbitrary errors; rolled back and state recorded
            conn.rollback()
            _record_lance_cleanup(conn, "error", targeted=targeted, error=type(error).__name__)
            conn.commit()
            raise RuntimeError(
                "semantic cleanup failed; queued vector deletions keep search blocked"
            ) from None
        _record_lance_cleanup(conn, "ok", targeted=targeted, deleted=targeted)
    # Sync is the only queue writer and holds the sync lock, so everything
    # queued was either deleted above, re-created, or already absent.
    db.clear_all_vector_deletions(conn)
    conn.commit()
    return targeted


# Chunk IDs are generated as ``{chat_id}_{index}_{digest}``. Keep corrupted
# mirror values short and within a conservative ASCII alphabet so they cannot
# inflate or escape a LanceDB filter expression.
_CHUNK_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,128}")


def _quote_chunk_id(cid: str) -> str | None:
    """Return a LanceDB-safe quoted chunk_id literal, or None if invalid."""
    if not isinstance(cid, str) or not _CHUNK_ID_RE.fullmatch(cid):
        return None
    # Standard SQL escaping: double any single quotes (defence in depth).
    return "'" + cid.replace("'", "''") + "'"


_LANCE_DELETE_BATCH = 500
# Number of new chunks above which we automatically rebuild the LanceDB
# FTS index. The rebuild scans every row, so we batch it; below the
# threshold the existing index is good enough until ``--rebuild-fts``.
_FTS_REBUILD_THRESHOLD = 50


def _iter_lance_chunk_ids(table: Table) -> Iterator[list[str]]:
    """Stream validated chunk IDs from a projection scan; vectors never load."""
    reader = table.search().select(["chunk_id"]).to_batches(batch_size=config.DELETE_BATCH_SIZE)
    for record_batch in reader:
        column_index = record_batch.schema.get_field_index("chunk_id")
        if column_index < 0:
            raise RuntimeError("semantic index projection omitted chunk identifiers")
        chunk_ids = record_batch.column(column_index).to_pylist()
        if any(_quote_chunk_id(chunk_id) is None for chunk_id in chunk_ids):
            raise RuntimeError("semantic index contains an invalid chunk identifier")
        yield chunk_ids


def _iter_chunk_literal_batches(chunk_ids: list[str]) -> Iterator[tuple[list[str], list[str]]]:
    """Yield ``(batch, quoted literals of its valid IDs)`` in filter-sized batches."""
    for batch in db.batched(chunk_ids, _LANCE_DELETE_BATCH):
        yield batch, [q for q in (_quote_chunk_id(c) for c in batch) if q]


def _delete_lance_chunks(table: Table, chunk_ids: list[str]) -> int:
    """Batched-delete LanceDB rows by chunk_id.

    Returns how many valid IDs were covered by successful delete calls;
    callers confirm absence with :func:`_remaining_lance_chunks`. Falls back
    to per-id deletes when a batch fails so one bad literal can't abort the
    whole sweep.
    """
    deleted = 0
    for _batch, literals in _iter_chunk_literal_batches(chunk_ids):
        if not literals:
            continue
        try:
            table.delete(f"chunk_id IN ({','.join(literals)})")
            deleted += len(literals)
        except Exception as error:  # noqa: BLE001  # LanceDB delete errors are retried per chunk below
            print(
                f"  Warning: LanceDB batch delete failed "
                f"({type(error).__name__}); retrying individually",
                file=sys.stderr,
            )
            for lit in literals:
                try:
                    table.delete(f"chunk_id = {lit}")
                    deleted += 1
                except Exception as item_error:  # noqa: BLE001  # logged; reconciliation re-queues the chunk
                    print(
                        f"  Warning: LanceDB chunk delete failed ({type(item_error).__name__})",
                        file=sys.stderr,
                    )
    return deleted


def _remaining_lance_chunks(table: Table, chunk_ids: list[str]) -> int:
    """Count targeted rows after deletion without materializing vectors."""
    remaining = 0
    for batch, literals in _iter_chunk_literal_batches(chunk_ids):
        remaining += len(batch) - len(literals)
        if literals:
            remaining += table.count_rows(f"chunk_id IN ({','.join(literals)})")
    return remaining


def _delete_semantic_chunks_fail_closed(
    conn: sqlite3.Connection,
    chunk_ids: list[str],
    *,
    operation: str,
) -> int:
    """Delete exact semantic rows, leaving reads blocked for compaction.

    The gate stays closed afterwards: the caller must still purge old Lance
    versions before semantic reads can resume.
    """
    targets = sorted(set(chunk_ids))
    if not targets or _semantic_store_absent():
        # No store exists, so no vector can hold these chunks.
        return 0

    _set_semantic_index_health(
        conn,
        "blocked",
        operation,
        targeted=len(targets),
    )
    conn.commit()
    deleted = 0
    try:
        table = get_lance_table()
        deleted = _delete_lance_chunks(table, targets)
        remaining = _remaining_lance_chunks(table, targets)
        if remaining:
            raise RuntimeError("semantic rows remain after deletion")
        _set_semantic_index_health(
            conn,
            "blocked",
            operation,
            targeted=len(targets),
            deleted=deleted,
            phase="pending_compaction",
        )
        _record_lance_cleanup(conn, "ok", targeted=len(targets), deleted=deleted)
        conn.commit()
        return deleted
    except Exception as error:  # noqa: BLE001  # LanceDB raises arbitrary errors; rolled back and health recorded
        conn.rollback()
        _set_semantic_index_health(
            conn,
            "blocked",
            operation,
            targeted=len(targets),
            deleted=deleted,
            error=type(error).__name__,
        )
        _record_lance_cleanup(
            conn,
            "error",
            targeted=len(targets),
            deleted=deleted,
            error=type(error).__name__,
        )
        conn.commit()
        raise RuntimeError("semantic cleanup failed; semantic search remains blocked") from None


def _cleanup_lance_stale(conn: sqlite3.Connection, table: Table) -> int:
    """Reconcile disk-backed SQLite and LanceDB chunk-ID inventories.

    Stale Lance rows are deleted. SQLite rows incorrectly marked embedded
    despite being absent from Lance are reset for the next embedding pass.
    Returns the number of stale Lance rows deleted. Any uncertain or partial
    repair blocks semantic reads.
    """
    scratch: sqlite3.Connection | None = None
    scratch_path: Path | None = None
    try:
        config.secure_dir(config.DATA_DIR)
        with tempfile.NamedTemporaryFile(
            dir=config.DATA_DIR,
            prefix=".lance-cleanup-",
            suffix=".sqlite",
            delete=False,
        ) as scratch_file:
            scratch_path = Path(scratch_file.name)
        scratch = sqlite3.connect(scratch_path)
        scratch.execute("PRAGMA journal_mode=OFF")
        scratch.execute("PRAGMA synchronous=OFF")
        scratch.executescript(
            """
            CREATE TABLE valid_ids (
                chunk_id TEXT PRIMARY KEY,
                embedded INTEGER NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE lance_ids (
                chunk_id TEXT PRIMARY KEY
            ) WITHOUT ROWID;
            """
        )

        valid_cursor = conn.execute("SELECT chunk_id,embedded FROM chunks ORDER BY chunk_id")
        while rows := valid_cursor.fetchmany(config.DELETE_BATCH_SIZE):
            valid_batch = [(row[0], int(row[1])) for row in rows]
            if any(
                _quote_chunk_id(chunk_id) is None or embedded not in {0, 1}
                for chunk_id, embedded in valid_batch
            ):
                raise RuntimeError("mirror contains an invalid chunk identifier")
            scratch.executemany(
                "INSERT INTO valid_ids(chunk_id,embedded) VALUES(?,?)",
                valid_batch,
            )

        # Consume Lance's RecordBatchReader incrementally so vectors and the
        # complete identifier set never enter Python memory.
        for lance_batch in _iter_lance_chunk_ids(table):
            scratch.executemany(
                "INSERT OR IGNORE INTO lance_ids(chunk_id) VALUES(?)",
                ((chunk_id,) for chunk_id in lance_batch),
            )
        scratch.commit()

        # Stored in Lance without a live chunk / marked embedded but not stored.
        stale_rows = (
            "FROM lance_ids lance LEFT JOIN valid_ids valid USING(chunk_id) "
            "WHERE valid.chunk_id IS NULL"
        )
        missing_rows = (
            "FROM valid_ids valid LEFT JOIN lance_ids lance USING(chunk_id) "
            "WHERE valid.embedded=1 AND lance.chunk_id IS NULL"
        )
        stale_count = int(scratch.execute(f"SELECT COUNT(*) {stale_rows}").fetchone()[0])
        missing_count = int(scratch.execute(f"SELECT COUNT(*) {missing_rows}").fetchone()[0])
        if stale_count:
            _set_semantic_index_health(
                conn,
                "blocked",
                "lance_reconcile",
                stale_targeted=stale_count,
                missing_from_lance=missing_count,
            )
            conn.commit()
        deleted = 0
        while True:
            stale_batch = [
                str(row[0])
                for row in scratch.execute(
                    f"SELECT lance.chunk_id {stale_rows} ORDER BY lance.chunk_id LIMIT ?",
                    (config.DELETE_BATCH_SIZE,),
                ).fetchall()
            ]
            if not stale_batch:
                break
            deleted += _delete_lance_chunks(table, stale_batch)
            if _remaining_lance_chunks(table, stale_batch):
                raise RuntimeError("semantic rows remain after stale cleanup")
            placeholders = db._sql_placeholders(stale_batch)
            scratch.execute(
                f"DELETE FROM lance_ids WHERE chunk_id IN ({placeholders})",
                stale_batch,
            )
            scratch.commit()
        if deleted < stale_count:
            raise RuntimeError("semantic stale cleanup was incomplete")
        reset_for_embedding = 0
        while True:
            missing_batch = [
                str(row[0])
                for row in scratch.execute(
                    f"SELECT valid.chunk_id {missing_rows} ORDER BY valid.chunk_id LIMIT ?",
                    (config.DELETE_BATCH_SIZE,),
                ).fetchall()
            ]
            if not missing_batch:
                break
            placeholders = db._sql_placeholders(missing_batch)
            reset_cursor = conn.execute(
                f"UPDATE chunks SET embedded=0 WHERE embedded=1 AND chunk_id IN ({placeholders})",
                missing_batch,
            )
            if reset_cursor.rowcount != len(missing_batch):
                raise RuntimeError("semantic missing-row repair was incomplete")
            scratch.execute(
                f"UPDATE valid_ids SET embedded=0 WHERE chunk_id IN ({placeholders})",
                missing_batch,
            )
            scratch.commit()
            reset_for_embedding += len(missing_batch)
        if reset_for_embedding != missing_count:
            raise RuntimeError("semantic missing-row repair count was inconsistent")
        _set_semantic_index_health(
            conn,
            "ready",
            "lance_reconcile",
            stale_targeted=stale_count,
            stale_deleted=deleted,
            missing_from_lance=missing_count,
            reset_for_embedding=reset_for_embedding,
        )
        _record_lance_cleanup(
            conn,
            "ok",
            stale=stale_count,
            deleted=deleted,
            missing_from_lance=missing_count,
            reset_for_embedding=reset_for_embedding,
        )
        # Every stored ID is now a live chunk, so nothing queued remains.
        db.clear_all_vector_deletions(conn)
        conn.commit()
        if reset_for_embedding:
            print(f"  Queued {reset_for_embedding} missing semantic chunks for re-embedding")
        return deleted
    except Exception as error:  # noqa: BLE001  # LanceDB raises arbitrary errors; rolled back and logged
        print(
            f"  Warning: LanceDB reconciliation failed ({type(error).__name__})",
            file=sys.stderr,
        )
        conn.rollback()
        try:
            _set_semantic_index_health(
                conn,
                "blocked",
                "lance_reconcile",
                error=type(error).__name__,
            )
            _record_lance_cleanup(conn, "error", error=type(error).__name__)
            conn.commit()
        except sqlite3.Error:
            pass
        raise RuntimeError("semantic cleanup failed; semantic search remains blocked") from None
    finally:
        if scratch is not None:
            scratch.close()
        if scratch_path is not None:
            try:
                scratch_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                print(
                    "  Warning: could not remove LanceDB cleanup scratch file "
                    f"({type(cleanup_error).__name__})",
                    file=sys.stderr,
                )


def _embedding_disclosure_marker() -> Path:
    """Per-install acknowledgement marker, resolved against the live DATA_DIR."""
    return config.DATA_DIR / ".embedding_disclosure_acked"


def _embedding_disclosure_if_needed() -> None:
    """Disclose once per install that embedding uploads message bodies to OpenAI."""
    limit = config.EMBED_MAX_BYTES
    config.disclose_once(
        _embedding_disclosure_marker(),
        (
            "NOTICE: embedding sends message bodies to OpenAI.",
            f"Each chunk (up to {limit} UTF-8 bytes) is POSTed to api.openai.com for",
            f"embedding via the '{config.EMBED_MODEL}' model.",
            "Disable IMSG_ENABLE_SEMANTIC_INDEX to keep search local.",
        ),
        label="embedding",
    )


def embed_and_upsert(conn: sqlite3.Connection, *, force_fts_rebuild: bool = False) -> int:
    """Embed unembedded chunks and upsert into LanceDB.

    Args:
        conn: SQLite connection.
        force_fts_rebuild: Force FTS index rebuild regardless of chunk count.

    Returns the number of chunks processed.

    """
    if db.has_pending_chunk_rebuilds(conn):
        raise RuntimeError("cannot embed chunks while chunk rebuilds are pending")
    if not config.ENABLE_SEMANTIC_INDEX:
        print("  Semantic indexing disabled — using local FTS only")
        return 0

    table = get_lance_table()
    fingerprint = config.current_embedding_fingerprint()
    try:
        prior_fingerprint = db.get_integration_state(conn, config.EMBEDDING_FINGERPRINT_KEY)
    except ValueError:
        prior_fingerprint = None
    if prior_fingerprint != fingerprint and table.count_rows() > 0:
        raise RuntimeError(
            "embedding configuration is missing or changed; "
            "run --rebuild-local-index before semantic indexing"
        )
    db.put_integration_state(conn, config.EMBEDDING_FINGERPRINT_KEY, fingerprint)
    conn.commit()
    # Clean up stale LanceDB entries even when no embeddings are pending:
    # full source reconciliation can remove chunks without adding new ones.
    stale_count = _cleanup_lance_stale(conn, table)
    if stale_count:
        print(f"  Removed {stale_count} stale LanceDB entries")

    if not config.OPENAI_API_KEY:
        print("  Semantic indexing enabled but OPENAI_API_KEY is unset")
        _ensure_lance_fts_index(table, total=0, force_fts_rebuild=force_fts_rebuild)
        return 0

    rows = db.get_unembedded_chunks(conn, limit=config.EMBED_BATCH)
    if not rows:
        print("  No new chunks to embed")
        _ensure_lance_fts_index(table, total=0, force_fts_rebuild=force_fts_rebuild)
        return 0

    _embedding_disclosure_if_needed()

    total = 0
    batch_number = 0
    deadline = time.monotonic() + config.EMBED_MAX_RUNTIME_SECONDS
    while rows:
        if batch_number >= config.EMBED_MAX_REQUESTS_PER_RUN:
            print(
                "  Embedding request cap reached; remaining chunks stay pending for the next sync"
            )
            break
        remaining_seconds = deadline - time.monotonic()
        if remaining_seconds <= 0:
            print(
                "  Embedding runtime budget reached; remaining chunks stay pending "
                "for the next sync"
            )
            break
        batch_number += 1
        texts = [row["document"] for row in rows]
        print(f"  Embedding batch {batch_number} ({len(rows)} chunks)...")

        # A later sync resumes any chunk a failed batch leaves unembedded.
        vectors = openai_client.embed_texts(
            texts,
            timeout_seconds=min(
                openai_client.OPENAI_TIMEOUT_SECONDS,
                remaining_seconds,
            ),
        )

        records = []
        for row, vector in zip(rows, vectors, strict=True):
            start_dt = datetime.fromtimestamp(row["start_date_unix"], tz=UTC)
            end_dt = datetime.fromtimestamp(row["end_date_unix"], tz=UTC)
            records.append(
                {
                    "chunk_id": row["chunk_id"],
                    "chat_id": str(row["chat_id"]),
                    "chunk_index": row["chunk_index"],
                    "start_date_unix": row["start_date_unix"],
                    "end_date_unix": row["end_date_unix"],
                    "start_date_iso": start_dt.isoformat(),
                    "end_date_iso": end_dt.isoformat(),
                    "participants": row["participants"] or "",
                    "text": row["document"],
                    "vector": vector,
                }
            )

        table.merge_insert(
            "chunk_id"
        ).when_matched_update_all().when_not_matched_insert_all().execute(records)

        db.mark_chunks_embedded(conn, [row["chunk_id"] for row in rows])
        total += len(rows)
        rows = db.get_unembedded_chunks(conn, limit=config.EMBED_BATCH)

    _ensure_lance_fts_index(table, total=total, force_fts_rebuild=force_fts_rebuild)
    return total


def _ensure_lance_fts_index(
    table: Table,
    *,
    total: int,
    force_fts_rebuild: bool,
) -> None:
    """Ensure the LanceDB FTS index exists, rebuilding when forced or above threshold."""
    has_fts = any(getattr(idx, "index_type", None) == "FTS" for idx in table.list_indices())
    needs_initial_fts = not has_fts and (total > 0 or table.count_rows() > 0)
    if force_fts_rebuild or total >= _FTS_REBUILD_THRESHOLD or needs_initial_fts:
        action = "Creating" if not has_fts else "Rebuilding"
        print(f"  {action} FTS index ({total} new chunks)...")
        try:
            _create_fts_index(table)
        except Exception as error:  # noqa: BLE001  # LanceDB index errors are logged; search falls back
            print(
                f"  Warning: LanceDB FTS index creation failed ({type(error).__name__})",
                file=sys.stderr,
            )
    elif total > 0:
        print(
            f"  Skipping FTS rebuild ({total} chunks < "
            f"{_FTS_REBUILD_THRESHOLD} threshold, use --rebuild-fts to force)"
        )


def _create_fts_index(table: Table) -> None:
    """(Re)create the LanceDB full-text index on the ``text`` column.

    Native (non-tantivy) engine with term positions, stemming, and accent
    folding so phrase queries (``"wifi password"``) and word forms match.
    """
    # ``create_fts_index`` and its ``use_tantivy`` switch are deprecated in
    # LanceDB 0.36. Use the unified index API introduced before 0.34 so the
    # same code works across the supported upgrade boundary.
    from lancedb.index import FTS

    table.create_index(
        "text",
        config=FTS(with_position=True, stem=True, ascii_folding=True),
        replace=True,
    )


def rebuild_fts_index() -> None:
    """Rebuild the LanceDB full-text index used by hybrid search."""
    if _semantic_store_absent():
        print("Semantic indexing is disabled and no LanceDB index exists; nothing to rebuild.")
        return
    _drain_pending_vector_deletions(db.get_conn(), maintenance=True)
    table = get_lance_table()
    _create_fts_index(table)
    print("FTS index rebuilt.")


_DEFAULT_SYNC_STATE: dict[str, int | float] = {
    "last_rowid": 0,
    "last_edited_apple": 0,
    "last_message_unix": 0.0,
    "last_revision_sweep_unix": 0.0,
}


def load_state() -> dict[str, Any]:
    """Load and validate the sync watermarks, defaulting missing keys."""
    defaults = dict(_DEFAULT_SYNC_STATE)
    try:
        loaded = config.read_private_json(config.STATE_FILE)
        if not isinstance(loaded, dict):
            raise ValueError("root value is not an object")
        data = dict(loaded)
        for key, default in defaults.items():
            raw = data.get(key, default)
            if isinstance(raw, bool):
                raise ValueError(f"{key} is not numeric")
            data[key] = type(default)(raw)
            if not math.isfinite(data[key]) or data[key] < 0:
                raise ValueError(f"{key} is negative or non-finite")
        return data
    except FileNotFoundError:
        return defaults
    except config.PrivateFileError as e:
        # An unsafe/unreadable watermark must stop the run. Treating it as
        # absent could replay uploads or other background work indefinitely.
        raise RuntimeError("sync state could not be read safely") from e
    except (OverflowError, TypeError, ValueError, UnicodeError) as error:
        # Re-reading rows is idempotent. Starting from zero is safer than
        # trusting a partial/corrupt watermark and permanently skipping data.
        print(
            f"Warning: ignoring invalid sync state ({type(error).__name__})",
            file=sys.stderr,
        )
        return defaults


def save_state(state: dict[str, Any]) -> None:
    """Atomically persist the sync watermarks."""
    config.atomic_write_json(config.STATE_FILE, state)


def _record_sync_success(
    mirror: sqlite3.Connection,
    *,
    full: bool,
    source_conn: sqlite3.Connection,
) -> None:
    newest = mirror.execute(
        "SELECT (SELECT MAX(rowid) FROM messages) AS rowid,"
        "(SELECT MAX(date_unix) FROM messages) AS date_unix"
    ).fetchone()
    source = source_conn.execute(
        "SELECT (SELECT MAX(ROWID) FROM message) AS rowid,"
        "(SELECT MAX(date) FROM message) AS date_apple"
    ).fetchone()
    status = {
        "status": "ok",
        "full": full,
        "mirror_rowid": newest["rowid"],
        "mirror_newest_unix": newest["date_unix"],
        "source_rowid": source["rowid"],
        # MAX() over a column holding a stray TEXT value returns that text;
        # an unrepresentable newest date is reported as unknown, not fatal.
        "source_newest_unix": (
            _source_date_unix(source["date_apple"]) if source["date_apple"] is not None else None
        ),
    }
    db.put_integration_state(mirror, "last_sync", status)
    mirror.commit()


def reconcile_source_rows(
    source_conn: sqlite3.Connection,
    mirror: sqlite3.Connection,
    *,
    apply_deletions: bool = False,
    allow_mass_delete: bool = False,
) -> dict[str, Any]:
    """Compare the archive with chat.db; preserve missing rows by default."""
    temp_table = "_sync_source_rowids"
    savepoint = "reconcile_source_rows"
    # Mirror rows whose ROWID the source no longer has.
    missing_rows = (
        f"FROM messages m LEFT JOIN {temp_table} source ON source.rowid=m.rowid "
        "WHERE source.rowid IS NULL"
    )
    mirror.execute(f"SAVEPOINT {savepoint}")
    savepoint_active = True
    try:
        # SQLite's temporary table is connection-local and SQLite-managed.
        # This avoids holding both complete ROWID sets (and the missing-row
        # difference) as Python sets for a large archive.
        mirror.execute(f"DROP TABLE IF EXISTS temp.{temp_table}")
        mirror.execute(f"CREATE TEMP TABLE {temp_table}(rowid INTEGER PRIMARY KEY) WITHOUT ROWID")
        source_cursor = source_conn.execute("SELECT ROWID FROM message ORDER BY ROWID")
        source_rows = 0
        while rows := source_cursor.fetchmany(config.DELETE_BATCH_SIZE):
            mirror.executemany(
                f"INSERT INTO {temp_table}(rowid) VALUES(?)",
                ((int(row[0]),) for row in rows),
            )
            source_rows += len(rows)

        mirror_rows = int(mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        missing = mirror.execute(
            f"""
            SELECT COUNT(*) AS count,
                   MIN(m.date_unix) AS oldest,
                   MAX(m.date_unix) AS newest
            {missing_rows}
            """
        ).fetchone()
        missing_count = int(missing["count"])
        reconciliation = {
            "source_rows": source_rows,
            "mirror_rows": mirror_rows,
            "missing_from_source": missing_count,
            "oldest_missing_unix": missing["oldest"],
            "newest_missing_unix": missing["newest"],
            "policy": "apply" if apply_deletions else "archive",
            "deleted": 0,
        }
        if missing_count and apply_deletions:
            fraction = missing_count / max(1, mirror_rows)
            mass_delete = (
                missing_count > config.MAX_SOURCE_DELETE_COUNT
                or fraction > config.MAX_SOURCE_DELETE_FRACTION
            )
            if mass_delete and not allow_mass_delete:
                raise RuntimeError(
                    "refusing mass source deletion; rerun with --allow-mass-delete "
                    "after reviewing reconciliation"
                )

            deleted_guids = {
                str(row[0])
                for row in mirror.execute(f"SELECT m.guid {missing_rows} AND m.guid IS NOT NULL")
            }
            if deleted_guids:
                unquoted_updates: list[tuple[str, int]] = []
                unquoted_chats: set[int] = set()
                unquoted_locations: list[tuple[int, float]] = []
                for tapback in mirror.execute(
                    "SELECT m.rowid,m.chat_id,m.date_unix,m.text,m.associated_message_guid "
                    f"FROM messages m JOIN {temp_table} source ON source.rowid=m.rowid "
                    f"WHERE {message_types.tapback_sql('m')}"
                ):
                    if (
                        _reaction_parent_lookup_guid(tapback["associated_message_guid"])
                        in deleted_guids
                    ):
                        stripped_text = _without_reaction_quote(tapback["text"] or "")
                        if stripped_text != (tapback["text"] or ""):
                            unquoted_updates.append((stripped_text, int(tapback["rowid"])))
                            if tapback["chat_id"] is not None:
                                chat_id_val = int(tapback["chat_id"])
                                unquoted_chats.add(chat_id_val)
                                if tapback["date_unix"] is not None:
                                    unquoted_locations.append(
                                        (chat_id_val, float(tapback["date_unix"]))
                                    )
                if unquoted_updates:
                    mirror.executemany(
                        "UPDATE messages SET text=? WHERE rowid=?",
                        unquoted_updates,
                    )
                if unquoted_chats:
                    db.queue_chunk_rebuilds(
                        mirror,
                        unquoted_chats,
                        reason="source_deletion",
                    )
                if unquoted_locations:
                    _remove_chunks_holding(mirror, unquoted_locations)

            affected_cursor = mirror.execute(
                f"SELECT DISTINCT m.chat_id {missing_rows} AND m.chat_id IS NOT NULL "
                "ORDER BY m.chat_id"
            )
            while affected_rows := affected_cursor.fetchmany(config.DELETE_BATCH_SIZE):
                db.queue_chunk_rebuilds(
                    mirror,
                    [int(row["chat_id"]) for row in affected_rows],
                    reason="source_deletion",
                )
            # Read per chunk, not per missing row, so a large deletion costs
            # one pass over the messages; see ``_remove_chunks_holding``.
            _remove_chunks(
                mirror,
                [
                    str(row[0])
                    for row in mirror.execute(
                        f"SELECT c.chunk_id FROM chunks c WHERE EXISTS (SELECT 1 {missing_rows} "
                        "AND m.chat_id=c.chat_id AND m.date_unix "
                        "BETWEEN c.start_date_unix - ? AND c.end_date_unix + ?)",
                        db.CHUNK_SPAN_PARAMS,
                    )
                ],
            )

            deleted = 0
            while True:
                missing_batch = [
                    int(row["rowid"])
                    for row in mirror.execute(
                        f"SELECT m.rowid {missing_rows} ORDER BY m.rowid LIMIT ?",
                        (config.DELETE_BATCH_SIZE,),
                    ).fetchall()
                ]
                if not missing_batch:
                    break
                batch_deleted = db.delete_messages(mirror, missing_batch)
                if batch_deleted != len(missing_batch):
                    raise RuntimeError("source reconciliation deletion was incomplete")
                deleted += batch_deleted
            # The queue entries committed with these deletions keep semantic
            # reads blocked until the affected chats are rebuilt and the
            # removed chunks' vectors are gone.
            reconciliation["deleted"] = deleted
        db.put_integration_state(mirror, "source_reconciliation", reconciliation)
        mirror.execute(f"DROP TABLE temp.{temp_table}")
        mirror.execute(f"RELEASE SAVEPOINT {savepoint}")
        savepoint_active = False
        mirror.commit()
        return reconciliation
    except BaseException:
        if savepoint_active:
            mirror.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            mirror.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _initial_sync_state(*, full: bool) -> dict[str, Any]:
    return dict(_DEFAULT_SYNC_STATE) if full else load_state()


_INVALID_PURGE_STATE_MESSAGE = (
    "purge policy state is invalid; restore a finite non-negative "
    "JSON cutoff or rerun --purge-before with a reviewed cutoff"
)


def _parse_purge_cutoff_state(raw_value: object) -> float:
    """Parse the persisted retention boundary without relaxing it on error."""
    try:
        parsed = json.loads(raw_value)  # type: ignore[arg-type]
    except (TypeError, json.JSONDecodeError):
        raise RuntimeError(_INVALID_PURGE_STATE_MESSAGE) from None
    # bool subclasses int, so screen it out before the numeric check.
    if isinstance(parsed, bool) or not isinstance(parsed, int | float):
        raise RuntimeError(_INVALID_PURGE_STATE_MESSAGE)
    cutoff = float(parsed)
    if not math.isfinite(cutoff) or cutoff < 0:
        raise RuntimeError(_INVALID_PURGE_STATE_MESSAGE)
    return cutoff


_PURGE_CUTOFF_KEY = "purge_before_unix"


def _load_purge_cutoff(mirror: sqlite3.Connection) -> float:
    purge_row = mirror.execute(
        "SELECT value FROM integration_state WHERE key=?", (_PURGE_CUTOFF_KEY,)
    ).fetchone()
    return _parse_purge_cutoff_state(purge_row["value"]) if purge_row else 0.0


# Shortest gap between provider refreshes that sync starts on its own (no
# named contact, an address-book change, a new handle), so unreadable
# providers, file churn, or a run of unknown senders cost one provider read an
# hour instead of one per sync. The timer and the explicit flags are not held
# back.
_TRIGGERED_REFRESH_MIN_SECONDS = 3600.0
_ContactRefreshReason = Literal["explicit", "timer", "no_names", "addressbook", "new_handle"]


class _ContactRefresh(NamedTuple):
    """Why a run refreshes contact names, and the address book it saw when deciding.

    ``addressbook`` is ``db.apple_addressbook_fingerprint()`` at that moment.
    """

    reason: _ContactRefreshReason
    addressbook: str | None


# The reasons whose refresh always stores what the providers returned. Every
# other reason is one sync found by itself, and its refresh writes nothing
# when the providers return what the mirror already holds.
_STORING_REFRESH_REASONS: frozenset[_ContactRefreshReason] = frozenset({"explicit", "timer"})
# What the last refresh attempt saw: ``addressbook`` is the fingerprint of the
# Apple AddressBook files (None when they could not be listed) and
# ``contact_rowid`` the newest mirror contact at that time. Diagnostics
# (``index_status``) do not expose this key.
_CONTACT_REFRESH_TRIGGER_KEY = "contacts_refresh_trigger"


def _contact_refresh_ages(mirror: sqlite3.Connection) -> tuple[float | None, float | None]:
    """Return seconds since the last refresh attempt and since names were last stored.

    Either is None when it never happened. A refresh that stored names is
    also the attempt of that moment. A time in the future was recorded while
    the clock was wrong; it says nothing about when the refresh ran, so it
    counts as never.
    """
    now = time.time()
    # An aggregate without GROUP BY always returns one row.
    attempted, stored = mirror.execute(
        "SELECT MAX(updated_unix),MAX(CASE WHEN key=? THEN updated_unix END) "
        "FROM integration_state WHERE key IN (?,?) AND updated_unix<=?",
        (db.CONTACT_REFRESH_KEY, db.CONTACT_REFRESH_KEY, db.CONTACT_REFRESH_ATTEMPT_KEY, now),
    ).fetchone()
    return (
        None if attempted is None else now - attempted,
        None if stored is None else now - stored,
    )


def _max_contact_rowid(mirror: sqlite3.Connection) -> int:
    # Contacts are never deleted, so the implicit rowid only grows and a
    # ``VACUUM`` renumbers every row to the value it already has.
    return int(mirror.execute("SELECT COALESCE(MAX(rowid),0) FROM contacts").fetchone()[0])


def _contact_refresh_due(
    mirror: sqlite3.Connection, *, full: bool, address_book: Mapping[str, str]
) -> _ContactRefresh | None:
    """Return why this run should ask the contact providers for names, or None.

    Call it once this run's handles are in the mirror. ``explicit`` is
    ``--full``. ``timer`` is the first attempt ever, or one made
    ``IMSG_CONTACT_REFRESH_HOURS`` after the last attempt or, when one of
    the reasons below holds, after names were last stored. Those reasons are
    found by sync itself and start at most one refresh an hour:

    * ``addressbook``: the Apple AddressBook files differ from what the last
      attempt saw. An address book that cannot be fingerprinted never does.
    * ``no_names``: ``address_book`` is empty, so no contact has a name.
    * ``new_handle``: a handle was added since the last attempt. The
      comparison is against that attempt's record, not only this run, so a
      handle that arrives inside the hour is refreshed by the first run
      after it, and one the providers do not know causes no second refresh.
      Without a usable record the timer decides.
    """
    if full:
        return _ContactRefresh("explicit", db.apple_addressbook_fingerprint())
    attempt_age, stored_age = _contact_refresh_ages(mirror)
    interval = config.CONTACT_REFRESH_HOURS * 3600
    if attempt_age is not None and attempt_age < min(interval, _TRIGGERED_REFRESH_MIN_SECONDS):
        return None
    fingerprint = db.apple_addressbook_fingerprint()
    if attempt_age is None or attempt_age >= interval:
        return _ContactRefresh("timer", fingerprint)
    seen = db.get_integration_state_dict(mirror, _CONTACT_REFRESH_TRIGGER_KEY)
    seen_rowid = seen.get("contact_rowid")
    reason: _ContactRefreshReason
    if fingerprint is not None and fingerprint != seen.get("addressbook"):
        print("Apple address book changed since the last contact refresh")
        reason = "addressbook"
    elif not address_book:
        reason = "no_names"
    elif type(seen_rowid) is int and _max_contact_rowid(mirror) > seen_rowid:
        print("New handle since the last contact refresh")
        reason = "new_handle"
    else:
        return None
    # Every attempt restarts the timer, so an address book that is touched
    # every day would keep the timer's refresh from ever running. Counting
    # from the last stored names here bounds how long the mirror can go
    # without a refresh that stores its result.
    if stored_age is None or stored_age >= interval:
        reason = "timer"
    return _ContactRefresh(reason, fingerprint)


_FTS_CHECK_SECONDS = 24 * 3600.0


def _repair_fts_if_stale(mirror: sqlite3.Connection) -> None:
    """Rebuild the local FTS index when it no longer matches the messages.

    Compared once a day and whenever the SQLite library differs from the one
    that made the last comparison; see ``db.fts_index_matches_messages``.
    """
    age = db.fts_check_age(mirror)
    if age is not None and 0 <= age < _FTS_CHECK_SECONDS:
        return
    if db.fts_index_matches_messages(mirror):
        db.record_fts_check(mirror)
    else:
        print("Local full-text index did not match the messages; rebuilding it...")
        # A rebuild records the check itself.
        db.rebuild_fts(mirror)
    mirror.commit()


def _load_sync_address_book(mirror: sqlite3.Connection) -> dict[str, str]:
    print("Loading address book from mirror...")
    address_book = build_address_book_from_mirror(mirror)
    print(f"  Found {len(address_book)} contacts")
    if not address_book:
        print("  Warning: address book is empty — contact names won't resolve")
        print("  Authorize Contacts access or configure Google People credentials")
    return address_book


def _open_message_source() -> sqlite3.Connection:
    """Open ``chat.db`` read-only or fail with the stable source error."""
    chat_conn = _try_direct(config.CHAT_DB)
    if chat_conn is None:
        raise SourceUnavailableError(
            "cannot read chat.db; grant Full Disk Access to the parent app"
        )
    print("Using direct chat.db access")
    return chat_conn


def _sync_contact_phase(
    mirror: sqlite3.Connection,
    address_book: dict[str, str],
    source_conn: sqlite3.Connection,
    *,
    full: bool = False,
) -> tuple[dict[str, str], list[int]]:
    """Mirror the source's handles, then refresh their names when there is a reason to.

    Returns the address book this run names senders from, and the chats
    whose participants a refresh renamed.
    """
    db.upsert_contacts(
        mirror,
        (
            (
                handle["address"],
                db.lookup_contact_name(address_book, handle["address"]) or handle["address"],
                handle["handle_id"],
            )
            for handle in _iter_handles_direct(source_conn)
        ),
    )

    refresh = _contact_refresh_due(mirror, full=full, address_book=address_book)
    if refresh is None:
        if mirror.in_transaction:
            mirror.commit()
        return address_book, []
    # Provider refresh is non-interactive and preserves its last good
    # snapshot if Apple/Google is unavailable.
    mirror.commit()
    print("Refreshing contact names from Apple/Google providers...")
    updated, affected_chat_ids = _refresh_contact_names_with_affected_chats(
        mirror,
        addressbook=refresh.addressbook,
        skip_if_unchanged=refresh.reason not in _STORING_REFRESH_REASONS,
    )
    print(f"  Updated {updated} contact names")
    if not updated:
        # No display name changed, so the address book still holds them all.
        return address_book, affected_chat_ids
    return build_address_book_from_mirror(mirror), affected_chat_ids


def _refresh_contact_names_with_affected_chats(
    mirror: sqlite3.Connection,
    *,
    addressbook: str | None,
    allow_mass_clear: bool = False,
    skip_if_unchanged: bool = False,
) -> tuple[int, list[int]]:
    """Refresh names and resolve changed handles to exact affected chat IDs.

    ``addressbook`` is ``db.apple_addressbook_fingerprint()`` as read before
    this call, and is recorded as what the attempt saw. It must be read
    before the providers are, so an address-book change that lands during
    the refresh leaves a different fingerprint for the next run.

    ``skip_if_unchanged`` is set for a refresh sync found the reason for by
    itself, so an address book that was only touched, not edited, costs no
    writes.

    ``allow_mass_clear`` is set only for an explicit ``--refresh-names``: a
    scheduled refresh that would strip the name from many contacts at once is
    left unapplied by ``db.refresh_contact_names``.
    """
    trigger_state = {"addressbook": addressbook, "contact_rowid": _max_contact_rowid(mirror)}
    changed_addresses: set[str] = set()
    updated = db.refresh_contact_names(
        mirror,
        changed_addresses=changed_addresses,
        allow_mass_clear=allow_mass_clear,
        skip_if_unchanged=skip_if_unchanged,
    )
    # Recorded for every attempt that returns, whether or not it changed or
    # even kept anything: an attempt the providers could not serve, or one
    # that was rolled back, must not start another refresh on every run.
    db.put_integration_state(mirror, _CONTACT_REFRESH_TRIGGER_KEY, trigger_state)
    mirror.commit()
    return updated, db.chats_showing_handles(mirror, changed_addresses)


# Every sync that embeds adds a small fragment to the vector table, and each
# search reads all of them. LanceDB's own guidance is to optimize after about
# 20 writes.
_LANCE_COMPACT_MIN_SMALL_FRAGMENTS = 20


def _compact_lance_if_fragmented(mirror: sqlite3.Connection) -> bool:
    """Merge the vector table's small fragments once enough have piled up.

    ``optimize`` also adds rows written since the last index build to the
    table's full-text index. Older versions keep LanceDB's default seven-day
    retention, so a search process still holding the previous version keeps
    working; recording the maintenance makes it reopen the table. A failure
    costs only speed: it is logged and a later sync tries again.
    """
    if not config.ENABLE_SEMANTIC_INDEX or _semantic_index_is_blocked(mirror):
        return False
    try:
        table = get_lance_table()
        small_fragments = int(table.stats()["fragment_stats"]["num_small_fragments"])
        if small_fragments < _LANCE_COMPACT_MIN_SMALL_FRAGMENTS:
            return False
        print(f"  Compacting the semantic index ({small_fragments} small fragments)...")
        table.optimize()
    except Exception as error:  # noqa: BLE001  # LanceDB raises arbitrary errors; search works uncompacted
        print(
            f"  Warning: semantic index compaction failed ({type(error).__name__})",
            file=sys.stderr,
        )
        return False
    _set_semantic_index_health(mirror, "ready", "compaction")
    mirror.commit()
    return True


def _maintain_semantic_index(mirror: sqlite3.Connection, *, force_fts_rebuild: bool) -> int:
    """Apply queued deletions, recover a blocked index, embed pending chunks, then compact."""
    _drain_pending_vector_deletions(mirror)
    _reset_semantic_index_if_blocked(mirror)
    embedded = embed_and_upsert(mirror, force_fts_rebuild=force_fts_rebuild)
    _compact_lance_if_fragmented(mirror)
    return embedded


def _sync_chat_phase(
    mirror: sqlite3.Connection,
    source_conn: sqlite3.Connection,
) -> list[dict[str, Any]]:
    chats = fetch_chats_direct(source_conn)
    changed_chat_ids: list[int] = []
    for chat in chats:
        existing = mirror.execute(
            "SELECT guid,display_name,participants FROM chats WHERE chat_id=?",
            (chat["chat_id"],),
        ).fetchone()
        current = (
            chat.get("guid", ""),
            chat.get("display_name", ""),
            chat.get("participants", ""),
        )
        prior = (
            (
                existing["guid"] or "",
                existing["display_name"] or "",
                existing["participants"] or "",
            )
            if existing is not None
            else None
        )
        chat["_metadata_changed"] = prior != current
        if not chat["_metadata_changed"]:
            # Unchanged metadata means the participant junction rows were
            # built from this same participant string; rewriting them every
            # run would only churn the mirror.
            continue
        changed_chat_ids.append(int(chat["chat_id"]))
        db.upsert_chat(mirror, chat["chat_id"], *current)
    db.queue_chunk_rebuilds(
        mirror,
        changed_chat_ids,
        reason="chat_metadata",
    )
    print(f"  Synced {len(chats)} chats")
    return chats


# Newest already-read source rows whose identity is checked before each sync.
_SOURCE_IDENTITY_SAMPLE_ROWS = 200
_SOURCE_IDENTITY_CONFLICT_MESSAGE = (
    "source message GUID changed for an existing ROWID; "
    "no changes were written—review the source identity conflict "
    "recovery guidance in README.md"
)


def _reject_replaced_source(
    mirror: sqlite3.Connection,
    source_conn: sqlite3.Connection,
    *,
    purge_cutoff: float,
) -> None:
    """Stop before any write when chat.db is not the database the archive mirrors.

    A routine run reads only rows after the watermark, so a replacement with
    lower ROWIDs would look like a source with no news while its chats
    relabeled the archived ones. Only message GUIDs are compared: Messages
    can rewrite a chat's GUID in place.
    """
    newest_rowid = mirror.execute("SELECT MAX(rowid) FROM messages").fetchone()[0]
    if newest_rowid is None:
        return
    source_guids = {
        int(row["rowid"]): bytes(row["guid_blob"])
        for row in source_conn.execute(
            "SELECT ROWID AS rowid,date AS date_apple,typeof(guid) AS guid_storage_type,"
            "substr(CAST(guid AS BLOB),1,?) AS guid_blob "
            "FROM message WHERE ROWID<=? ORDER BY ROWID DESC LIMIT ?",
            (_DIRECT_MESSAGE_METADATA_MAX_BYTES + 1, newest_rowid, _SOURCE_IDENTITY_SAMPLE_ROWS),
        )
        if row["guid_storage_type"] == "text"
        and not _is_purged(_source_date_unix(row["date_apple"]) or 0.0, purge_cutoff)
    }
    compared = False
    for rowids in db.batched(list(source_guids)):
        for row in mirror.execute(
            f"SELECT rowid,guid FROM messages WHERE rowid IN ({db._sql_placeholders(rowids)})",
            rowids,
        ):
            if not row["guid"]:
                continue
            compared = True
            if str(row["guid"]).encode() != source_guids[int(row["rowid"])]:
                raise SourceIdentityConflictError(_SOURCE_IDENTITY_CONFLICT_MESSAGE)
    if source_guids and not compared:
        print(
            "Warning: could not confirm that chat.db is the database this archive mirrors: "
            "the archive holds none of its latest messages",
            file=sys.stderr,
        )


def _validate_direct_message_identities(
    mirror: sqlite3.Connection,
    messages: list[dict[str, Any]],
) -> None:
    """Reject source ROWID reuse before filtering can hide the conflict."""
    rowids = sorted(
        {int(message["rowid"]) for message in messages if message.get("rowid") is not None}
    )
    prior_guids: dict[int, str] = {}
    for batch in db.batched(rowids):
        placeholders = db._sql_placeholders(batch)
        for row in mirror.execute(
            f"SELECT rowid,guid FROM messages WHERE rowid IN ({placeholders})",
            batch,
        ).fetchall():
            if row["guid"]:
                prior_guids[int(row["rowid"])] = str(row["guid"])
    for message in messages:
        old_guid = prior_guids.get(int(message["rowid"]))
        incoming_guid = str(message.get("guid") or "")
        if old_guid and incoming_guid and old_guid != incoming_guid:
            raise SourceIdentityConflictError(_SOURCE_IDENTITY_CONFLICT_MESSAGE)
    _reject_relocated_guids(mirror, messages)


def _reject_relocated_guids(
    mirror: sqlite3.Connection,
    messages: list[dict[str, Any]],
) -> None:
    """Reject a source GUID the archive already holds under another ROWID.

    A restored or re-downloaded Messages database re-creates messages under
    new ROWIDs. The archive keeps the old row, so the upsert would otherwise
    fail on the unique GUID index with an opaque ``IntegrityError``, and
    replacing the old row could repeat an already delivered action.
    """
    incoming = {
        str(message["guid"]): int(message["rowid"])
        for message in messages
        if message.get("guid") and message.get("rowid") is not None
    }
    guids = sorted(incoming)
    for batch in db.batched(guids):
        placeholders = db._sql_placeholders(batch)
        for row in mirror.execute(
            f"SELECT rowid,guid FROM messages WHERE guid IN ({placeholders})",
            batch,
        ):
            if int(row["rowid"]) != incoming[str(row["guid"])]:
                raise SourceIdentityConflictError(
                    "source message GUID now belongs to a different ROWID; "
                    "no changes were written—review the source identity conflict "
                    "recovery guidance in README.md"
                )


def _attach_prior_message_locations(
    mirror: sqlite3.Connection,
    messages: list[dict[str, Any]],
) -> None:
    """Capture old chat/time provenance before an upsert can overwrite it."""
    rowids = sorted(
        {int(message["rowid"]) for message in messages if message.get("rowid") is not None}
    )
    prior: dict[int, tuple[int | None, float | None]] = {}
    for batch in db.batched(rowids):
        placeholders = db._sql_placeholders(batch)
        for row in mirror.execute(
            f"SELECT rowid,chat_id,date_unix FROM messages WHERE rowid IN ({placeholders})",
            batch,
        ).fetchall():
            prior[int(row["rowid"])] = (row["chat_id"], row["date_unix"])
    for message in messages:
        old_chat_id, old_date_unix = prior.get(int(message["rowid"]), (None, None))
        message["_prior_chat_id"] = old_chat_id
        message["_prior_date_unix"] = old_date_unix


def _message_chat_ids(messages: list[dict[str, Any]]) -> set[int]:
    """Return every current and prior chat named by change descriptors."""
    return {
        chat_id
        for message in messages
        for chat_id in (message.get("chat_id"), message.get("_prior_chat_id"))
        if chat_id is not None
    }


def _queue_message_chunk_rebuilds(
    mirror: sqlite3.Connection,
    messages: list[dict[str, Any]],
) -> int:
    """Queue current and prior chats before committing message mutations.

    A chunk that holds a message at a chat or time it is about to leave is
    removed here, in the transaction that moves the message. Returns the
    number of chunks removed.
    """
    removed = 0
    for batch in db.batched(messages):
        _attach_prior_message_locations(mirror, batch)
        db.queue_chunk_rebuilds(
            mirror,
            _message_chat_ids(batch),
            reason="message_mutation",
        )
        removed += _remove_chunks_holding(mirror, _vacated_locations(batch))
    return removed


_DIRECT_SYNC_DESCRIPTOR_FIELDS = (
    "rowid",
    "date_unix",
    "chat_id",
    "sender_handle",
    "date_edited",
    "date_retracted",
    "_prior_chat_id",
    "_prior_date_unix",
)

# Every mirrored column except the ROWID key.
_MIRROR_COMPARED_FIELDS = db.MESSAGE_COLUMNS[1:]


def _direct_sync_descriptor(message: dict[str, Any]) -> dict[str, Any]:
    """Keep coordinator metadata without retaining a second message body."""
    return {field: message.get(field) for field in _DIRECT_SYNC_DESCRIPTOR_FIELDS}


def _select_direct_message_updates(
    mirror: sqlite3.Connection,
    batch: list[dict[str, Any]],
    *,
    since_rowid: int,
) -> list[dict[str, Any]]:
    """Drop unchanged rows reread by the revision overlap/sweep."""
    rowids = [int(message["rowid"]) for message in batch]
    existing: dict[int, sqlite3.Row] = {}
    for subset in db.batched(rowids):
        placeholders = db._sql_placeholders(subset)
        for row in mirror.execute(
            f"SELECT rowid,{','.join(_MIRROR_COMPARED_FIELDS)} "
            f"FROM messages WHERE rowid IN ({placeholders})",
            subset,
        ):
            existing[int(row["rowid"])] = row
    selected: list[dict[str, Any]] = []
    for message in batch:
        rowid = int(message["rowid"])
        prior = existing.get(rowid)
        if prior is None or rowid > since_rowid:
            selected.append(message)
            continue
        if any(message.get(field) != prior[field] for field in _MIRROR_COMPARED_FIELDS):
            selected.append(message)
        else:
            message.pop("_raw_parent_quote", None)
    return selected


def _apple_revision_overlap_cutoff(watermark: int) -> int:
    """Subtract the configured wall-time overlap in Apple's observed units.

    An edit stamped in the future counts as made now: otherwise every real
    edit would stay below the watermark until that time had passed.
    """
    if watermark <= 0:
        return 0
    # Modern Messages stores nanoseconds since 2001; older schemas used
    # seconds. Preserve the source's apparent unit without converting epochs,
    # deciding the unit exactly as ``config.apple_to_unix`` does.
    unit = 1_000_000_000 if watermark > config.APPLE_NS_THRESHOLD else 1
    now = int((time.time() - config.APPLE_EPOCH_OFFSET) * unit)
    return max(0, min(int(watermark), now) - config.IMSG_REVISION_OVERLAP_HOURS * 3600 * unit)


def _report_reconciliation(reconciliation: dict[str, Any], *, apply_source_deletions: bool) -> None:
    missing_count = reconciliation["missing_from_source"]
    if missing_count and not apply_source_deletions:
        print(f"  Preserved {missing_count} archived messages missing from source chat.db")
    elif reconciliation["deleted"]:
        print(f"  Removed {reconciliation['deleted']} messages missing from source chat.db")


def _split_purged_messages(
    batch: list[dict[str, Any]],
    purge_cutoff: float,
    filtered_progress: _SourceProgress,
) -> tuple[list[dict[str, Any]], int]:
    """Drop rows dated before the retention cutoff; return kept rows and count."""
    if not purge_cutoff:
        return batch, 0
    retained_batch = []
    filtered_count = 0
    for message in batch:
        if _is_purged(float(message["date_unix"]), purge_cutoff):
            filtered_progress.observe(message)
            filtered_count += 1
        else:
            retained_batch.append(message)
    return retained_batch, filtered_count


def _updated_reaction_quote(text: str, new_parent_quote: str | None) -> str:
    """Replace or drop the trailing parent quote on a rendered tapback row."""
    unquoted = _without_reaction_quote(text)
    snippet = (new_parent_quote or "").strip()
    if not snippet:
        return unquoted
    if len(snippet) > _REACTION_PARENT_TEXT_CHARS:
        snippet = snippet[: _REACTION_PARENT_TEXT_CHARS - 3] + "..."
    return f"{unquoted} to: {snippet!r}"


def _reactions_quoting_unsent(
    mirror: sqlite3.Connection,
    batch: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return mirrored reactions whose parent this batch unsends or edits.

    A reaction's text quotes its parent, and the reaction row itself does not
    change in ``chat.db`` when the parent is unsent or edited. Call this before
    the batch is written; ``_raw_parent_quote`` is popped from ``batch`` items.
    """
    incoming = {int(message["rowid"]) for message in batch}
    raw_quotes_by_rowid = {
        int(message["rowid"]): message.pop("_raw_parent_quote", None) for message in batch
    }
    candidates = {
        int(message["rowid"]): message
        for message in batch
        if message.get("guid") and (message.get("date_retracted") or message.get("date_edited"))
    }
    if not candidates:
        return []
    new_quote_by_guid: dict[str, str | None] = {}
    for rowids in db.batched(list(candidates)):
        for row in mirror.execute(
            "SELECT rowid,text,COALESCE(date_retracted,0) AS was_retracted "
            f"FROM messages WHERE rowid IN ({db.sql_placeholders(rowids)})",
            rowids,
        ):
            rowid = int(row["rowid"])
            incoming_msg = candidates[rowid]
            guid = str(incoming_msg["guid"])
            if incoming_msg.get("date_retracted"):
                if not row["was_retracted"]:
                    new_quote_by_guid[guid] = None
            elif incoming_msg.get("text") != row["text"]:
                raw_quote = raw_quotes_by_rowid.get(rowid)
                new_quote_by_guid[guid] = (
                    str(incoming_msg.get("text") or "") if raw_quote is None else str(raw_quote)
                )
    if not new_quote_by_guid:
        return []
    updated_reactions: list[dict[str, Any]] = []
    for row in mirror.execute(
        f"SELECT {','.join(db.MESSAGE_COLUMNS)} FROM messages WHERE {message_types.tapback_sql()}"
    ):
        if int(row["rowid"]) in incoming:
            continue
        parent_guid = _reaction_parent_lookup_guid(row["associated_message_guid"])
        if parent_guid not in new_quote_by_guid:
            continue
        rewritten = _updated_reaction_quote(row["text"] or "", new_quote_by_guid[parent_guid])
        if rewritten != (row["text"] or ""):
            updated_reactions.append(dict(row) | {"text": rewritten})
    return updated_reactions


def _sync_message_phase(
    mirror: sqlite3.Connection,
    source_conn: sqlite3.Connection,
    *,
    full: bool,
    since_rowid: int,
    since_edited: int,
    purge_cutoff: float,
    apply_source_deletions: bool,
    allow_mass_delete: bool,
    revision_scan_from_rowid: int = 0,
    unsettled_from_rowid: int | None = None,
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    fetched_count = 0
    filtered_count = 0
    vacated_chunks = 0
    full_progress = _SourceProgress()
    # Rows read but not mirrored (purged, content-less, or undatable) still
    # move the watermarks through one body-free descriptor; a full sync folds
    # them into its single aggregate instead.
    skipped_progress = full_progress if full else _SourceProgress()
    dropped = _DroppedSourceRows(skipped_progress)
    unsettled_rowids: Iterable[list[int]] = ()
    if unsettled_from_rowid is not None:
        unsettled_rowids = _iter_unsettled_rowids(
            source_conn,
            mirror,
            from_rowid=unsettled_from_rowid,
            through_rowid=since_rowid,
            purge_cutoff=purge_cutoff,
        )
    try:
        for source_batch in _iter_messages_direct(
            source_conn,
            since_rowid,
            since_edited,
            revision_scan_from_rowid=revision_scan_from_rowid,
            unsettled_rowids=unsettled_rowids,
            purge_cutoff=purge_cutoff,
            dropped=dropped,
        ):
            _validate_direct_message_identities(mirror, source_batch)
            if full:
                for message in source_batch:
                    full_progress.observe(message)
                selected = source_batch
            else:
                selected = _select_direct_message_updates(
                    mirror,
                    source_batch,
                    since_rowid=since_rowid,
                )
            batch, batch_filtered = _split_purged_messages(selected, purge_cutoff, skipped_progress)
            for message in selected:
                if _is_purged(float(message["date_unix"]), purge_cutoff):
                    message.pop("_raw_parent_quote", None)
            filtered_count += batch_filtered
            if not batch:
                continue
            batch = [*batch, *_reactions_quoting_unsent(mirror, batch)]
            vacated_chunks += _queue_message_chunk_rebuilds(mirror, batch)
            db.upsert_messages(mirror, batch)
            fetched_count += len(batch)
            if not full:
                # Incremental chunk rebuilding needs each changed row's
                # current and prior location. Full rebuilding derives its
                # chat set from SQLite and retains only aggregate maxima.
                messages.extend(_direct_sync_descriptor(message) for message in batch)
        if full and full_progress.rowid:
            messages.append(full_progress.descriptor(synced_count=fetched_count))
        elif skipped_progress.rowid:
            messages.append(skipped_progress.descriptor())
        mirror.commit()
    except BaseException:
        mirror.rollback()
        raise
    print(f"  Fetched {fetched_count} messages (since rowid={since_rowid}, edited>{since_edited})")
    if vacated_chunks:
        print(f"  Removed {vacated_chunks} chunks that held moved or redated messages")
    if filtered_count:
        print(f"  Skipped {filtered_count} source messages before the purge cutoff")
    if dropped.invalid_date:
        print(
            f"  Skipped {dropped.invalid_date} source messages whose date cannot be represented",
            file=sys.stderr,
        )
    if full:
        reconciliation = reconcile_source_rows(
            source_conn,
            mirror,
            apply_deletions=apply_source_deletions,
            allow_mass_delete=allow_mass_delete,
        )
        _report_reconciliation(
            reconciliation,
            apply_source_deletions=apply_source_deletions,
        )
    return messages


def _update_sync_watermarks(state: dict[str, Any], messages: list[dict[str, Any]]) -> None:
    if messages:
        state["last_rowid"] = max(
            state.get("last_rowid", 0), *(message["rowid"] for message in messages)
        )
        state["last_message_unix"] = max(
            state.get("last_message_unix", 0.0),
            *(float(message["date_unix"]) for message in messages),
        )
    for message in messages:
        for field in ("date_edited", "date_retracted"):
            value = message.get(field)
            if value and value > state.get("last_edited_apple", 0):
                state["last_edited_apple"] = int(value)


def _synced_message_count(messages: list[dict[str, Any]]) -> int:
    """Recover the number of written rows represented by sync descriptors."""
    total = 0
    for message in messages:
        if "_synced_count" in message:
            total += int(message["_synced_count"])
        elif not message.get("_watermark_only"):
            total += 1
    return total


def _affected_chat_ids(
    mirror: sqlite3.Connection,
    messages: list[dict[str, Any]],
    *,
    full: bool,
    additional_chat_ids: list[int] | None = None,
) -> list[int]:
    if full:
        # Include chats that only have chunks: their history must be kept (or
        # replaced after a deletion), never dropped by omission.
        return [
            int(row[0])
            for row in mirror.execute(
                "SELECT chat_id FROM messages WHERE chat_id IS NOT NULL "
                "UNION SELECT chat_id FROM chunks WHERE chat_id IS NOT NULL ORDER BY 1"
            ).fetchall()
        ]
    return sorted(_message_chat_ids(messages) | set(additional_chat_ids or []))


# Kept history: no mirrored message lies inside the chunk's span. Chunk alias
# ``c``; parameters: ``db.CHUNK_SPAN_PARAMS``.
_KEPT_HISTORY_CHUNK_SQL = f"NOT {db.CHUNK_HAS_MIRRORED_MESSAGE_SQL}"


def _vacated_locations(messages: list[dict[str, Any]]) -> set[tuple[int, float]]:
    """Return the prior ``(chat, time)`` of every message that changed either."""
    return {
        (prior_chat_id, float(prior_date))
        for message in messages
        if (prior_chat_id := message.get("_prior_chat_id")) is not None
        and (prior_date := message.get("_prior_date_unix")) is not None
        and (prior_chat_id, prior_date) != (message.get("chat_id"), message["date_unix"])
    }


def _remove_chunks(mirror: sqlite3.Connection, chunk_ids: Collection[str]) -> int:
    """Delete chunks in the caller's transaction and queue their vectors.

    The vector queue is written only when a LanceDB store may hold them; it
    keeps semantic reads blocked until :func:`_drain_pending_vector_deletions`
    removes them.
    """
    removed = sorted(set(chunk_ids))
    if not removed:
        return 0
    for batch in db.batched(removed):
        mirror.execute(
            f"DELETE FROM chunks WHERE chunk_id IN ({db._sql_placeholders(batch)})",
            batch,
        )
    if not _semantic_store_absent():
        db.queue_vector_deletions(mirror, removed)
    return len(removed)


def _remove_chunks_holding(
    mirror: sqlite3.Connection,
    locations: Iterable[tuple[int, float]],
) -> int:
    """Remove every chunk whose span contains one of these ``(chat, time)`` pairs.

    Call it in the transaction that takes a message away from that place:
    once the message is gone, a chunk it had to itself has no mirrored
    message in its span and cannot be told from kept history.
    """
    tolerance = db.CHUNK_TIME_TOLERANCE_SECONDS
    return _remove_chunks(
        mirror,
        [
            str(row[0])
            for chat_id, date_unix in locations
            for row in mirror.execute(
                "SELECT chunk_id FROM chunks "
                "WHERE chat_id=? AND start_date_unix <= ? AND end_date_unix >= ?",
                (chat_id, date_unix + tolerance, date_unix - tolerance),
            )
        ],
    )


def _earliest_changes(messages: list[dict[str, Any]]) -> dict[int, float]:
    """Return each chat's earliest changed time (current or prior location)."""
    changed: dict[int, float] = {}
    for message in messages:
        for chat_id, raw_timestamp in (
            (message.get("chat_id"), message.get("date_unix")),
            (message.get("_prior_chat_id"), message.get("_prior_date_unix")),
        ):
            if chat_id is None or raw_timestamp is None:
                continue
            changed[chat_id] = min(changed.get(chat_id, math.inf), float(raw_timestamp))
    return changed


def _plan_chat_rebuild(
    mirror: sqlite3.Connection,
    chat_id: int,
    *,
    changed_at: float | None,
) -> tuple[float | None, int, set[str]]:
    """Plan one chat's rebuild; return ``(since, start_index, replaced_ids)``.

    ``changed_at=None`` replaces every regenerable chunk; otherwise the
    rebuild restarts at the chunk holding that time. ``since`` is ``None``
    when the rebuild starts from the chat's first mirrored message, so no
    time filter hides rows dated before the Unix epoch. Kept history (see
    ``_KEPT_HISTORY_CHUNK_SQL``) is never replaced and new chunk indexes
    always follow it. Nothing is deleted here, so the caller can keep chunks
    that regenerate identically.
    """
    since: float | None = None
    start_index = 0
    whole_chat = changed_at is None
    if changed_at is not None:
        chunk = mirror.execute(
            """
            SELECT chunk_index, start_date_unix FROM chunks
            WHERE chat_id = ?
              AND start_date_unix <= ?
              AND end_date_unix >= ?
            ORDER BY chunk_index DESC
            LIMIT 1
            """,
            (chat_id, changed_at, changed_at),
        ).fetchone()
        if chunk is None:
            chunk = mirror.execute(
                """
                SELECT chunk_index, start_date_unix FROM chunks
                WHERE chat_id = ? AND start_date_unix <= ?
                ORDER BY start_date_unix DESC, chunk_index DESC
                LIMIT 1
                """,
                (chat_id, changed_at),
            ).fetchone()
        if chunk is not None:
            since, start_index = chunk["start_date_unix"], chunk["chunk_index"]
            # A message stamped exactly at the restart time may have closed the
            # preceding chunk; rebuilding from ``since`` would render it again
            # in the new chunk. Move the restart back over every earlier chunk
            # that ends at or after it so a timestamp tie never straddles the
            # boundary between kept and regenerated chunks.
            while since is not None:
                previous = mirror.execute(
                    """
                    SELECT chunk_index, start_date_unix FROM chunks
                    WHERE chat_id = ? AND chunk_index < ? AND end_date_unix >= ?
                    ORDER BY chunk_index DESC
                    LIMIT 1
                    """,
                    (chat_id, start_index, since - db.CHUNK_TIME_TOLERANCE_SECONDS),
                ).fetchone()
                if previous is None:
                    break
                since, start_index = previous["start_date_unix"], previous["chunk_index"]
        # A partial rebuild replaces every chunk from ``start_index`` on with
        # messages from ``since`` on. That must not overwrite kept history,
        # nor a chunk of older messages that an earlier rebuild numbered
        # after such history.
        whole_chat = (
            mirror.execute(
                f"SELECT 1 FROM chunks c WHERE c.chat_id=? AND c.chunk_index>=? "
                f"AND (c.start_date_unix < ? OR {_KEPT_HISTORY_CHUNK_SQL}) LIMIT 1",
                (chat_id, start_index, since, *db.CHUNK_SPAN_PARAMS),
            ).fetchone()
            is not None
        )
    if whole_chat:
        # No mirrored message lies inside kept history, so regenerate them all
        # after it and replace every other chunk.
        last_kept = mirror.execute(
            f"SELECT MAX(c.chunk_index) FROM chunks c "
            f"WHERE c.chat_id=? AND {_KEPT_HISTORY_CHUNK_SQL}",
            (chat_id, *db.CHUNK_SPAN_PARAMS),
        ).fetchone()[0]
        since = None
        start_index = 0 if last_kept is None else int(last_kept) + 1
        predicate = f"c.chat_id=? AND NOT {_KEPT_HISTORY_CHUNK_SQL}"
        params: tuple[object, ...] = (chat_id, *db.CHUNK_SPAN_PARAMS)
    else:
        predicate = "c.chat_id=? AND c.chunk_index>=?"
        params = (chat_id, start_index)
    replaced = {
        str(row[0])
        for row in mirror.execute(f"SELECT c.chunk_id FROM chunks c WHERE {predicate}", params)
    }
    return since, start_index, replaced


class ChunkRebuild(NamedTuple):
    """Chunk rows inserted or changed, and replaced rows removed."""

    written: int
    removed: int


def _rebuild_synced_chunks(
    mirror: sqlite3.Connection,
    messages: list[dict[str, Any]],
    address_book: dict[str, str],
    *,
    full: bool,
    metadata_changed_chat_ids: list[int] | None = None,
) -> ChunkRebuild:
    """Regenerate affected chats and remove only the chunks they replaced.

    Content-addressed chunks that regenerate identically are left untouched
    (IDs, rows, and embedded flags), so an append rewrites only its tail.
    """
    _remove_chunks_holding(mirror, db.chunk_rebuild_deletion_floors(mirror).items())
    metadata_changed = sorted(set(metadata_changed_chat_ids or []))
    affected_chats = _affected_chat_ids(
        mirror,
        messages,
        full=full,
        additional_chat_ids=metadata_changed,
    )
    # A chunk removed with a moved message may also have held older messages,
    # from before the point where a partial rebuild would restart.
    vacated_chats = {chat_id for chat_id, _ in _vacated_locations(messages)}
    whole_chats = frozenset(affected_chats if full else vacated_chats.union(metadata_changed))
    changed = _earliest_changes(messages)
    written = removed = 0
    for chat_id in affected_chats:
        since, start_index, replaced = _plan_chat_rebuild(
            mirror,
            chat_id,
            changed_at=None if chat_id in whole_chats else changed.get(chat_id, 0.0),
        )
        produced: set[str] = set()
        written += _upsert_chunk_stream(
            mirror,
            _chat_chunk_stream(
                mirror,
                chat_id,
                address_book,
                after_ts=since,
                start_chunk_index=start_index,
            ),
            produced,
        )
        removed += _remove_chunks(mirror, replaced - produced)
    return ChunkRebuild(written, removed)


def _checkpoint_after_large_sync(mirror: sqlite3.Connection, message_count: int) -> None:
    if message_count <= 1000:
        return
    try:
        mirror.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError as error:
        print(
            f"  Warning: WAL checkpoint failed ({type(error).__name__})",
            file=sys.stderr,
        )


def sync(
    *,
    full: bool = False,
    rebuild_fts: bool = False,
    apply_source_deletions: bool = False,
    allow_mass_delete: bool = False,
) -> None:
    """Run one source-to-mirror synchronization cycle.

    The source is ``chat.db``, opened read-only. SQLite mirror/FTS/chunks are
    maintained locally. Remote embedding calls and routine LanceDB vector
    maintenance require the explicit semantic-indexing opt-in.
    """
    config.harden_umask()
    print("Starting sync...")
    state = _initial_sync_state(full=full)
    since_rowid = int(state["last_rowid"])
    since_edited = int(state["last_edited_apple"])
    # A future-dated message must not move the revision overlap window past
    # "now": the revision scan would skip every row older than that message.
    since_message_unix = min(float(state["last_message_unix"]), time.time())
    mirror = db.get_conn()
    # Entries left by an interrupted run have no change descriptors, so those
    # chats need a whole-chat rebuild.
    recovery_chat_ids = db.pending_chunk_rebuild_chat_ids(mirror)
    purge_cutoff = _load_purge_cutoff(mirror)
    if not full:
        # A full sync rebuilds the index below; nothing is pending yet, so
        # a rebuild's commit here cannot publish half a sync.
        _repair_fts_if_stale(mirror)
    address_book = _load_sync_address_book(mirror)
    source_conn = _open_message_source()
    sweep_age = time.time() - float(state.get("last_revision_sweep_unix", 0.0))
    # A sweep stamped in the future was recorded while the clock was wrong.
    revision_sweep_due = full or not 0 <= sweep_age < config.IMSG_REVISION_SWEEP_HOURS * 3600
    recent_from_rowid = _revision_scan_floor_rowid(
        mirror,
        since_rowid=since_rowid,
        since_message_unix=since_message_unix,
    )
    revision_scan_from_rowid = 0
    if revision_sweep_due:
        since_edited = 0
    else:
        since_edited = _apple_revision_overlap_cutoff(since_edited)
        revision_scan_from_rowid = recent_from_rowid

    try:
        _reject_replaced_source(mirror, source_conn, purge_cutoff=purge_cutoff)
        chats = _sync_chat_phase(mirror, source_conn)
        messages = _sync_message_phase(
            mirror,
            source_conn,
            full=full,
            since_rowid=since_rowid,
            since_edited=since_edited,
            purge_cutoff=purge_cutoff,
            apply_source_deletions=apply_source_deletions,
            allow_mass_delete=allow_mass_delete,
            revision_scan_from_rowid=revision_scan_from_rowid,
            unsettled_from_rowid=recent_from_rowid if revision_sweep_due and not full else None,
        )
        if revision_sweep_due:
            state["last_revision_sweep_unix"] = time.time()
        address_book, renamed_chat_ids = _sync_contact_phase(
            mirror, address_book, source_conn, full=full
        )
        queued_chat_ids = db.pending_chunk_rebuild_chat_ids(mirror)
        # This run's message changes queue their chats only for crash safety;
        # their descriptors let those chats rebuild from the changed chunk.
        # Any other queued chat (metadata, renames, interrupted runs) is
        # rebuilt whole.
        message_chat_ids = _message_chat_ids(messages)
        metadata_changed_chat_ids = sorted(
            {
                *(int(chat["chat_id"]) for chat in chats if chat.get("_metadata_changed")),
                *renamed_chat_ids,
                *recovery_chat_ids,
                *(set(queued_chat_ids) - message_chat_ids),
            }
        )
        if full or not since_rowid:
            print("  Rebuilding messages FTS5 index...")
            db.rebuild_fts(mirror)
        if not messages and not full and not metadata_changed_chat_ids:
            print("  No new messages — skipping chunking")
            n = _maintain_semantic_index(mirror, force_fts_rebuild=rebuild_fts)
            if n:
                print(f"  Embedded {n} previously pending chunks")
            if revision_sweep_due:
                save_state(state)
            _record_sync_success(mirror, full=False, source_conn=source_conn)
            # The same marker as a run with new messages, so one log check
            # ("Sync complete.") covers both.
            print("Sync complete.")
            return

        _update_sync_watermarks(state, messages)
        rebuild = _rebuild_synced_chunks(
            mirror,
            messages,
            address_book,
            full=full,
            metadata_changed_chat_ids=metadata_changed_chat_ids,
        )
        db.delete_chunk_rebuilds(mirror, queued_chat_ids)
        mirror.commit()
        save_state(state)
        print(f"  Chunks: {rebuild.written} written, {rebuild.removed} removed")
        n = _maintain_semantic_index(mirror, force_fts_rebuild=rebuild_fts)
        print(f"  Embedded {n} chunks")
        _checkpoint_after_large_sync(mirror, _synced_message_count(messages))
        print("Sync complete.")
        _record_sync_success(mirror, full=full, source_conn=source_conn)
    except BaseException:
        # The error handler records its status on this same connection; its
        # commit must not publish half a phase.
        mirror.rollback()
        raise
    finally:
        source_conn.close()


def _rebuild_mirror_chunks_for_chats(
    mirror: sqlite3.Connection,
    chat_ids: Iterable[int],
) -> None:
    """Build and upsert fresh chunks for selected chats in bounded batches."""
    address_book = build_address_book_from_mirror(mirror)
    for raw_chat_id in chat_ids:
        chat_id = int(raw_chat_id)
        # Retained history chunks keep their indexes; new ones follow them.
        last_index = mirror.execute(
            "SELECT MAX(chunk_index) FROM chunks WHERE chat_id=?",
            (chat_id,),
        ).fetchone()[0]
        _upsert_chunk_stream(
            mirror,
            _chat_chunk_stream(
                mirror,
                chat_id,
                address_book,
                start_chunk_index=0 if last_index is None else int(last_index) + 1,
            ),
        )


def _compact_sqlite_after_purge(mirror: sqlite3.Connection) -> None:
    """Remove WAL/free-page remnants or fail the explicit purge command."""
    try:
        checkpoint = mirror.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error:
        raise RuntimeError("post-purge SQLite WAL checkpoint failed") from None
    # The first column is the busy flag.
    if checkpoint is None or checkpoint[0] != 0:
        raise RuntimeError("post-purge SQLite WAL checkpoint remained busy")
    try:
        mirror.execute("VACUUM")
    except sqlite3.Error:
        raise RuntimeError("post-purge SQLite VACUUM failed") from None


# Start of the ``UserWarning`` LanceDB emits for ``cleanup_older_than=0``
# (``lancedb.table._optimize_cleanup_since_ms``); matched from the start of
# the message. If a release rewords it, the warning simply shows again.
_LANCE_FULL_CLEANUP_WARNING_RE = (
    r"optimize\(cleanup_older_than=0\) removes every version except the latest"
)


def _compact_lance_after_purge(
    mirror: sqlite3.Connection,
    semantic_chunk_count: int,
    lance_deleted: int,
) -> None:
    """Physically clean deleted Lance fragments or leave semantic reads blocked.

    Also finishes a purge that failed after its deletions were committed: the
    rerun finds no chunk left to purge, only the gate that purge closed.
    """
    health = _read_semantic_health(mirror) or {}
    blocked = health.get("status") == "blocked"
    unfinished = blocked and health.get("operation") in {"purge", "purge_compaction"}
    if semantic_chunk_count <= 0 and lance_deleted <= 0 and not unfinished:
        return
    compacted = not _semantic_store_absent()
    if compacted:
        try:
            table = get_lance_table()
            with warnings.catch_warnings():
                # Removing every older version is the point of a purge, and
                # the sync lock keeps other writers away, so LanceDB's notice
                # about exactly this call is expected. Nothing else is hidden.
                warnings.filterwarnings(
                    "ignore",
                    message=_LANCE_FULL_CLEANUP_WARNING_RE,
                    category=UserWarning,
                )
                table.optimize(
                    cleanup_older_than=timedelta(0),
                    delete_unverified=True,
                )
        except Exception as error:  # noqa: BLE001  # LanceDB raises arbitrary errors; rolled back and health recorded
            mirror.rollback()
            _set_semantic_index_health(
                mirror,
                "blocked",
                "purge_compaction",
                targeted=semantic_chunk_count,
                error=type(error).__name__,
            )
            mirror.commit()
            raise RuntimeError(
                "semantic compaction failed; semantic search remains blocked"
            ) from None
    if blocked and not unfinished:
        # Another operation closed the gate and still has to reopen it.
        return
    rebuilds_pending = db.has_pending_chunk_rebuilds(mirror)
    _set_semantic_index_health(
        mirror,
        "blocked" if rebuilds_pending else "ready",
        "purge",
        targeted=semantic_chunk_count,
        deleted=lance_deleted,
        compacted=compacted,
        **({"phase": "pending_chunk_rebuild"} if rebuilds_pending else {}),
    )
    mirror.commit()


def _reactions_to_unquote_before_purge(
    mirror: sqlite3.Connection, cutoff_unix: float
) -> tuple[list[tuple[str, int]], set[int]]:
    """Find kept reactions whose parent will be purged; return updates and chat IDs."""
    purged_guids = {
        str(row[0])
        for row in mirror.execute(
            "SELECT guid FROM messages WHERE date_unix < ? AND guid IS NOT NULL",
            (cutoff_unix,),
        )
    }
    if not purged_guids:
        return [], set()
    updates: list[tuple[str, int]] = []
    chat_ids: set[int] = set()
    for row in mirror.execute(
        "SELECT rowid,chat_id,text,associated_message_guid FROM messages "
        f"WHERE {message_types.tapback_sql()} AND date_unix>=?",
        (cutoff_unix,),
    ):
        if _reaction_parent_lookup_guid(row["associated_message_guid"]) in purged_guids:
            stripped = _without_reaction_quote(row["text"] or "")
            if stripped != (row["text"] or ""):
                updates.append((stripped, int(row["rowid"])))
                if row["chat_id"] is not None:
                    chat_ids.add(int(row["chat_id"]))
    return updates, chat_ids


def _unquote_reactions_before_purge(mirror: sqlite3.Connection, cutoff_unix: float) -> int:
    """Drop the quote from each kept reaction whose parent the purge will delete."""
    quoting, _chat_ids = _reactions_to_unquote_before_purge(mirror, cutoff_unix)
    if quoting:
        mirror.executemany("UPDATE messages SET text=? WHERE rowid=?", quoting)
    return len(quoting)


def purge_before(cutoff_unix: float) -> tuple[int, int, int]:
    """Delete messages, chunks, and LanceDB vectors dated before ``cutoff_unix``.

    Any chunk that straddles the cutoff is rebuilt from retained messages so
    purged text cannot survive in SQLite FTS or semantic search. The newest
    cutoff is retained as a local policy so a later full sync cannot re-import
    the purged source rows.

    Returns (messages_deleted, chunks_deleted, lance_rows_deleted).
    """
    cutoff_unix = float(cutoff_unix)
    if not math.isfinite(cutoff_unix) or cutoff_unix <= 0:
        raise ValueError("purge cutoff must be a positive finite Unix timestamp")
    mirror = db.get_conn()
    secure_delete = mirror.execute("PRAGMA secure_delete=ON").fetchone()
    if secure_delete is None or int(secure_delete[0]) != 1:
        raise RuntimeError("SQLite secure deletion could not be enabled")
    try:
        prior_cutoff = _load_purge_cutoff(mirror)
    except RuntimeError:
        # ``purge_before`` is the explicit recovery path: the caller has
        # supplied and reviewed a replacement retention boundary.
        prior_cutoff = cutoff_unix
    cutoff_unix = max(cutoff_unix, prior_cutoff)
    affected_table = "_purge_affected_chats"
    chunks_table = "_purge_old_chunks"

    def drop_temp_tables() -> None:
        mirror.execute(f"DROP TABLE IF EXISTS temp.{chunks_table}")
        mirror.execute(f"DROP TABLE IF EXISTS temp.{affected_table}")

    drop_temp_tables()
    try:
        try:
            _pending_reaction_updates, reaction_chat_ids = _reactions_to_unquote_before_purge(
                mirror, cutoff_unix
            )
            mirror.execute(
                f"CREATE TEMP TABLE {affected_table}(chat_id INTEGER PRIMARY KEY) WITHOUT ROWID"
            )
            mirror.execute(
                f"""
                INSERT INTO {affected_table}(chat_id)
                SELECT chat_id FROM messages
                WHERE date_unix < ? AND chat_id IS NOT NULL
                UNION
                SELECT chat_id FROM chunks
                WHERE start_date_unix < ? AND chat_id IS NOT NULL
                """,
                (cutoff_unix, cutoff_unix),
            )
            if reaction_chat_ids:
                mirror.executemany(
                    f"INSERT OR IGNORE INTO {affected_table}(chat_id) VALUES(?)",
                    ((chat_id,) for chat_id in sorted(reaction_chat_ids)),
                )
            mirror.execute(
                f"CREATE TEMP TABLE {chunks_table}(chunk_id TEXT PRIMARY KEY) WITHOUT ROWID"
            )
            # Replace chunks holding purged text and chunks retained messages can
            # regenerate. Kept history after the cutoff cannot be rebuilt, so it
            # stays with its vectors.
            mirror.execute(
                f"""
                INSERT INTO {chunks_table}(chunk_id)
                SELECT c.chunk_id
                FROM chunks c
                JOIN {affected_table} affected USING(chat_id)
                WHERE c.start_date_unix < ? OR {db.CHUNK_HAS_MIRRORED_MESSAGE_SQL}
                """,
                (cutoff_unix, *db.CHUNK_SPAN_PARAMS),
            )
            semantic_chunk_count = int(
                mirror.execute(f"SELECT COUNT(*) FROM {chunks_table}").fetchone()[0]
            )
            # Publish the semantic gate before changing either local store. A
            # reader that starts after this commit cannot observe vectors while
            # purge is in progress; a read already in flight rechecks the gate.
            if semantic_chunk_count:
                _set_semantic_index_health(
                    mirror,
                    "blocked",
                    "purge",
                    targeted=semantic_chunk_count,
                )
                mirror.commit()

            reactions_unquoted = _unquote_reactions_before_purge(mirror, cutoff_unix)
            db.redact_action_payloads_before(mirror, cutoff_unix)
            db.put_integration_state(mirror, _PURGE_CUTOFF_KEY, cutoff_unix)
            msg_cur = mirror.execute("DELETE FROM messages WHERE date_unix < ?", (cutoff_unix,))
            msg_deleted = msg_cur.rowcount
            if msg_deleted or reactions_unquoted:
                # FTS5's delete trigger only appends tombstones to segmented
                # ``messages_fts_data`` BLOBs; rebuilding drops those segments
                # so ``secure_delete=ON`` + ``VACUUM`` physically purges terms.
                db.rebuild_fts(mirror, commit=False)
            chunk_cur = mirror.execute(
                f"DELETE FROM chunks WHERE chunk_id IN (SELECT chunk_id FROM {chunks_table})"
            )
            chunk_deleted = chunk_cur.rowcount
            if not _semantic_store_absent():
                # Once this commits, nothing else remembers which vectors hold
                # purged text if the steps below fail.
                queued_cursor = mirror.execute(f"SELECT chunk_id FROM {chunks_table}")
                while rows := queued_cursor.fetchmany(config.DELETE_BATCH_SIZE):
                    db.queue_vector_deletions(mirror, [str(row["chunk_id"]) for row in rows])
            affected_cursor = mirror.execute(
                f"SELECT chat_id FROM {affected_table} ORDER BY chat_id"
            )
            _rebuild_mirror_chunks_for_chats(
                mirror,
                (int(row["chat_id"]) for row in affected_cursor),
            )
        except BaseException:
            mirror.rollback()
            raise
        mirror.commit()
        _compact_sqlite_after_purge(mirror)

        # Delete the semantic row of every replaced chunk, even when a rebuilt
        # chunk kept its content-addressed ID; retained history is untouched.
        lance_deleted = 0
        semantic_cursor = mirror.execute(f"SELECT chunk_id FROM {chunks_table} ORDER BY chunk_id")
        while rows := semantic_cursor.fetchmany(config.DELETE_BATCH_SIZE):
            lance_deleted += _delete_semantic_chunks_fail_closed(
                mirror,
                [str(row["chunk_id"]) for row in rows],
                operation="purge",
            )
        lance_deleted += _drain_pending_vector_deletions(mirror, maintenance=True)
        _compact_lance_after_purge(
            mirror,
            semantic_chunk_count,
            lance_deleted,
        )
        return msg_deleted, chunk_deleted, lance_deleted
    finally:
        drop_temp_tables()


def rebuild_local_index(*, allow_history_loss: bool = False) -> tuple[int, int]:
    """Rebuild chunks from the existing SQLite mirror and reset LanceDB.

    This does not reread historical ``chat.db`` rows and never calls an LLM or
    embedding API. SQLite remains immediately searchable through FTS5; semantic
    indexing stays pending until explicitly configured.

    Chunks older than a chat's mirrored messages cannot be regenerated, so the
    rebuild refuses (changing nothing) unless ``allow_history_loss`` is set.
    """
    mirror = db.get_conn()
    if not allow_history_loss:
        unregenerable = db.count_unregenerable_chunks(mirror)
        if unregenerable:
            raise ChunkHistoryLossError(unregenerable)
    address_book = build_address_book_from_mirror(mirror)
    # Take chats from the messages themselves: a message whose chat has no
    # ``chats`` row is still chunked by sync and must not lose its chunks here.
    chat_cursor = mirror.execute(
        "SELECT DISTINCT chat_id FROM messages WHERE chat_id IS NOT NULL ORDER BY chat_id"
    )
    total_chunks = 0
    total_messages = int(
        mirror.execute("SELECT COUNT(*) FROM messages WHERE chat_id IS NOT NULL").fetchone()[0]
    )
    try:
        _set_semantic_index_health(mirror, "blocked", "local_rebuild")
        mirror.execute("DELETE FROM chunks")
        for (chat_id,) in chat_cursor.fetchall():
            total_chunks += _upsert_chunk_stream(
                mirror,
                _chat_chunk_stream(mirror, chat_id, address_book),
            )
        # Not committed here: the rebuilt chunks, the index, the queue, and
        # the record below land together or not at all.
        db.rebuild_fts(mirror, commit=False)
        db.put_integration_state(
            mirror,
            "local_index_rebuild",
            {"messages": total_messages, "chunks": total_chunks},
        )
        db.clear_chunk_rebuild_queue(mirror)
        mirror.commit()
    except BaseException:
        mirror.rollback()
        raise

    # Derived semantic data must not survive a content-addressing migration.
    _reset_semantic_index(mirror, operation="local_rebuild")
    return total_messages, total_chunks


def _parse_cli(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Synchronize the local iMessage search mirror.")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--rebuild-local-index",
        action="store_true",
        help="rebuild local chunks and reset semantic data without API calls",
    )
    parser.add_argument(
        "--allow-chunk-history-loss",
        action="store_true",
        help="let --rebuild-local-index discard indexed history older than every mirrored message",
    )
    actions.add_argument(
        "--refresh-names",
        action="store_true",
        help="refresh local Apple and authorized Google names without syncing messages",
    )
    actions.add_argument(
        "--reconcile-source",
        action="store_true",
        help="report local mirror ROWIDs missing from read-only chat.db",
    )
    actions.add_argument(
        "--purge-before",
        metavar="YYYY-MM-DD",
        help="irreversibly purge only local mirror content before a local date",
    )
    parser.add_argument("--full", action="store_true", help="perform a full sync")
    parser.add_argument(
        "--rebuild-fts",
        action="store_true",
        help="rebuild LanceDB FTS (may be combined with --full)",
    )
    parser.add_argument(
        "--apply-source-deletions",
        action="store_true",
        help="delete only local mirror rows missing from chat.db (thresholds apply)",
    )
    parser.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help="override the source-deletion safety threshold",
    )
    args = parser.parse_args(argv)

    standalone_action = (
        args.rebuild_local_index
        or args.refresh_names
        or args.reconcile_source
        or args.purge_before is not None
    )
    if args.full and standalone_action:
        parser.error("--full cannot be combined with a standalone maintenance action")
    if args.rebuild_fts and standalone_action:
        parser.error("--rebuild-fts cannot be combined with that maintenance action")
    if args.apply_source_deletions and not (args.full or args.reconcile_source):
        parser.error("--apply-source-deletions requires --full or --reconcile-source")
    if args.allow_mass_delete and not args.apply_source_deletions:
        parser.error("--allow-mass-delete requires --apply-source-deletions")
    if args.allow_chunk_history_loss and not args.rebuild_local_index:
        parser.error("--allow-chunk-history-loss requires --rebuild-local-index")
    if args.purge_before is not None:
        try:
            purge_date = config.parse_calendar_date(args.purge_before)
            cutoff_dt = config.start_of_local_day(purge_date)
        except ValueError:
            parser.error("invalid --purge-before date; expected a valid YYYY-MM-DD")
        if cutoff_dt.timestamp() <= 0:
            parser.error("--purge-before date must be after the Unix epoch (1970-01-01T00:00:00Z)")
    return args


def _record_sync_error(exc: Exception) -> None:
    try:
        mirror = db.get_conn()
        # Whatever the failed operation left open is not part of this record.
        mirror.rollback()
        db.put_integration_state(
            mirror,
            "last_sync",
            {
                "status": "error",
                "error": type(exc).__name__,
            },
        )
        mirror.commit()
    except (OSError, sqlite3.Error) as state_error:
        print(
            f"Warning: unable to record failed sync status ({type(state_error).__name__})",
            file=sys.stderr,
        )


def _rebuild_chats_and_clean_vectors(
    mirror: sqlite3.Connection,
    chat_ids: Iterable[int],
) -> tuple[int, ChunkRebuild]:
    """Rebuild selected and durably queued chats, deleting only replaced vectors.

    Unchanged content-addressed chunks keep their rows and vectors, so the
    next embedding pass uploads only chunks whose text changed. Returns the
    number of chats processed and the chunk write/removal counts.
    """
    queued_chat_ids = db.pending_chunk_rebuild_chat_ids(mirror)
    rebuild_chat_ids = sorted({*chat_ids, *queued_chat_ids})
    rebuild = ChunkRebuild(0, 0)
    if rebuild_chat_ids:
        try:
            rebuild = _rebuild_synced_chunks(
                mirror,
                [],
                build_address_book_from_mirror(mirror),
                full=False,
                metadata_changed_chat_ids=rebuild_chat_ids,
            )
            db.delete_chunk_rebuilds(mirror, queued_chat_ids)
            mirror.commit()
        except BaseException:
            mirror.rollback()
            raise
    _drain_pending_vector_deletions(mirror)
    return len(rebuild_chat_ids), rebuild


def _run_cli(args: argparse.Namespace) -> None:
    if args.rebuild_local_index:
        message_n, chunk_n = rebuild_local_index(
            allow_history_loss=args.allow_chunk_history_loss,
        )
        print(
            f"Rebuilt {chunk_n} chunks from {message_n} mirrored messages; "
            "semantic index reset without API calls."
        )
        return
    if args.rebuild_fts and not args.full:
        rebuild_fts_index()
        return
    if args.refresh_names:
        mirror = db.get_conn()
        updated, affected_chat_ids = _refresh_contact_names_with_affected_chats(
            mirror, addressbook=db.apple_addressbook_fingerprint(), allow_mass_clear=True
        )
        processed, rebuild = _rebuild_chats_and_clean_vectors(mirror, affected_chat_ids)
        embedded = 0
        if processed:
            _reset_semantic_index_if_blocked(mirror)
            embedded = embed_and_upsert(mirror)
        print(
            f"Updated {updated} contact names; processed {processed} queued chats; "
            f"wrote {rebuild.written} and removed {rebuild.removed} chunks; "
            f"embedded {embedded}."
        )
        return
    if args.reconcile_source:
        source = _try_direct(config.CHAT_DB)
        if source is None:
            raise SourceUnavailableError("cannot read chat.db for reconciliation")
        mirror = db.get_conn()
        try:
            result = reconcile_source_rows(
                source,
                mirror,
                apply_deletions=args.apply_source_deletions,
                allow_mass_delete=args.allow_mass_delete,
            )
        finally:
            source.close()
        print(json.dumps(result, indent=2, sort_keys=True))
        if result["deleted"]:
            # Deletion queued every affected chat in the same transaction;
            # rebuild just those chats. Draining the queued vectors reopens
            # semantic reads (chatless rows were never chunked or embedded).
            processed, rebuild = _rebuild_chats_and_clean_vectors(mirror, [])
            _reset_semantic_index_if_blocked(mirror)
            print(
                f"Rebuilt {processed} affected chats ({rebuild.written} chunks written) "
                "so deleted content cannot remain indexed; "
                "unchanged chunks keep their embeddings."
            )
        return
    if args.purge_before is not None:
        purge_date = config.parse_calendar_date(args.purge_before)
        cutoff_dt = config.start_of_local_day(purge_date)
        msg_n, chunk_n, lance_n = purge_before(cutoff_dt.timestamp())
        print(
            f"Purged {msg_n} messages, rebuilt/removed {chunk_n} chunks, "
            f"and removed {lance_n} LanceDB rows dated before "
            f"{args.purge_before} ({config.TIMEZONE})."
        )
        return

    try:
        sync(
            full=args.full,
            rebuild_fts=args.rebuild_fts,
            apply_source_deletions=args.apply_source_deletions,
            allow_mass_delete=args.allow_mass_delete,
        )
    except Exception as exc:
        _record_sync_error(exc)
        raise


def main(argv: list[str] | None = None) -> int:
    """Run the sync CLI under the exclusive sync lock; return its exit code."""
    args = _parse_cli(sys.argv[1:] if argv is None else argv)
    config.harden_umask()
    config.secure_dir(config.DATA_DIR)
    lock_path = config.DATA_DIR / "sync.lock"
    with config.open_private_lock(lock_path) as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            explicit_operation = bool(
                args.full
                or args.rebuild_fts
                or args.rebuild_local_index
                or args.refresh_names
                or args.reconcile_source
                or args.purge_before is not None
                or args.apply_source_deletions
                or args.allow_mass_delete
            )
            print(
                "Another sync is already running; operation was not started.",
                file=sys.stderr,
            )
            # A routine scheduled incremental run can safely coalesce. An
            # explicitly requested maintenance/destructive operation must not
            # look successful when it never ran.
            return 1 if explicit_operation else 0
        _run_cli(args)
    return 0


def _entrypoint() -> int:
    """CLI boundary that avoids dumping paths/upstream payloads in tracebacks."""
    try:
        return main()
    except KeyboardInterrupt:
        print("ERROR: sync interrupted.", file=sys.stderr)
        return 130
    except SourceUnavailableError:
        print(
            "ERROR [source_unavailable]: Messages could not be read. "
            "Run ./setup.sh to check Full Disk Access, then grant it to the terminal "
            "or to the scheduled Python.",
            file=sys.stderr,
        )
        return 1
    except ChunkHistoryLossError as error:
        print(
            f"ERROR [chunk_history_loss]: {error.chunk_count} indexed chunks have no "
            "mirrored messages left in their time span and cannot be regenerated. "
            "Nothing was changed. Rerun with --allow-chunk-history-loss only if "
            "that history should be discarded.",
            file=sys.stderr,
        )
        return 1
    except SourceIdentityConflictError:
        print(
            "ERROR [source_identity_conflict]: a source ROWID or GUID now identifies "
            "a different message. No source changes were made; stop related "
            "processes and follow the recovery procedure in README.md and docs/operations.md.",
            file=sys.stderr,
        )
        return 1
    except Exception as error:  # noqa: BLE001  # CLI boundary; message never leaks private data
        print(
            f"ERROR: {type(error).__name__}: operation failed. "
            "Check permissions, configuration, and integration status.",
            file=sys.stderr,
        )
        return 1
    finally:
        google_api.close_services()
        openai_client.close_clients()
        db.close_conn()


if __name__ == "__main__":
    raise SystemExit(_entrypoint())
