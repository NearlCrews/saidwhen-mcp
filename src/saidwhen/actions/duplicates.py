"""Restatement detection for new create candidates.

The ledger's idempotency key is the trigger *message*, so a plan that a later
message repeats ("see you Saturday at 7", a recurring appointment reminder)
would otherwise become a second calendar event or reminder. This module
compares a candidate with actions already created from the same chat, using
only local ledger and mirror rows: no provider call, no external lookup.

A clear match is skipped; a partial one is parked for review, so a genuinely
separate item is never dropped silently.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date as date_type
from typing import Any, Literal

from saidwhen import config
from saidwhen.actions.extraction import Action, _sink_type
from saidwhen.actions.ledger import (
    _MAX_EXTERNAL_ID_CHARS,
    _MAX_LEDGER_KEY_CHARS,
    _MAX_PERSISTED_ACTION_JSON_CHARS,
    _payload_object,
)
from saidwhen.actions.text import (
    MAX_REFERENCE_TEXT_CHARS,
    message_references,
    title_without_references,
)

# Jaccard overlap of title words. Repeats of one automated or copied message
# score at or near 1.0; two different errands that share a verb ("pick up
# X" / "pick up Y") score about a third.
_DUPLICATE_SIMILARITY = 0.6
_REVIEW_SIMILARITY = 0.4

_MAX_PRIOR_ROWS = 200
_SECONDS_PER_DAY = 86_400.0

_TITLE_STOPWORDS = frozenset(
    {"the", "and", "for", "with", "our", "your", "that", "this", "from", "about"}
)
# Short words that say nothing about which item a title names. Any other short
# token does: a name ("Al"), a number, a size.
_SHORT_FUNCTION_WORDS = frozenset(
    {
        *("a", "an", "as", "at", "be", "by", "do", "go", "if", "in", "is", "it", "me", "my"),
        *("of", "on", "or", "s", "so", "t", "to", "up", "us", "we"),
    }
)
_TITLE_TOKEN_RE = re.compile(r"[^\W_]+")

_Sink = Literal["calendar_event", "reminder"]
_Schedule = Literal["same", "partial", "different", "unrelated"]


@dataclass(frozen=True, slots=True)
class _PriorAction:
    """A comparable earlier action: ledger-created, or previewed in this dry run."""

    key: str
    sink: _Sink
    title: str
    date: date_type | None
    minutes: int | None
    chat_id: int
    trigger_rowid: int
    trigger_unix: float
    external_id: str | None = None
    # Reference codes in the trigger message; see ``text.message_references``.
    references: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Restatement:
    """Why a candidate must not be written as a new item.

    ``reason`` is scanner-written status text and never contains message
    content, titles, or contact details.
    """

    kind: Literal["duplicate", "review"]
    reason: str


def _title_tokens(title: str) -> frozenset[str]:
    return frozenset(
        token
        for token in _TITLE_TOKEN_RE.findall(title.casefold())
        if (len(token) > 2 or (len(token) >= 2 and not token.isascii()))
        and token not in _TITLE_STOPWORDS
    )


def _each_names_something_else(left: str, right: str) -> bool:
    """Whether each title has a content word, however short, that the other lacks.

    "Call Al" and "Call Bo", or "Pay invoice 41" and "Pay invoice 42", share
    every long word and are still two items. A title that only adds words to
    the other is the usual shape of a repeat.
    """
    ignored = _TITLE_STOPWORDS | _SHORT_FUNCTION_WORDS
    left_words, right_words = (
        set(_TITLE_TOKEN_RE.findall(title.casefold())) - ignored for title in (left, right)
    )
    return bool(left_words - right_words) and bool(right_words - left_words)


def _title_similarity(left: str, right: str) -> float:
    """Word overlap of two titles in ``[0.0, 1.0]``."""
    if " ".join(left.casefold().split()) == " ".join(right.casefold().split()):
        return 1.0
    left_tokens, right_tokens = _title_tokens(left), _title_tokens(right)
    union = left_tokens | right_tokens
    if not union:
        return 0.0
    return len(left_tokens & right_tokens) / len(union)


def _comparable_title(action: _PriorAction) -> str:
    """Return the title without the codes its own message names.

    ``title_with_reference`` adds the code to new titles; earlier ones lack
    it, and the code must not count as a word the two titles fail to share.
    """
    return title_without_references(action.title, action.references)


def _parse_date(value: Any) -> date_type | None:
    """Return the calendar date; raise ``ValueError`` for a malformed one."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("date must be text")
    return config.parse_calendar_date(value)


