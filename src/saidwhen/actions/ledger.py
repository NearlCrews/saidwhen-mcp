"""Durable action candidates: identity, persisted payloads, snapshots, and status.

The ledger (``action_log`` plus ``action_extraction_batches``) is what makes
external writes idempotent: a trigger revision's first accepted candidate list
is frozen before any Calendar/Reminders call, retries replay the exact
persisted payload, and uncertain or superseded outcomes stop for review.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from saidwhen.actions.extraction import MAX_ACTION_RESPONSE_ITEMS, Action, _message_revision
from saidwhen.actions.text import _sanitize_arg
from saidwhen.store import db

_MAX_PERSISTED_ACTION_JSON_CHARS = 16_384


_MAX_LEDGER_KEY_CHARS = 128


_MAX_EXTERNAL_ID_CHARS = 512


# ``action_type`` of a payload-free review row standing in for a trigger whose
# model answers could not be used. It never represents a write.
_UNEXTRACTED_ACTION_TYPE = "unextracted"


def _action_fingerprint(
    action: Action,
    *,
    include_source_revision: bool = True,
) -> str:
    """Return a model-independent idempotency key for an action candidate.

    The trigger row, authoritative local revision, action type, and same-type
    ordinal are the stable identity. Model-controlled title/date wording is
    intentionally excluded: on a retry the exact first accepted payload is
    loaded from ``action_log``.
    """
    source_rowids = sorted(set(action.source_rowids))
    if not source_rowids:
        raise ValueError("action candidate requires a source rowid")
    if (
        isinstance(action.candidate_ordinal, bool)
        or not isinstance(action.candidate_ordinal, int)
        or action.candidate_ordinal < 0
    ):
        raise ValueError("action candidate ordinal must be non-negative")
    payload = {
        "candidate_ordinal": action.candidate_ordinal,
        "source_rowids": source_rowids,
        "type": action.type,
    }
    # Preserve historical/manual candidate keys when no revision was known.
    # Extracted actions always have an integer revision, including zero.
    if include_source_revision and action.source_revision is not None:
        if (
            isinstance(action.source_revision, bool)
            or not isinstance(action.source_revision, int)
            or action.source_revision < 0
        ):
            raise ValueError("action source revision must be non-negative")
        payload["source_revision"] = action.source_revision
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _calendar_event_id(fingerprint: str) -> str:
    """Return a Google Calendar-compatible deterministic event id."""
    # Calendar accepts lowercase base32hex characters; this hex digest is a
    # subset and the prefix keeps the event recognizable in API diagnostics.
    return f"imsg{fingerprint[:40]}"


# Matches a row by its current key, its legacy fingerprint, or a legacy alias.
# Bind the key three times (:func:`_candidate_match_params`).
_CANDIDATE_MATCH_SQL = """(candidate_key = ?
           OR fingerprint = ?
           OR fingerprint = (
                SELECT legacy.fingerprint
                FROM action_candidate_aliases legacy
                WHERE legacy.candidate_key = ?
           ))"""


def _candidate_match_params(key: str) -> tuple[str, str, str]:
    return key, key, key


def _payload_object(payload_json: Any) -> dict[str, Any] | None:
    """Decode a persisted payload; ``None`` unless it is a JSON object."""
    try:
        payload = json.loads(payload_json)
    except (TypeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _message_origin(conn: sqlite3.Connection, rowid: int) -> tuple[int, float] | None:
    """Return a mirrored message's ``(chat_id, sent_unix)``, if both are known."""
    row = conn.execute(
        "SELECT chat_id, date_unix FROM messages WHERE rowid = ?",
        (rowid,),
    ).fetchone()
    if row is None or row["chat_id"] is None or row["date_unix"] is None:
        return None
    return int(row["chat_id"]), float(row["date_unix"])


