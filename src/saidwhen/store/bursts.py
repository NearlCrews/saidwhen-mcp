"""Burst-aware grouping of incoming iMessages.

A *burst* is a run of consecutive messages from the same chat where adjacent
messages are < ``gap_min`` minutes apart. Bursts are the unit the action
extractor sees, so a URL in one bubble and "Today at 4:45" in the next can be
fused into a single calendar event.

This module is deliberately small and side-effect-free except for
:func:`fetch_burst_context`, which reads the SQLite mirror via the same
``db.get_conn()`` pattern other modules use.

Public API
----------
- :class:`Burst` — one chat's worth of contiguous messages.
- :func:`group_into_bursts` — pure grouping (no I/O).
- :func:`fetch_burst_context` — DB lookup of the messages around a burst.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from saidwhen import config
from saidwhen.store import db, message_types

# Burst boundary: gap between adjacent messages >= ``gap_min`` minutes.
DEFAULT_GAP_MIN: int = 5

# Window (minutes) for context messages before a burst, and after it on request.
DEFAULT_LOOKBACK_MIN: int = 15


def message_select_sql() -> str:
    """Return the shared SELECT/FROM/JOIN clause for :func:`row_to_message_dict`."""
    return f"""
SELECT m.rowid,
       substr(m.text,1,{config.ACTION_MAX_MESSAGE_BYTES + 1}) AS text,
       m.date_unix, substr(m.sender_handle,1,512) AS sender_handle, m.is_from_me,
       m.date_edited, m.date_retracted,
       m.chat_id,
       substr(c.display_name,1,1024) AS chat_name,
       substr(c.participants,1,4096) AS chat_participants