def _parse_minutes(value: Any) -> int | None:
    """Return minutes after midnight; raise ``ValueError`` for a malformed time."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("time must be text")
    try:
        parsed = config.parse_naive_datetime(value, "%H:%M")
    except ValueError:
        raise ValueError("time must be HH:MM") from None
    return parsed.hour * 60 + parsed.minute


def _trigger_origin(
    conn: sqlite3.Connection, action: Action
) -> tuple[int, int, float, frozenset[str]] | None:
    """Return the candidate's ``(trigger_rowid, chat_id, sent_unix, references)`` if known."""
    trigger_rowid = action.trigger_rowid
    if trigger_rowid is None:
        return None
    row = conn.execute(
        "SELECT chat_id, date_unix, substr(text,1,?) AS text FROM messages WHERE rowid = ?",
        (MAX_REFERENCE_TEXT_CHARS, trigger_rowid),
    ).fetchone()
    if row is None or row["chat_id"] is None or row["date_unix"] is None:
        return None
    return (
        trigger_rowid,
        int(row["chat_id"]),
        float(row["date_unix"]),
        message_references(row["text"]),
    )


def prior_from_action(
    conn: sqlite3.Connection,
    key: str,
    action: Action,
) -> _PriorAction | None:
    """Describe a create candidate in comparable form.

    ``None`` when it is a plan change, or its trigger or schedule cannot be
    established locally: such a candidate is never matched against anything.
    """
    if action.change_type:
        return None
    origin = _trigger_origin(conn, action)
    if origin is None:
        return None
    trigger_rowid, chat_id, trigger_unix, references = origin
    try:
        action_date = _parse_date(action.date)
        action_minutes = _parse_minutes(action.time)
    except ValueError:
        return None
    return _PriorAction(
        key=key,
        sink=_sink_type(action.type),
        title=action.title,
        date=action_date,
        minutes=action_minutes,
        chat_id=chat_id,
        trigger_rowid=trigger_rowid,
        trigger_unix=trigger_unix,
        references=references,
    )


def _created_priors(
    conn: sqlite3.Connection,
    *,
    sink: _Sink,
    chat_id: int,
    trigger_rowid: int,
) -> list[_PriorAction]:
    """Load created create-actions of one sink from other messages in the same chat.

    Rows without a live, bounded payload or a live trigger message are
    skipped, never treated as matches.
    """
    action_types = ("calendar_event",) if sink == "calendar_event" else ("reminder", "todo")
    placeholders = ",".join("?" for _ in action_types)
    rows = conn.execute(
        f"""
        SELECT substr(log.candidate_key,1,?) AS candidate_key,
               substr(log.external_id,1,?) AS external_id,
               substr(log.payload_json,1,?) AS payload_json,
               log.trigger_rowid AS trigger_rowid,
               origin.date_unix AS trigger_unix,
               substr(origin.text,1,?) AS trigger_text
        FROM action_log AS log
        JOIN messages AS origin ON origin.rowid = log.trigger_rowid
        WHERE log.status = 'created'
          AND log.action_type IN ({placeholders})
          AND log.change_target_id IS NULL
          AND log.candidate_key IS NOT NULL
          AND log.payload_json IS NOT NULL
          AND LENGTH(log.candidate_key)<=?
          AND LENGTH(log.payload_json)<=?
          AND origin.chat_id = ?
          AND log.trigger_rowid != ?
        ORDER BY log.updated_unix DESC, log.candidate_key
        LIMIT ?
        """,  # placeholders only; every value is bound
        (
            _MAX_LEDGER_KEY_CHARS,
            _MAX_EXTERNAL_ID_CHARS,
            _MAX_PERSISTED_ACTION_JSON_CHARS,
            MAX_REFERENCE_TEXT_CHARS,
            *action_types,
            _MAX_LEDGER_KEY_CHARS,
            _MAX_PERSISTED_ACTION_JSON_CHARS,
            chat_id,
            trigger_rowid,
            _MAX_PRIOR_ROWS,
        ),
    ).fetchall()
    priors: list[_PriorAction] = []
    for row in rows:
        payload = _payload_object(row["payload_json"])
        if payload is None or payload.get("change_type"):
            continue
        title = payload.get("title")
        if not isinstance(title, str) or row["trigger_unix"] is None:
            continue
        try:
            prior_date = _parse_date(payload.get("date"))
            prior_minutes = _parse_minutes(payload.get("time"))
        except ValueError:
            continue
        external_id = row["external_id"]
        priors.append(
            _PriorAction(
                key=str(row["candidate_key"]),
                sink=sink,
                title=title,
                date=prior_date,
                minutes=prior_minutes,
                chat_id=chat_id,
                trigger_rowid=int(row["trigger_rowid"]),
                trigger_unix=float(row["trigger_unix"]),
                external_id=str(external_id) if external_id else None,
                references=message_references(row["trigger_text"]),
            )
        )
    return priors