def _serialize_action_payload(action: Action) -> str:
    """Serialize the exact locally accepted payload before external delivery."""
    return json.dumps(
        {
            "type": action.type,
            "title": action.title,
            "description": action.description,
            "date": action.date,
            "time": action.time,
            "end_time": action.end_time,
            "sender": action.sender,
            "sender_handle": action.sender_handle,
            "involves_user_directly": action.involves_user_directly,
            "priority": action.priority,
            "location": action.location,
            "time_slot": action.time_slot,
            "change_type": action.change_type,
            "change_target_hint": action.change_target_hint,
            "confidence": action.confidence,
            "source_rowids": sorted(set(action.source_rowids)),
            "source_revision": action.source_revision,
            "candidate_ordinal": action.candidate_ordinal,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _deserialize_action_payload(
    payload_json: str,
    *,
    expected_candidate_key: str,
) -> Action:
    """Validate a persisted payload and its stable identity."""
    payload = _payload_object(payload_json)
    if payload is None:
        raise RuntimeError("persisted action payload is invalid")
    source_rowids = payload.get("source_rowids")
    ordinal = payload.get("candidate_ordinal")
    source_revision = payload.get("source_revision")
    if not isinstance(source_rowids, list):
        raise RuntimeError("persisted action payload is invalid")
    action = Action.from_json(
        payload,
        source_rowids=source_rowids,
        source_revision=source_revision,
    )
    if action is None or isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
        raise RuntimeError("persisted action payload is invalid")
    action.candidate_ordinal = ordinal
    if _action_fingerprint(action) != expected_candidate_key:
        raise RuntimeError("persisted action identity does not match")
    return action


@dataclass(slots=True)
class _ActionRecord:
    candidate_key: str
    fingerprint: str
    trigger_rowid: int | None
    status: str
    action: Action | None
    external_id: str | None


def _load_action_record(
    conn: sqlite3.Connection,
    candidate_key: str,
) -> _ActionRecord | None:
    row = conn.execute(
        f"""
        SELECT substr(candidate_key,1,?) AS candidate_key,
               substr(fingerprint,1,?) AS fingerprint,
               trigger_rowid,substr(status,1,32) AS status,
               substr(payload_json,1,?) AS payload_json,
               LENGTH(COALESCE(payload_json,''))>? AS payload_truncated,
               substr(external_id,1,?) AS external_id
        FROM action_log
        WHERE {_CANDIDATE_MATCH_SQL}
        ORDER BY CASE
            WHEN candidate_key = ? THEN 0
            WHEN fingerprint = ? THEN 1
            ELSE 2
        END
        LIMIT 1
        """,
        (
            _MAX_LEDGER_KEY_CHARS,
            _MAX_LEDGER_KEY_CHARS,
            _MAX_PERSISTED_ACTION_JSON_CHARS,
            _MAX_PERSISTED_ACTION_JSON_CHARS,
            _MAX_EXTERNAL_ID_CHARS,
            *_candidate_match_params(candidate_key),
            candidate_key,
            candidate_key,
        ),
    ).fetchone()
    if row is None:
        return None
    persisted_key = row["candidate_key"] or row["fingerprint"]
    payload_json = row["payload_json"]
    action: Action | None = None
    if payload_json and not row["payload_truncated"]:
        # A stored item can stop validating later, for example after a limit
        # in the configuration is lowered. Without its payload the caller
        # parks this one row for review; raising here would fail every other
        # item of the batch on every run.
        with contextlib.suppress(RuntimeError):
            action = _deserialize_action_payload(
                payload_json,
                expected_candidate_key=persisted_key,
            )
    return _ActionRecord(
        candidate_key=persisted_key,
        fingerprint=row["fingerprint"],
        trigger_rowid=row["trigger_rowid"],
        status=row["status"],
        action=action,
        external_id=row["external_id"],
    )


def _insert_action_candidate(
    conn: sqlite3.Connection,
    action: Action,
) -> tuple[_ActionRecord, bool]:
    """Insert one candidate without committing the caller's transaction."""
    candidate_key = _action_fingerprint(action)
    existing = _load_action_record(conn, candidate_key)
    if existing is not None and existing.status != "superseded":
        return existing, False
    # Candidate identity gained an authoritative source revision after the
    # v9 migration. Older completed rows and aliases are intentionally
    # revision-less, so consult that historical identity before reserving a
    # new external write. Persisting the current key as an alias makes the
    # subsequent extraction snapshot self-contained and replay-safe.
    legacy_candidate_key = _action_fingerprint(
        action,
        include_source_revision=False,
    )
    if legacy_candidate_key != candidate_key:
        legacy = _load_action_record(conn, legacy_candidate_key)
        if legacy is not None and legacy.status != "superseded":
            conn.execute(
                """
                INSERT OR IGNORE INTO action_candidate_aliases
                    (candidate_key, fingerprint)
                VALUES (?, ?)
                """,
                (candidate_key, legacy.fingerprint),
            )
            linked = _load_action_record(conn, candidate_key)
            if linked is None:
                raise RuntimeError("legacy action candidate alias failed")
            return linked, False
    # A superseded row was retired before any write was attempted, so a fresh
    # answer may take its key.
    conn.execute(
        "DELETE FROM action_log WHERE candidate_key = ? AND status = 'superseded'",
        (candidate_key,),
    )
    cursor = conn.execute(
        """
        INSERT INTO action_log
            (fingerprint, source_rowids, action_type, status, external_id,
             updated_unix, candidate_key, trigger_rowid, candidate_ordinal,
             payload_json)
        VALUES (?, ?, ?, 'reserved', NULL, ?, ?, ?, ?, ?)
        ON CONFLICT(candidate_key) DO NOTHING
        """,
        (
            candidate_key,
            json.dumps(sorted(set(action.source_rowids))),
            action.type,
            time.time(),
            candidate_key,
            action.trigger_rowid,
            action.candidate_ordinal,
            _serialize_action_payload(action),
        ),
    )
    inserted = cursor.rowcount == 1
    record = _load_action_record(conn, candidate_key)
    if record is None:
        raise RuntimeError("action candidate reservation failed")
    return record, inserted


@dataclass(slots=True)
class _ActionBatchReservation:
    records: list[_ActionRecord]


@dataclass(slots=True, frozen=True)
class _DecodedActionSnapshot:
    keys: list[str]
    source_revision: int | None


def _decode_action_snapshot(value: Any) -> _DecodedActionSnapshot:
    """Validate the bounded candidate-key list stored for one trigger."""
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError) as e:
        raise RuntimeError("persisted action snapshot is invalid") from e
    source_revision: int | None = None
    if isinstance(parsed, dict):
        if set(parsed) != {"candidate_keys", "source_revision"}:
            raise RuntimeError("persisted action snapshot is invalid")
        source_revision = parsed["source_revision"]
        if (
            isinstance(source_revision, bool)
            or not isinstance(source_revision, int)
            or source_revision < 0
        ):
            raise RuntimeError("persisted action snapshot is invalid")
        parsed = parsed["candidate_keys"]
    if (
        not isinstance(parsed, list)
        or len(parsed) > MAX_ACTION_RESPONSE_ITEMS
        or any(not isinstance(key, str) or not key or len(key) > 256 for key in parsed)
        or len(set(parsed)) != len(parsed)
    ):
        raise RuntimeError("persisted action snapshot is invalid")
    return _DecodedActionSnapshot(
        keys=parsed,
        source_revision=source_revision,
    )


def _encode_action_snapshot(
    keys: Sequence[str],
    *,
    source_revision: int | None,
) -> str:
    """Encode legacy snapshots compactly and revision-aware snapshots safely."""
    payload: Any
    if source_revision is None:
        payload = list(keys)
    else:
        payload = {
            "candidate_keys": list(keys),
            "source_revision": source_revision,
        }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _snapshot_key_matches_trigger(
    conn: sqlite3.Connection,
    *,
    snapshot_key: str,
    record: _ActionRecord,
    trigger_rowid: int,
) -> bool:
    """Accept a direct trigger match or a conservative pre-v9 alias."""
    if record.trigger_rowid == trigger_rowid:
        return True
    alias = conn.execute(
        """
        SELECT 1
        FROM action_candidate_aliases
        WHERE candidate_key = ? AND fingerprint = ?
        """,
        (snapshot_key, record.fingerprint),
    ).fetchone()
    return alias is not None


@dataclass(slots=True, frozen=True)
class _TriggerBatchPlan:
    """Validated per-trigger grouping for one extraction batch."""

    trigger_rowids: list[int]
    grouped: dict[int, list[Action]]
    refreshed: set[int]
    revisions: dict[int, int]


def _plan_trigger_batches(
    actions: Sequence[Action],
    trigger_rowids: Sequence[int],
    authoritative_refresh_rowids: Sequence[int],
    trigger_revisions: Mapping[int, int] | None,
) -> _TriggerBatchPlan:
    """Group actions by their single trigger row and validate revision metadata."""
    normalized = sorted(
        {
            rowid
            for rowid in (
                *trigger_rowids,
                *(rowid for action in actions for rowid in action.source_rowids),
            )
            if type(rowid) is int and rowid > 0
        }
    )
    grouped: dict[int, list[Action]] = {rowid: [] for rowid in normalized}
    refreshed = {
        rowid for rowid in authoritative_refresh_rowids if type(rowid) is int and rowid > 0
    }
    if not refreshed.issubset(grouped):
        raise ValueError("refreshed triggers must be part of the extraction batch")
    revisions = dict(trigger_revisions or {})
    if not set(revisions).issubset(grouped):
        raise ValueError("trigger revisions must be part of the extraction batch")
    for trigger_rowid, revision in revisions.items():
        if (
            type(trigger_rowid) is not int
            or trigger_rowid <= 0
            or isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < 0
        ):
            raise ValueError("trigger revisions must be non-negative integers")
    for action in actions:
        source_rowids = sorted(set(action.source_rowids))
        if len(source_rowids) != 1 or source_rowids[0] not in grouped:
            raise ValueError("each action must identify exactly one trigger row")
        trigger_rowid = source_rowids[0]
        if action.source_revision is not None:
            existing_revision = revisions.setdefault(
                trigger_rowid,
                action.source_revision,
            )
            if existing_revision != action.source_revision:
                raise ValueError("action revision does not match its trigger")
        grouped[trigger_rowid].append(action)
    if any(len(items) > MAX_ACTION_RESPONSE_ITEMS for items in grouped.values()):
        raise ValueError("too many actions for one trigger")
    return _TriggerBatchPlan(
        trigger_rowids=normalized,
        grouped=grouped,
        refreshed=refreshed,
        revisions=revisions,
    )


def _freeze_trigger_snapshot(
    conn: sqlite3.Connection,
    trigger_rowid: int,
    actions: Sequence[Action],
    *,
    revision: int | None,
) -> list[str]:
    """Persist a trigger's first accepted candidate list inside the caller's transaction.

    A candidate that still has its payload can lack a snapshot only when an
    older version wrote it. Conservatively freeze that existing set rather
    than mixing it with fresh model output whose ordinals may have shifted.

    Otherwise earlier rows mean the trigger was edited after an earlier
    answer, which cleared their payloads. A row the edit retired before any
    write is ignored; any other one is a write that was made or may have
    been, so the new candidates wait for review.
    """
    keys = [
        str(row["candidate_key"])
        for row in conn.execute(
            """
            SELECT candidate_key
            FROM action_log
            WHERE trigger_rowid = ? AND candidate_key IS NOT NULL
              AND payload_json IS NOT NULL AND status != 'superseded'
            ORDER BY action_type, candidate_ordinal, candidate_key
            LIMIT ?
            """,
            (trigger_rowid, MAX_ACTION_RESPONSE_ITEMS + 1),
        )
        if row["candidate_key"]
    ]
    if len(keys) > MAX_ACTION_RESPONSE_ITEMS:
        raise RuntimeError("too many existing action candidates")
    if not keys:
        earlier_write_possible = (
            conn.execute(
                """
                SELECT 1
                FROM action_log
                WHERE trigger_rowid = ?
                  AND action_type != ?
                  AND status IN (
                      'created', 'dismissed', 'attempting',
                      'pending', 'needs_review'
                  )
                LIMIT 1
                """,
                (trigger_rowid, _UNEXTRACTED_ACTION_TYPE),
            ).fetchone()
            is not None
        )
        for action in actions:
            lookup_key = _action_fingerprint(action)
            _insert_action_candidate(conn, action)
            if earlier_write_possible:
                conn.execute(
                    """
                    UPDATE action_log
                    SET status = 'needs_review', updated_unix = ?
                    WHERE candidate_key = ? AND status = 'reserved'
                    """,
                    (time.time(), lookup_key),
                )
            keys.append(lookup_key)
    if len(set(keys)) != len(keys):
        raise RuntimeError("duplicate action candidate identity")
    conn.execute(
        """
        INSERT INTO action_extraction_batches
            (trigger_rowid, candidate_keys_json, updated_unix)
        VALUES (?, ?, ?)
        """,
        (
            trigger_rowid,
            _encode_action_snapshot(keys, source_revision=revision),
            time.time(),
        ),
    )
    return keys


def _reserve_action_batches(
    conn: sqlite3.Connection,
    actions: Sequence[Action],
    trigger_rowids: Sequence[int],
    authoritative_refresh_rowids: Sequence[int] = (),
    trigger_revisions: Mapping[int, int] | None = None,
) -> _ActionBatchReservation:
    """Atomically freeze all successful per-trigger extractions.

    A trigger revision's first accepted candidate list—including an empty
    list—is authoritative. Later model responses cannot insert or reorder
    candidates; delivery replays the exact persisted payloads. A revision
    following a finalized or uncertain external write is queued for manual
    review instead of risking an automatic duplicate.
    """
    plan = _plan_trigger_batches(
        actions,
        trigger_rowids,
        authoritative_refresh_rowids,
        trigger_revisions,
    )

    snapshot_keys: list[tuple[int, list[str]]] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        for trigger_rowid in plan.trigger_rowids:
            existing = conn.execute(
                """
                SELECT candidate_keys_json
                FROM action_extraction_batches
                WHERE trigger_rowid = ?
                """,
                (trigger_rowid,),
            ).fetchone()
            if existing is not None:
                decoded = _decode_action_snapshot(existing["candidate_keys_json"])
                keys = decoded.keys
                expected_revision = plan.revisions.get(trigger_rowid)
                if (
                    expected_revision is not None
                    and trigger_rowid in plan.refreshed
                    and decoded.source_revision != expected_revision
                ):
                    raise RuntimeError(
                        "persisted action snapshot revision does not match its trigger"
                    )
            else:
                keys = _freeze_trigger_snapshot(
                    conn,
                    trigger_rowid,
                    plan.grouped[trigger_rowid],
                    revision=plan.revisions.get(trigger_rowid),
                )
            snapshot_keys.append((trigger_rowid, keys))
        conn.commit()
    # Any exit, an interrupt included, must release the write lock and leave
    # nothing for a later commit on this connection to pick up.
    except BaseException:
        conn.rollback()
        raise

    records: list[_ActionRecord] = []
    seen_records: set[str] = set()
    for trigger_rowid, keys in snapshot_keys:
        for snapshot_key in keys:
            loaded_record = _load_action_record(conn, snapshot_key)
            if loaded_record is None or not _snapshot_key_matches_trigger(
                conn,
                snapshot_key=snapshot_key,
                record=loaded_record,
                trigger_rowid=trigger_rowid,
            ):
                raise RuntimeError("persisted action snapshot does not match its trigger")
            if loaded_record.candidate_key not in seen_records:
                records.append(loaded_record)
                seen_records.add(loaded_record.candidate_key)
    return _ActionBatchReservation(records=records)


def _park_unextracted_triggers(
    conn: sqlite3.Connection,
    trigger_revisions: Mapping[int, int],
    reasons: Mapping[int, str],
) -> list[int]:
    """Freeze a review-only snapshot for triggers the model cannot answer usably.

    Each trigger gets one payload-free ``needs_review`` row and a snapshot
    naming only that row, so the scanner can move past it while the trigger
    stays visible in ``--review-actions``. A trigger that already has a
    snapshot is left untouched. Returns the rowids parked by this call.
    """
    parked: list[int] = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        for trigger_rowid, revision in sorted(trigger_revisions.items()):
            if (
                type(trigger_rowid) is not int
                or trigger_rowid <= 0
                or isinstance(revision, bool)
                or not isinstance(revision, int)
                or revision < 0
            ):
                raise ValueError("parked triggers need a positive rowid and a revision")
            existing = conn.execute(
                "SELECT 1 FROM action_extraction_batches WHERE trigger_rowid = ?",
                (trigger_rowid,),
            ).fetchone()
            if existing is not None:
                continue
            encoded = json.dumps(
                {
                    "source_revision": revision,
                    "source_rowids": [trigger_rowid],
                    "type": _UNEXTRACTED_ACTION_TYPE,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            key = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            now = time.time()
            conn.execute(
                """
                INSERT OR IGNORE INTO action_log
                    (fingerprint, source_rowids, action_type, status, external_id,
                     updated_unix, candidate_key, trigger_rowid, candidate_ordinal,
                     payload_json, review_reason)
                VALUES (?, ?, ?, 'needs_review', NULL, ?, ?, ?, 0, NULL, ?)
                """,
                (
                    key,
                    json.dumps([trigger_rowid]),
                    _UNEXTRACTED_ACTION_TYPE,
                    now,
                    key,
                    trigger_rowid,
                    _sanitize_arg(reasons.get(trigger_rowid, ""), max_len=200) or None,
                ),
            )
            conn.execute(
                """
                INSERT INTO action_extraction_batches
                    (trigger_rowid, candidate_keys_json, updated_unix)
                VALUES (?, ?, ?)
                """,
                (
                    trigger_rowid,
                    _encode_action_snapshot([key], source_revision=revision),
                    now,
                ),
            )
            parked.append(trigger_rowid)
        conn.commit()
    # Any exit, an interrupt included, must release the write lock and leave
    # nothing for a later commit on this connection to pick up.
    except BaseException:
        conn.rollback()
        raise
    return parked


def _frozen_triggers(
    conn: sqlite3.Connection,
    trigger_revisions: Mapping[int, int],
) -> tuple[set[int], set[int]]:
    """Split triggers that have a snapshot into ``(settled, stale)``.

    A settled trigger's accepted candidates are frozen for its current
    revision: the ledger alone decides what happens to them, so the message
    need not be read or sent again. A stale snapshot belongs to another
    revision, or names a candidate an edit retired. A snapshot from before
    revisions were recorded is taken as current; the scan of edited messages
    replaces it when its message changes.
    """
    settled: set[int] = set()
    stale: set[int] = set()
    for trigger_rowid, revision in trigger_revisions.items():
        row = conn.execute(
            "SELECT candidate_keys_json FROM action_extraction_batches WHERE trigger_rowid = ?",
            (trigger_rowid,),
        ).fetchone()
        if row is None:
            continue
        snapshot = _decode_action_snapshot(row["candidate_keys_json"])
        records = (_load_action_record(conn, key) for key in snapshot.keys)
        current = snapshot.source_revision in (None, revision) and not any(
            record is not None and record.status == "superseded" for record in records
        )
        (settled if current else stale).add(trigger_rowid)
    return settled, stale


@dataclass(slots=True, frozen=True)
class _QueuedAction:
    """An accepted action that no live run has settled yet."""

    candidate_key: str
    # When its trigger's answer was frozen; ``None`` when that is not on record.
    queued_unix: float | None


def _queued_actions(conn: sqlite3.Connection, *, limit: int) -> list[_QueuedAction]:
    """Return unsettled actions, the longest untried first.

    :func:`_note_delivery_failure` moves a failed one to the back, so with
    more of them than ``limit`` every one still gets its turn. The queue time
    is the older of the two records of it: an upgrade that added snapshots to
    existing rows stamped them with the time of the upgrade.
    """
    return [
        _QueuedAction(
            candidate_key=str(row["candidate_key"]),
            queued_unix=None if row["queued_unix"] is None else float(row["queued_unix"]),
        )
        for row in conn.execute(
            """
            SELECT substr(log.candidate_key,1,?) AS candidate_key,
                   MIN(batch.updated_unix, log.updated_unix) AS queued_unix
            FROM action_log AS log
            LEFT JOIN action_extraction_batches AS batch
              ON batch.trigger_rowid = log.trigger_rowid
            WHERE log.status IN ('reserved', 'attempting', 'pending')
              AND log.candidate_key IS NOT NULL
            ORDER BY log.updated_unix ASC, log.candidate_key ASC
            LIMIT ?
            """,
            (_MAX_LEDGER_KEY_CHARS, limit),
        )
    ]


def _note_delivery_failure(conn: sqlite3.Connection, fingerprint: str) -> None:
    """Move a still-unsettled action behind the others waiting for delivery."""
    try:
        conn.execute(
            f"""
            UPDATE action_log
            SET updated_unix = ?
            WHERE {_CANDIDATE_MATCH_SQL}
              AND status IN ('reserved', 'attempting', 'pending')
            """,
            (time.time(), *_candidate_match_params(fingerprint)),
        )
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _mark_action_attempting(
    conn: sqlite3.Connection,
    fingerprint: str,
) -> None:
    """Durably mark the last safe point before an external write attempt."""
    try:
        cursor = conn.execute(
            f"""
            UPDATE action_log
            SET status = 'attempting', updated_unix = ?
            WHERE {_CANDIDATE_MATCH_SQL}
              AND status = 'reserved'
            """,
            (time.time(), *_candidate_match_params(fingerprint)),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("action was not in the reserved state")
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _unclaimed_reminder(
    conn: sqlite3.Connection,
    action: Action,
    reminder_ids: Sequence[str],
) -> str | None:
    """Pick the reminder that can only be ``action``'s from equal-looking ones.

    One message can yield several reminders with the same title and notes
    ("the 10th and the 17th"). An id recorded for another action is not this
    one's. ``None`` means every id is, so this action was never written.
    Raises ``LookupError`` when an unrecorded one may belong to a sibling
    whose own id was never learned.
    """
    ids_sql, ids = db.sql_in_list(list(reminder_ids))
    recorded = {
        row["external_id"]
        for row in conn.execute(
            f"SELECT external_id FROM action_log WHERE external_id IN {ids_sql}", ids
        )
    }
    unclaimed = [reminder_id for reminder_id in reminder_ids if reminder_id not in recorded]
    if not unclaimed:
        return None
    siblings = conn.execute(
        """
        SELECT substr(payload_json,1,?) AS payload_json
        FROM action_log
        WHERE trigger_rowid = ? AND action_type IN ('reminder', 'todo')
          AND NOT (action_type = ? AND candidate_ordinal = ?)
          AND status IN ('created', 'attempting', 'pending', 'needs_review')
          AND external_id IS NULL
        LIMIT ?
        """,
        (
            _MAX_PERSISTED_ACTION_JSON_CHARS,
            action.trigger_rowid,
            action.type,
            action.candidate_ordinal,
            MAX_ACTION_RESPONSE_ITEMS,
        ),
    ).fetchall()
    normalized_action_title = _sanitize_arg(action.title, max_len=200).casefold()
    for sibling in siblings:
        payload = _payload_object(sibling["payload_json"])
        title = payload.get("title") if payload is not None else None
        # Reminders compares sanitized names without case, so this does too.
        if (
            not isinstance(title, str)
            or _sanitize_arg(title, max_len=200).casefold() == normalized_action_title
        ):
            raise LookupError("a sibling action may own the reminder")
    return unclaimed[0]


def _mark_action_created(
    conn: sqlite3.Connection,
    fingerprint: str,
    external_id: str | None,
) -> None:
    try:
        cursor = conn.execute(
            f"""
            UPDATE action_log
            SET status = 'created', external_id = ?, updated_unix = ?
            WHERE {_CANDIDATE_MATCH_SQL}
            """,
            (external_id, time.time(), *_candidate_match_params(fingerprint)),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("action completion record was not found")
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _mark_action_needs_review(
    conn: sqlite3.Connection,
    fingerprint: str,
    reason: str | None = None,
) -> None:
    """Record an indeterminate non-idempotent write without retrying it."""
    try:
        cursor = conn.execute(
            f"""
            UPDATE action_log
            SET status = 'needs_review',
                review_reason = COALESCE(?, review_reason),
                updated_unix = ?
            WHERE {_CANDIDATE_MATCH_SQL}
            """,
            (
                None if reason is None else _sanitize_arg(reason, max_len=200),
                time.time(),
                *_candidate_match_params(fingerprint),
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("action review record was not found")
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _mark_action_dismissed(
    conn: sqlite3.Connection,
    fingerprint: str,
    reason: str,
) -> None:
    """Finalize a candidate that must never be written, recording why.

    Used for a restatement of an existing action and for a plan change whose
    target event is gone. Only a candidate still short of a completed write
    may be retired this way; ``dismissed`` keeps a later replay of the same
    trigger from delivering it.
    """
    try:
        cursor = conn.execute(
            f"""
            UPDATE action_log
            SET status = 'dismissed', review_reason = ?, updated_unix = ?
            WHERE {_CANDIDATE_MATCH_SQL}
              AND status IN ('reserved', 'attempting', 'pending')
            """,
            (
                _sanitize_arg(reason, max_len=200),
                time.time(),
                *_candidate_match_params(fingerprint),
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("dismissed action record was not awaiting delivery")
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _invalidate_action_triggers(
    conn: sqlite3.Connection,
    trigger_rowids: Sequence[int],
) -> None:
    """Retire stale snapshots before re-extracting an edit/retraction.

    Never-attempted candidates become ``superseded``, as does an unresolved
    review-only placeholder for a revision the model could not answer. An
    attempt whose outcome may be external is retained for manual review. Finalized history
    remains finalized, while every old payload is removed and the trigger's
    extraction snapshot is deleted so a new local revision can be frozen.
    """
    normalized = sorted({rowid for rowid in trigger_rowids if type(rowid) is int and rowid > 0})
    if len(normalized) != len(trigger_rowids):
        raise ValueError("revision trigger rowids must be unique positive integers")
    if not normalized:
        return
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            """
            UPDATE action_log
            SET status = CASE
                    WHEN status = 'reserved' THEN 'superseded'
                    WHEN action_type = ? AND status = 'needs_review' THEN 'superseded'
                    WHEN status IN ('attempting', 'pending') THEN 'needs_review'
                    ELSE status
                END,
                payload_json = NULL,
                updated_unix = ?
            WHERE trigger_rowid = ?
            """,
            [(_UNEXTRACTED_ACTION_TYPE, time.time(), rowid) for rowid in normalized],
        )
        conn.executemany(
            "DELETE FROM action_extraction_batches WHERE trigger_rowid = ?",
            [(rowid,) for rowid in normalized],
        )
        conn.commit()
    # Any exit, an interrupt included, must release the write lock and leave
    # nothing for a later commit on this connection to pick up.
    except BaseException:
        conn.rollback()
        raise


def _action_source_is_current(
    conn: sqlite3.Connection,
    action: Action,
) -> bool:
    """Check the trigger immediately before crossing an external boundary."""
    if action.source_revision is None:
        return True
    trigger_rowid = action.trigger_rowid
    if trigger_rowid is None:
        return False
    row = conn.execute(
        "SELECT date_edited, date_retracted FROM messages WHERE rowid = ?",
        (trigger_rowid,),
    ).fetchone()
    if row is None or row["date_retracted"]:
        return False
    try:
        current_revision = _message_revision(dict(row))
    except ValueError as e:
        raise RuntimeError("trigger revision metadata is invalid") from e
    return current_revision == action.source_revision