FROM messages m
LEFT JOIN chats c ON m.chat_id = c.chat_id
"""


# SELECT/FROM/JOIN clause shared by inbound-message queries that produce
# rows for ``row_to_message_dict``. Append a WHERE / ORDER BY at the call
# site. Single source of truth for the column set.
MESSAGE_SELECT = message_select_sql()
# Rows that are not something a person said: an unsent message (its mirrored
# text is the ``[unsent]`` placeholder) and a tapback (its mirrored text is a
# rendered "reacted to" line quoting another message). They stay out of
# action prompts and out of the excerpts written to Calendar and Reminders.
# Needs the ``messages`` alias ``m``.
CONVERSATION_TEXT_FILTER_SQL = (
    f"COALESCE(m.date_retracted, 0) = 0 AND {message_types.non_tapback_sql('m')}"
)


@dataclass
class Burst:
    """A run of contiguous messages from a single chat.

    Attributes:
        chat_id: Identifier for the chat. Either the integer ``chat_id`` from
            the SQLite mirror (preferred when available) or the ``chat``
            display name as a fallback. Whatever stable key was used to group.
        chat: Human-readable chat name (best effort; may equal ``chat_id`` if
            no display name was present on the messages).
        messages: Messages in the burst, sorted ascending by ``date_unix``.
            Each dict has the same shape as
            :func:`saidwhen.actions.extraction.fetch_new_messages` output,
            optionally with ``is_context`` set (``True`` for messages pulled
            in via lookback, ``False``/missing for new messages).
        has_new: ``True`` iff at least one message in the burst is new
            (``is_context`` is missing or ``False``). When this is ``False``
            the caller should skip the burst entirely — there is no trigger
            message to emit an action for.
        oldest_ts: ``date_unix`` of the earliest message in the burst.

    """

    chat_id: int | str | None
    chat: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    has_new: bool = False
    oldest_ts: float = 0.0


def _chat_key(msg: dict[str, Any]) -> int | str | None:
    """Pick the most stable chat identifier available on a message dict.

    Prefers ``chat_id`` (integer from the mirror); falls back to the ``chat``
    display name. Returns ``None`` for messages with neither; the grouping
    function deliberately isolates such messages so unrelated orphan rows
    cannot be fused into one burst.
    """
    cid: int | str | None = msg.get("chat_id")
    if cid is not None:
        return cid
    chat: int | str | None = msg.get("chat")
    return chat


def _is_new(msg: dict[str, Any]) -> bool:
    """Treat a message as *new* unless it's explicitly marked as context.

    A missing ``is_context`` key counts as new — that's what
    :func:`saidwhen.actions.extraction.fetch_new_messages` produces today,
    and we don't want to silently mark the entire iMessage stream as context.
    """
    return not msg.get("is_context")


def _message_timestamp(msg: dict[str, Any]) -> float:
    """Return a finite timestamp or fail clearly instead of silently using 0."""
    try:
        timestamp = float(msg["date_unix"])
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError("each message must have a numeric date_unix") from e
    if not math.isfinite(timestamp):
        raise ValueError("each message date_unix must be finite")
    return timestamp


def _finite_float(value: Any, message: str) -> float:
    """Convert a public numeric argument, rejecting booleans and non-finite values."""
    if isinstance(value, bool):
        raise ValueError(message)
    try:
        number = float(value)
    except (TypeError, ValueError) as e:
        raise ValueError(message) from e
    if not math.isfinite(number):
        raise ValueError(message)
    return number


def _minutes_to_seconds(value: float, *, name: str) -> float:
    """Validate a public minute-duration argument and convert it to seconds."""
    message = f"{name} must be a non-negative finite number"
    minutes = _finite_float(value, message)
    if minutes < 0:
        raise ValueError(message)
    return minutes * 60


def group_into_bursts(
    messages: Iterable[dict[str, Any]],
    gap_min: float = DEFAULT_GAP_MIN,
) -> list[Burst]:
    """Group messages into per-chat bursts.

    A new burst starts when:
      * the chat changes, or
      * the gap to the previous message is >= ``gap_min`` minutes.

    Pure function — no DB access, no global state. Messages are sorted
    internally so callers don't need to pre-sort.

    Args:
        messages: Iterable of message dicts. Each must have ``date_unix``
            (float) and a chat identifier (``chat_id`` preferred, ``chat``
            accepted). May include both new messages (``is_context``
            unset/False) and context messages (``is_context=True``).
        gap_min: Burst boundary in minutes. Defaults to
            :data:`DEFAULT_GAP_MIN`. A gap exactly equal to ``gap_min``
            counts as a boundary (treated as ``>=``, not ``>``).

    Returns:
        List of :class:`Burst`, grouped per chat (in a stable key order, not
        numeric ``chat_id`` order) and ordered by ``oldest_ts`` within a chat.

    """
    gap_secs = _minutes_to_seconds(gap_min, name="gap_min")

    # Decorate before sorting so messages without any chat identifier get a
    # unique group token. Grouping all ``None`` keys together could leak text
    # between unrelated orphan messages in the LLM extraction prompt.
    decorated: list[tuple[tuple[str, str | int], float, int, int | str | None, dict[str, Any]]] = []
    for position, msg in enumerate(messages):
        key = _chat_key(msg)
        token: tuple[str, str | int]
        if key is None:
            token = ("unknown", position)
        else:
            token = ("known", f"{type(key).__qualname__}:{key!r}")
        decorated.append((token, _message_timestamp(msg), position, key, msg))

    if not decorated:
        return []

    sorted_msgs = sorted(decorated, key=lambda item: item[:3])

    bursts: list[Burst] = []
    current: Burst | None = None
    prev_token: tuple[str, str | int] | None = None
    prev_ts: float = 0.0

    for token, ts, _position, key, msg in sorted_msgs:
        new_chat = token != prev_token
        big_gap = (current is not None) and (ts - prev_ts >= gap_secs)

        if current is None or new_chat or big_gap:
            if current is not None:
                bursts.append(current)
            current = Burst(
                chat_id=key,
                chat=str(msg.get("chat") or key or ""),
                oldest_ts=ts,
            )

        current.messages.append(msg)
        if _is_new(msg):
            current.has_new = True

        prev_token = token
        prev_ts = ts

    if current is not None:
        bursts.append(current)

    return bursts


def row_to_message_dict(
    row: sqlite3.Row,
    contacts: dict[str, str],
    *,
    is_context: bool,
) -> dict[str, Any]:
    """Shape a mirror row to the dict format the action extractor consumes.

    The query must select the columns named in :data:`MESSAGE_SELECT`.
    Outgoing messages are always context, never action triggers.
    """
    is_from_me = bool(row["is_from_me"])
    handle = row["sender_handle"] or ""
    name = "Me" if is_from_me else (contacts.get(handle) or handle or "Unknown")
    date_unix = row["date_unix"]
    text = config.truncate_utf8(
        row["text"],
        config.ACTION_MAX_MESSAGE_BYTES,
        marker="…[truncated]",
    )
    row_keys = set(row.keys())
    raw_participants = row["chat_participants"] if "chat_participants" in row_keys else None
    chat_label = (
        row["chat_name"]
        or (db.format_participants(raw_participants, contacts) if raw_participants else "")
        or "Unknown"
    )
    return {
        "rowid": row["rowid"],
        "text": text,
        "sender": name,
        "sender_handle": handle,
        "is_from_me": is_from_me,
        "date_unix": date_unix,
        "date_str": config.format_ts(date_unix),
        "chat": chat_label,
        "chat_id": row["chat_id"],
        "is_context": is_context or is_from_me,
        # These stay local (they are deliberately omitted from the provider
        # prompt) and bind an extracted action to the exact mirrored revision.
        "date_edited": row["date_edited"],
        "date_retracted": row["date_retracted"],
    }


def contact_names_for_rows(
    conn: sqlite3.Connection,
    rows: Sequence[sqlite3.Row],
) -> dict[str, str]:
    """Resolve only handles present in an already bounded message result."""
    handles: set[str] = set()
    for row in rows:
        if row["sender_handle"]:
            handles.add(str(row["sender_handle"]))
        try:
            participants = row["chat_participants"]
        except IndexError:
            participants = None
        if participants:
            handles.update(db.split_handles(str(participants))[:32])
    return db.get_contact_names(conn, list(handles))


def fetch_burst_context(
    chat_id: int | str | None,
    before_ts: float,
    lookback_min: float = DEFAULT_LOOKBACK_MIN,
    *,
    through_ts: float | None = None,
    exclude_rowids: Collection[int] = (),
) -> list[dict[str, Any]]:
    """Fetch the context messages of a burst from the SQLite mirror.

    Returns conversation messages from ``chat_id`` whose ``date_unix`` falls in
    ``[before_ts - lookback_min*60, before_ts)`` (inclusive lower bound,
    exclusive upper bound). Each returned dict has the same shape as
    :func:`saidwhen.actions.extraction.fetch_new_messages` output, plus
    ``is_context=True``. ``through_ts``, the time of the burst's last message,
    extends the window to the messages inside the burst and up to the same
    ``lookback_min`` after it. ``exclude_rowids`` names the burst's own
    messages, which are not context.
    At most :data:`config.ACTION_CONTEXT_MAX_MESSAGES` messages are returned,
    the nearest to the burst. If others were omitted, every returned message
    has ``context_truncated=True`` so the prompt cannot mistake the bounded
    window for a complete conversation.

    A mirror read failure raises a message-safe :class:`RuntimeError`.
    Callers must not continue or advance their scanner watermark with
    incomplete context.

    Note: this returns both incoming and outgoing messages in the window,
    including those shorter than ``ACTION_MIN_CHARS``. Context messages exist
    to ground the LLM (an outgoing question or one-word answer can change the
    meaning of a later action), so trigger-message direction and length
    filters are intentionally not applied here. Unsent messages and tapbacks
    are left out (:data:`CONVERSATION_TEXT_FILTER_SQL`), as they are for
    triggers.
    """
    if isinstance(chat_id, bool) or not isinstance(chat_id, int) or chat_id <= 0:
        return []

    before_ts = _finite_float(before_ts, "before_ts must be a finite number")
    window_secs = _minutes_to_seconds(lookback_min, name="lookback_min")
    if through_ts is None:
        last_ts = until_ts = before_ts
    else:
        last_ts = _finite_float(through_ts, "through_ts must be a finite number")
        if last_ts < before_ts:
            raise ValueError("through_ts must not precede before_ts")
        until_ts = last_ts + window_secs
    excluded_sql, excluded = db.sql_in_list(list(exclude_rowids))
    max_messages = config.ACTION_CONTEXT_MAX_MESSAGES

    try:
        conn = db.get_conn()
        rows = conn.execute(
            message_select_sql()
            + """
            WHERE m.chat_id = ?
              AND m.text IS NOT NULL
              AND m.text != ''
              AND m.date_unix >= ?
              AND m.date_unix < ?
              AND """
            + CONVERSATION_TEXT_FILTER_SQL
            + f"""
              AND m.rowid NOT IN {excluded_sql}
            ORDER BY MAX(? - m.date_unix, m.date_unix - ?, 0),
                     m.date_unix DESC, m.rowid DESC
            LIMIT ?
            """,
            (
                chat_id,
                before_ts - window_secs,
                until_ts,
                *excluded,
                before_ts,
                last_ts,
                max_messages + 1,
            ),
        ).fetchall()
    except sqlite3.Error as e:
        raise RuntimeError("burst context read failed") from e

    if not rows:
        return []

    truncated = len(rows) > max_messages
    rows = sorted(rows[:max_messages], key=lambda row: (row["date_unix"], row["rowid"]))
    try:
        contacts = contact_names_for_rows(conn, rows)
    except sqlite3.Error as e:
        raise RuntimeError("burst context identity read failed") from e

    result = [row_to_message_dict(row, contacts, is_context=True) for row in rows]
    if truncated:
        for message in result:
            message["context_truncated"] = True
    return result