def _schedule_relation(prior: _PriorAction, candidate: _PriorAction) -> _Schedule:
    """Relate two actions' dates/times; ``unrelated`` rules out a restatement."""
    if prior.date is None or candidate.date is None:
        window_seconds = config.ACTION_DUPLICATE_WINDOW_DAYS * _SECONDS_PER_DAY
        if window_seconds <= 0 or abs(candidate.trigger_unix - prior.trigger_unix) > window_seconds:
            return "unrelated"
        return "same" if prior.date is None and candidate.date is None else "partial"
    if prior.date != candidate.date:
        return "unrelated"
    if prior.minutes == candidate.minutes:
        return "same"
    if prior.minutes is None or candidate.minutes is None:
        return "partial"
    return "different"


def _marked_cancelled(conn: sqlite3.Connection, prior: _PriorAction) -> bool:
    """Whether a completed plan change marked the prior calendar event cancelled."""
    if prior.sink != "calendar_event" or not prior.external_id:
        return False
    rows = conn.execute(
        """
        SELECT substr(payload_json,1,?) AS payload_json
        FROM action_log
        WHERE change_target_id = ? AND status = 'created'
          AND payload_json IS NOT NULL AND LENGTH(payload_json)<=?
        LIMIT 20
        """,
        (
            _MAX_PERSISTED_ACTION_JSON_CHARS,
            prior.external_id,
            _MAX_PERSISTED_ACTION_JSON_CHARS,
        ),
    ).fetchall()
    return any(
        (payload := _payload_object(row["payload_json"])) is not None
        and payload.get("change_type") == "cancel"
        for row in rows
    )


def _verdict(
    conn: sqlite3.Connection,
    prior: _PriorAction,
    relation: _Schedule,
    similarity: float,
    *,
    distinct_words: bool,
) -> tuple[Literal["duplicate", "review"], str] | None:
    """Apply the decision table to one comparable prior.

    ``distinct_words`` (:func:`_each_names_something_else`) rules out a silent
    skip: a person decides whether the two are one item.
    """
    if relation == "same":
        if similarity >= _DUPLICATE_SIMILARITY:
            if _marked_cancelled(conn, prior):
                return "review", "matches an event marked cancelled"
            if distinct_words:
                return "review", "similar title, same schedule"
            return "duplicate", ""
        if similarity >= _REVIEW_SIMILARITY:
            return "review", "similar title, same schedule"
    elif relation == "partial":
        if similarity >= _REVIEW_SIMILARITY:
            return "review", "similar title, only one has a date or time"
    elif relation == "different" and similarity >= _DUPLICATE_SIMILARITY:
        return "review", "same title and day, different time"
    return None


def find_restatement(
    conn: sqlite3.Connection,
    action: Action,
    candidate_key: str,
    *,
    previewed: Sequence[_PriorAction] = (),
) -> Restatement | None:
    """Return why ``action`` restates an existing action, or ``None`` to write it.

    Compared against created actions of the same sink (Calendar, or
    Reminders for both ``reminder`` and ``todo``) from *other* messages in
    the same chat, plus ``previewed`` actions from the current dry run.
    Anything this function cannot establish locally is not a match.
    """
    candidate = prior_from_action(conn, candidate_key, action)
    if candidate is None:
        return None
    # Both sources exclude the candidate's own trigger message.
    priors = [
        *_created_priors(
            conn,
            sink=candidate.sink,
            chat_id=candidate.chat_id,
            trigger_rowid=candidate.trigger_rowid,
        ),
        *(
            prior
            for prior in previewed
            if prior.sink == candidate.sink
            and prior.chat_id == candidate.chat_id
            and prior.trigger_rowid != candidate.trigger_rowid
        ),
    ]
    best: tuple[int, float, Restatement] | None = None
    for prior in priors:
        if candidate.references - prior.references and prior.references - candidate.references:
            # Each message names a reference code the other lacks: two items,
            # even when both also name a code they share (a store number).
            continue
        relation = _schedule_relation(prior, candidate)
        if relation == "unrelated":
            continue
        titles = _comparable_title(candidate), _comparable_title(prior)
        similarity = _title_similarity(*titles)
        verdict = _verdict(
            conn,
            prior,
            relation,
            similarity,
            distinct_words=_each_names_something_else(*titles),
        )
        if verdict is None:
            continue
        kind, detail = verdict
        short_key = prior.key[:12]
        reason = (
            f"duplicate of {short_key}"
            if kind == "duplicate"
            else f"possible duplicate of {short_key}: {detail}"
        )
        ranked = (1 if kind == "duplicate" else 0, similarity)
        if best is None or ranked > best[:2]:
            best = (*ranked, Restatement(kind=kind, reason=reason))
    return best[2] if best is not None else None
