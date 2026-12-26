"""Local, semantic, and hybrid iMessage search — CLI + library.

CLI usage:
    .venv/bin/saidwhen-search "what restaurant did Priya recommend"
    .venv/bin/saidwhen-search "dinner plans" --contact "Mom"
    .venv/bin/saidwhen-search "birthday" --after 2024-01-01 --before 2024-02-01
    .venv/bin/saidwhen-search --conversation "Mom" --limit 30
    .venv/bin/saidwhen-search --contacts
    .venv/bin/saidwhen-search "restaurant" --mode local

Library usage:
    from saidwhen.search import search_messages, get_conversation, list_contacts_page
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import math
import os
import re
import sqlite3
import sys
import threading
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast, get_args

from saidwhen import config
from saidwhen.integrations import openai_client
from saidwhen.store import contacts as _contacts
from saidwhen.store import db, message_types

if TYPE_CHECKING:
    from lancedb.table import Table


# Every mode a caller may name. A search runs as ``local``, ``semantic``, or
# ``hybrid``; ``auto`` and the two aliases map onto those three.
SearchMode = Literal["local", "fts", "semantic", "vector", "hybrid", "auto"]
SEMANTIC_MODES: frozenset[str] = frozenset({"semantic", "vector", "hybrid"})
_SEARCH_MODES: frozenset[str] = frozenset(get_args(SearchMode))
_MODE_ALIASES: dict[str, SearchMode] = {"fts": "local", "vector": "semantic"}


def resolve_search_mode(mode: SearchMode) -> SearchMode:
    """Return the mode a request runs in: ``auto`` is the owner's configured default."""
    return config.DEFAULT_SEARCH_MODE if mode == "auto" else mode


def canonical_mode(mode: SearchMode) -> SearchMode:
    """Fold the compatibility aliases: ``fts`` is ``local``, ``vector`` is ``semantic``."""
    return _MODE_ALIASES.get(mode, mode)


ThreadScope = Literal["direct", "groups", "all"]
# Public argument bounds, shared with the MCP input schema.
MAX_QUERY_LEN = 1_000
MAX_CONTACT_LEN = 320
MAX_DATE_LEN = 100
MAX_UNREPLIED_DAYS = 3_650
_MAX_SEARCH_FETCH = 101  # MCP requests one sentinel row beyond its max page of 100.
_MAX_CLI_LIMIT = 100  # The documented ``saidwhen-search --limit`` ceiling.
# Local search can page farther than semantic search, which stops at
# ``MAX_SEMANTIC_OFFSET``.
MAX_OFFSET = 100_000
# SQLite ROWIDs are signed 64-bit; Lance rows are validated to the same range.
MAX_CHAT_ID = 2**63 - 1
MAX_SEMANTIC_OFFSET = 1_000
_MAX_SEMANTIC_FETCH = 1_500
MAX_CONTACT_ALIASES = 8
_RRF_K = 60
_RRF_MAX_SCORE = 2 / (_RRF_K + 1)
_LANCE_QUERY_TIMEOUT = timedelta(seconds=30)
_LANCE_RESULT_COLUMNS = [
    "chunk_id",
    "chat_id",
    "start_date_unix",
    "end_date_unix",
    "text",
]
_MAX_RESULT_PARTICIPANTS_CHARS = 4_096
_MAX_RESULT_TEXT_CHARS = 16_000
# The largest chunk any ``IMSG_CHUNK_MAX_CHARS`` allows. Stored chunks keep the
# size they were built with, so the current setting cannot judge them.
_MAX_CHUNK_TEXT_CHARS = 1_000_000


def _relative_time(unix_ts: float) -> str:
    """Describe a timestamp relative to now, such as ``3h ago`` or ``in 2d``.

    A value no calendar can represent (NaN, or an out-of-range year left by an
    earlier version) returns :data:`config.INVALID_TIMESTAMP_TEXT`, as
    :func:`config.format_ts` does, so one bad row cannot fail a whole result
    page. Unlike ``format_ts``, this also accepts a missing date.
    """
    now = datetime.now(tz=UTC)
    try:
        dt = datetime.fromtimestamp(unix_ts, tz=UTC)
    except (OverflowError, OSError, ValueError, TypeError):
        return config.INVALID_TIMESTAMP_TEXT
    delta = now - dt

    seconds = delta.total_seconds()
    if seconds < -60:
        future = -seconds
        if future < 3600:
            return f"in {max(1, int(future / 60))}m"
        if future < 86400:
            return f"in {max(1, int(future / 3600))}h"
        return f"in {max(1, int(future / 86400))}d"
    if delta < timedelta(minutes=1):
        return "just now"
    if delta < timedelta(hours=1):
        m = int(delta.total_seconds() / 60)
        return f"{m}m ago"
    if delta < timedelta(days=1):
        h = int(delta.total_seconds() / 3600)
        return f"{h}h ago"
    if delta < timedelta(days=30):
        d = delta.days
        return f"{d}d ago"
    if delta < timedelta(days=365):
        months = delta.days // 30
        return f"{months}mo ago"
    years = delta.days // 365
    return f"{years}y ago"


def _clamped_int(value: object, *, name: str, minimum: int, maximum: int) -> int:
    """Validate a public integer argument without accepting bools or floats."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return max(minimum, min(value, maximum))


def _is_utf8_text(value: str) -> bool:
    """Return whether SQLite can bind ``value``.

    A command-line byte that is not valid UTF-8 reaches Python as a lone
    surrogate, which has no UTF-8 form.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _validate_contact_text(value: object, *, required: bool = True) -> str | None:
    """Validate one bounded identity value before opening private storage."""
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError("contact must be a non-empty string")
    if "\x00" in value or len(value) > MAX_CONTACT_LEN:
        raise ValueError("contact must be at most 320 characters without NUL bytes")
    if not _is_utf8_text(value):
        raise ValueError("contact must be valid UTF-8 text")
    return value


def _validate_scope(value: object) -> ThreadScope:
    """Validate a conversation scope before querying private storage."""
    if not isinstance(value, str) or value not in get_args(ThreadScope):
        raise ValueError("scope must be 'direct', 'groups', or 'all'")
    return cast(ThreadScope, value)


def _identity_limits(max_candidates: object, max_values: object) -> tuple[int, int]:
    """Validate the two caps of a contact-identity lookup before storage opens."""
    return (
        _contacts.bounded_limit(max_candidates, name="max_identity_candidates"),
        _contacts.bounded_limit(max_values, name="max_identity_values"),
    )


def _validate_chat_id(value: object) -> int | None:
    """Validate an optional chat selector: a positive 64-bit integer or None."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_CHAT_ID:
        raise ValueError(f"chat_id must be an integer from 1 to {MAX_CHAT_ID}")
    return value


def _resolve_participants(participants: str, names: Mapping[str, str]) -> str:
    """Replace raw handles with contact names; more than three are summarized.

    ``names`` comes from :func:`_build_name_cache`; an unmapped handle is
    shown as it is stored.
    """
    return db.join_participant_names(
        [names.get(handle, handle) for handle in db.split_handles(participants)]
    )


def _build_name_cache(mirror: sqlite3.Connection, participants: Iterable[str]) -> dict[str, str]:
    """Resolve every handle in the given ``participants`` strings with one lookup."""
    handles = {handle for value in participants for handle in db.split_handles(value)}
    return db.get_contact_names(mirror, sorted(handles))


def _result_score(r: dict[str, Any]) -> str:
    """0-1 relevance for a raw search hit, whatever retrieval path produced it.

    Hybrid results carry the reciprocal-rank-fusion ``_relevance_score`` that
    ``_search_hybrid`` computes, FTS results carry a non-negative BM25-style
    ``_score``, and vector results carry a cosine ``_distance``.
    """
    rel = r.get("_relevance_score")
    fts = r.get("_score")
    x = _safe_float(rel if rel is not None else fts if fts is not None else r.get("_distance"))
    if x is None:
        return ""
    if rel is not None:
        # The fusion uses K=60 (LanceDB's RRF default). A result ranked first by
        # both vector and text search therefore has the maximum 2/(K+1);
        # normalize that narrow raw range into a useful public 0..1 score.
        score = max(0.0, min(1.0, x / _RRF_MAX_SCORE))
        return f"{score:.3f}"
    if fts is not None:
        # BM25 magnitudes are query/corpus dependent. This monotonic saturating
        # transform preserves ordering while publishing a stable bounded type.
        score = max(0.0, x)
        return f"{score / (1.0 + score):.3f}"
    return f"{max(0.0, min(1.0, 1.0 - x / 2.0)):.3f}"


_lance_cache_lock = threading.Lock()
_lance_table_cache: Table | None = None
_lance_health_version: float | None = None
_lance_health_initialized = False


def _embedding_fingerprint_state(
    mirror: sqlite3.Connection,
) -> tuple[bool | None, float | None]:
    """Return (matches-current-config, version); missing/malformed is not a match."""
    row = mirror.execute(
        "SELECT value,updated_unix FROM integration_state WHERE key=?",
        (config.EMBEDDING_FINGERPRINT_KEY,),
    ).fetchone()
    if row is None:
        return None, None
    version = float(row["updated_unix"])
    try:
        value = json.loads(row["value"])
    except (TypeError, ValueError):
        return False, version
    return value == config.current_embedding_fingerprint(), version


def _oldest_vector_deletion_unix(mirror: sqlite3.Connection) -> float | None:
    """Oldest queued LanceDB vector deletion, or None when the queue is empty."""
    row = mirror.execute(
        "SELECT MIN(queued_unix) AS queued_unix FROM semantic_pending_deletions"
    ).fetchone()
    return None if row is None or row["queued_unix"] is None else float(row["queued_unix"])


def _semantic_index_health(
    mirror: sqlite3.Connection,
) -> tuple[bool, float | None]:
    """Return (blocked, version), including SQLite/Lance completeness state.

    Queued chunk rebuilds or vector deletions block semantic reads until they
    drain; the oldest queue time is the version so cached handles refresh.
    """
    try:
        queued = mirror.execute(
            "SELECT MIN(queued_unix) AS queued_unix FROM chunk_rebuild_queue"
        ).fetchone()
        if queued is not None and queued["queued_unix"] is not None:
            return True, float(queued["queued_unix"])
        deletion_queued = _oldest_vector_deletion_unix(mirror)
        if deletion_queued is not None:
            return True, deletion_queued
        row = mirror.execute(
            "SELECT value,updated_unix FROM integration_state WHERE key=?",
            (config.SEMANTIC_INDEX_HEALTH_KEY,),
        ).fetchone()
        pending = mirror.execute("SELECT 1 FROM chunks WHERE embedded=0 LIMIT 1").fetchone()
        embedded = mirror.execute("SELECT 1 FROM chunks WHERE embedded=1 LIMIT 1").fetchone()
        fingerprint_matches, fingerprint_version = _embedding_fingerprint_state(mirror)
        if row is None:
            return pending is not None or (
                embedded is not None and fingerprint_matches is not True
            ), fingerprint_version
        version = float(row["updated_unix"])
        if fingerprint_version is not None:
            version = max(version, fingerprint_version)
        value = json.loads(row["value"])
        if (
            not isinstance(value, dict)
            or value.get("status") != "ready"
            or pending is not None
            or (embedded is not None and fingerprint_matches is not True)
        ):
            return True, version
        return False, version
    except (AttributeError, KeyError, TypeError, ValueError, sqlite3.Error):
        return True, None


def _refresh_lance_cache_health(version: float | None) -> None:
    """Discard a table handle when destructive maintenance changed state."""
    global _lance_health_initialized, _lance_health_version
    global _lance_table_cache
    if _lance_health_initialized and version != _lance_health_version:
        _lance_table_cache = None
    _lance_health_version = version
    _lance_health_initialized = True


def _open_existing_lance_table() -> Table:
    """Open the semantic table without creating storage or changing modes."""
    if not config.LANCEDB_DIR.is_dir():
        raise FileNotFoundError("semantic index directory does not exist")
    import lancedb

    lance_db = lancedb.connect(str(config.LANCEDB_DIR))
    return lance_db.open_table("messages")


def _existing_lance_row_count() -> int | None:
    """Return the existing semantic row count, or None when unreadable/missing."""
    try:
        return int(_open_existing_lance_table().count_rows())
    except (ImportError, OSError, RuntimeError, ValueError):
        return None


def _get_lance_table() -> Table | None:
    global _lance_table_cache
    conn = db.get_conn()
    blocked, health_version = _semantic_index_health(conn)
    if blocked:
        print(
            "Warning: semantic index is incomplete or under maintenance",
            file=sys.stderr,
        )
        return None
    with _lance_cache_lock:
        _refresh_lance_cache_health(health_version)
        cached_table = _lance_table_cache
    try:
        table = cached_table if cached_table is not None else _open_existing_lance_table()
        actual_rows = int(table.count_rows())
        expected_rows = int(
            conn.execute("SELECT COUNT(*) FROM chunks WHERE embedded=1").fetchone()[0]
        )
        if actual_rows != expected_rows:
            with _lance_cache_lock:
                _lance_table_cache = None
            print(
                "Warning: semantic index row count does not match the authoritative mirror",
                file=sys.stderr,
            )
            return None
        fingerprint_matches, _ = _embedding_fingerprint_state(conn)
        if actual_rows > 0 and fingerprint_matches is not True:
            with _lance_cache_lock:
                _lance_table_cache = None
            print(
                "Warning: semantic index embedding configuration is missing or stale",
                file=sys.stderr,
            )
            return None
        with _lance_cache_lock:
            _lance_table_cache = table
        return table
    except (
        FileNotFoundError,
        ImportError,
        OSError,
        RuntimeError,
        sqlite3.Error,
        ValueError,
    ) as e:
        print(
            f"Warning: LanceDB unavailable ({type(e).__name__})",
            file=sys.stderr,
        )
        return None


def _get_query_embedding(text: str) -> list[float] | None:
    """Embed a query string; ``None`` (with a warning) when the provider fails."""
    if openai_client.get_openai_client() is None:
        return None
    try:
        return openai_client.embed_texts([text])[0]
    except RuntimeError as error:
        # The message is provider-payload-free by ``embed_texts``'s contract.
        print(f"Warning: {error}", file=sys.stderr)
        return None


# "past week" means "past 1 week"; "last week/month/year" (calendar periods)
# are matched before this pattern. Unnumbered plurals ("last weeks") and zero
# counts ("past 0 days") are rejected.
_RELATIVE_N_RE = re.compile(
    r"(?:past|last)\s+(?:([1-9]\d*)\s+(day|week|month|year)s?|(day|week|month|year))",
    re.IGNORECASE,
)


def _months_ago(now: datetime, n: int) -> datetime:
    """Subtract `n` calendar months, clamping day-of-month to month length."""
    import calendar

    if n < 0:
        raise ValueError("month count must be non-negative")
    total_months = now.year * 12 + (now.month - 1) - n
    new_year, zero_based_month = divmod(total_months, 12)
    if not 1 <= new_year <= 9999:
        raise ValueError("relative date is outside datetime's supported range")
    new_month = zero_based_month + 1
    last_day = calendar.monthrange(new_year, new_month)[1]
    return now.replace(year=new_year, month=new_month, day=min(now.day, last_day))


def _named_relative_date(low: str, now: datetime) -> float | None:
    """Start of the day named by today/yesterday/this|last week|month|year."""
    today = now.date()
    if low == "today":
        day = today
    elif low == "yesterday":
        day = today - timedelta(days=1)
    elif low == "this week":
        # Monday of this week (ISO).
        day = today - timedelta(days=now.weekday())
    elif low == "last week":
        # Monday of the previous calendar week.
        day = today - timedelta(days=now.weekday() + 7)
    elif low == "this month":
        day = today.replace(day=1)
    elif low == "last month":
        day = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    elif low == "this year":
        day = today.replace(month=1, day=1)
    elif low == "last year":
        day = today.replace(year=now.year - 1, month=1, day=1)
    else:
        return None
    return config.start_of_local_day(day).timestamp()


def _counted_relative_date(low: str, now: datetime) -> float | None:
    """Start of the day ``past|last N days|weeks|months|years`` ago."""
    m = _RELATIVE_N_RE.fullmatch(low)
    if not m:
        return None
    n = int(m.group(1) or 1)
    unit = (m.group(2) or m.group(3)).lower()
    try:
        if unit == "day":
            dt = now - timedelta(days=n)
        elif unit == "week":
            dt = now - timedelta(weeks=n)
        elif unit == "month":
            dt = _months_ago(now, n)
        else:  # year
            dt = _months_ago(now, n * 12)
    except (OverflowError, ValueError) as e:
        raise ValueError("Cannot parse date") from e
    return config.start_of_local_day(dt.date()).timestamp()


def _absolute_date(raw: str) -> float:
    """Parse YYYY-MM-DD or an ISO 8601 timestamp (optional Z / offset).

    Every spelling of a date without a time (``2026-03-08``, ``2026-3-8``,
    ``20260308``) names a day, so it resolves through
    :func:`config.start_of_local_day`. Only a value that states a time is
    held to that exact wall-clock instant.
    """
    # ISO 8601 with optional Z / offset (3.11+ accepts 'Z').
    try:
        parsed_iso: datetime | None = datetime.fromisoformat(raw)
    except ValueError:
        parsed_iso = None
    if parsed_iso is not None:
        try:
            if config.is_iso_calendar_date(raw):
                parsed_iso = config.start_of_local_day(parsed_iso.date())
            else:
                parsed_iso = config.localize_wall_time(parsed_iso)
            return parsed_iso.timestamp()
        except OverflowError as e:
            # An explicit offset can push year 1 or 9999 outside datetime's range.
            raise ValueError("Cannot parse date") from e
        except ValueError as e:
            raise ValueError(f"Cannot parse date ({e})") from e

    for fmt in (
        "%Y-%m-%d",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            parsed = config.parse_naive_datetime(raw, fmt)
        except ValueError:
            continue
        try:
            if fmt == "%Y-%m-%d":
                # Single-digit months and days, which ISO parsing refuses.
                return config.start_of_local_day(parsed.date()).timestamp()
            return config.localize_wall_time(parsed).timestamp()
        except OverflowError as e:
            raise ValueError("Cannot parse date") from e
        except ValueError as e:
            raise ValueError(f"Cannot parse date ({e})") from e
    raise ValueError("Cannot parse date")


def _parse_date(s: str) -> float:
    """Parse a date string to Unix timestamp.

    Absolute: YYYY-MM-DD, ISO 8601 (with optional 'Z' or ±HH:MM offset).
    Relative: 'today', 'yesterday', 'this|last week|month|year',
    'past|last N days|weeks|months|years'.
    """
    if not isinstance(s, str) or not s.strip() or len(s) > MAX_DATE_LEN or "\x00" in s:
        raise ValueError("Cannot parse date: date must be 1-100 characters without NUL bytes")
    now = datetime.now(tz=config.TZ)
    low = s.strip().lower()
    for relative in (_named_relative_date, _counted_relative_date):
        timestamp = relative(low, now)
        if timestamp is not None:
            return timestamp
    return _absolute_date(s.strip())


class DateBoundError(ValueError):
    """One named date bound (``after`` or ``before``) could not be parsed."""

    def __init__(self, bound: str, detail: ValueError) -> None:
        super().__init__(f"{bound}: {detail}")
        self.bound = bound


class InvertedDateRangeError(ValueError):
    """``after`` is not earlier than ``before``."""


def _parse_date_bounds(
    after: str | None,
    before: str | None,
) -> tuple[float | None, float | None]:
    """Parse one half-open date range and reject an inverted window."""
    parsed: list[float | None] = []
    for bound, value in (("after", after), ("before", before)):
        try:
            parsed.append(_parse_date(value) if value else None)
        except ValueError as error:
            raise DateBoundError(bound, error) from error
    after_ts, before_ts = parsed
    if after_ts is not None and before_ts is not None and after_ts >= before_ts:
        raise InvertedDateRangeError("after must be earlier than before")
    return after_ts, before_ts


def _safe_float(value: float | None) -> float | None:
    """Coerce to a finite float, rejecting NaN/Infinity.

    Values that can't be represented as a finite float are dropped — the
    filter clause is simply omitted rather than passing a malformed literal
    to LanceDB's SQL parser.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return f


def _build_lance_filter(
    after: float | None = None,
    before: float | None = None,
    chat_ids: list[int] | None = None,
) -> str | None:
    """Build a LanceDB SQL filter string.

    Only finite float date values are included; NaN/Infinity are silently
    dropped. Contact filters are translated to numeric chat IDs by SQLite,
    avoiding both SQL injection and lossy post-retrieval over-fetching.
    """
    clauses = []
    after_f = _safe_float(after)
    before_f = _safe_float(before)
    if after_f is not None:
        # Scores are computed over whole chunk documents. Requiring full
        # containment prevents out-of-window messages in a boundary chunk from
        # producing a high score for unrelated in-window text.
        clauses.append(f"start_date_unix >= {after_f!r}")
    if before_f is not None:
        clauses.append(f"end_date_unix < {before_f!r}")
    if chat_ids is not None:
        safe_chat_ids = sorted({int(chat_id) for chat_id in chat_ids})
        clauses.append(
            "chat_id IN (" + ",".join(f"'{chat_id}'" for chat_id in safe_chat_ids) + ")"
            if safe_chat_ids
            else "1 = 0"
        )
    return " AND ".join(clauses) if clauses else None


def _contact_error_code(status: str) -> str:
    """Public error code for a non-unique ``resolve_identity`` status."""
    return "ambiguous_contact" if status == "ambiguous" else "unknown_contact"


def _sender_label(is_from_me: object, handle: str | None, names: dict[str, str]) -> str:
    """Display sender: "Me", the contact name, the raw handle, or "Unknown"."""
    if is_from_me:
        return "Me"
    return names.get(handle, handle) if handle else "Unknown"


def _date_window(
    column: str,
    after_ts: float | None,
    before_ts: float | None,
) -> tuple[list[str], list[float]]:
    """Clauses and parameters for an inclusive-start, exclusive-end date window."""
    clauses: list[str] = []
    params: list[float] = []
    if after_ts is not None:
        clauses.append(f"{column} >= ?")
        params.append(after_ts)
    if before_ts is not None:
        clauses.append(f"{column} < ?")
        params.append(before_ts)
    return clauses, params


def _text_columns(alias: str = "") -> str:
    """Select a bounded ``text`` and its ``text_truncated`` flag from ``messages``."""
    column = f"{alias}.text" if alias else "text"
    return (
        f"substr({column},1,{_MAX_RESULT_TEXT_CHARS}) AS text,"
        f"LENGTH(COALESCE({column},''))>{_MAX_RESULT_TEXT_CHARS} AS text_truncated"
    )


def _matched_contact(identity: dict[str, Any]) -> dict[str, Any]:
    """Return the one resolved person together with how the query matched them."""
    return {
        **identity["candidates"][0],
        "match": identity["match"],
        "former_name": identity["former_name"],
    }


def _resolve_contact_filter(
    mirror: sqlite3.Connection,
    contact: str | None,
) -> tuple[list[str] | None, str | None, dict[str, Any] | None]:
    """Resolve an optional contact filter to ``(handles, error_code, matched)``.

    Handles are None when no contact was given (so callers can skip contact
    filtering entirely). A contact that does not resolve to one person,
    blank text included, yields an empty list plus ``"unknown_contact"`` or
    ``"ambiguous_contact"``; otherwise the error code is None and the
    handles are non-empty. ``matched`` is the resolved person
    (``_matched_contact``) when there is one.
    """
    if contact is None:
        return None, None, None
    identity, handles = _contacts.resolve_unique_addresses(
        mirror, contact, max_candidates=2, max_values=1
    )
    if handles is None:
        return [], _contact_error_code(identity["status"]), None
    if not handles:
        # A contact refresh between the two reads can leave the person without
        # an address. An empty handle list must never reach a query, where it
        # would mean "no contact filter".
        return [], "unknown_contact", None
    return handles, None, _matched_contact(identity)


def _fts_phrase(text: str) -> str:
    """Quote arbitrary text as one literal FTS5 phrase."""
    return '"' + text.replace('"', '""') + '"'


# Words dropped from the any-keyword fallback. The tokenizer has no stopword
# list, so question-shaped queries would otherwise require every filler word.
_FALLBACK_STOPWORDS = frozenset(
    """
    a about after all also am an and any are as at be been before being but by
    can could did do does don done for from had has have he her hers him his how
    i if in into is it its just me message messages mine my no not of on or our
    s said say says she should so some t talk talked tell text texted texts that
    the their them then there these they this those to told us was we were what
    when where which who whom whose why will with would you your yours
    """.split()  # noqa: SIM905 - compact word list
)
_FALLBACK_MAX_TERMS = 12
_FALLBACK_PREFIX_MIN_CHARS = 4
_FTS_TOKEN_RE = re.compile(r"[^\W_]+")
# FTS5 reads these uppercase words as operators wherever they stand alone, so
# ``dinner*NOT friday`` excludes just as ``dinner NOT friday`` does.
_FTS_OPERATOR = r"\b(?:AND|OR|NOT)\b"
_FTS_NEAR_GROUP = r"\bNEAR\s*\("
_FTS_PHRASE = r'"(?:[^"]|"")*"'
_FTS_LEXER_RE = re.compile(
    rf"(?P<phrase>{_FTS_PHRASE}(?:\s*\*)?)"
    rf"|(?P<open>{_FTS_NEAR_GROUP}|\()"
    r"|(?P<close>\))"
    rf"|(?P<operator>{_FTS_OPERATOR})"
    rf'|(?P<word>(?:(?!{_FTS_OPERATOR}|{_FTS_NEAR_GROUP})[^\s()"])+)'
)
# From the first to the last character the tokenizer would index.
_FTS_SEARCHABLE_RE = re.compile(r"[^\W_](?:.*[^\W_])?", re.DOTALL)
# Quoting these would exclude less than the caller asked for: a proximity group
# (including FTS3/4 ``NEAR/N``), an FTS5 ``+`` phrase concatenation, or the
# column of a ``name:word`` filter.
_FTS_SPECIAL_SYNTAX_RE = re.compile(
    rf"{_FTS_NEAR_GROUP}|\bNEAR\s*/|[^\W\d_]\w*[\s}}]*:|(?<=\S)\s*\+\s*(?=\S)|^\s*\+|\+\s*$"
)
# Deeper nesting would overflow the FTS5 parser's own stack.
_MAX_QUERY_NESTING = 20


class _RetryQuery(NamedTuple):
    """A query read for a retry: what must match, what must not, and its words."""

    required: str | None
    excluded: list[str]
    words: list[str]


class _OperandGroup:
    """The operands of one parenthesised group, or of the whole query."""

    def __init__(self, *, excluded: bool) -> None:
        self.alternatives: list[list[str]] = [[]]
        self.excluded = excluded
        self.negate_next = False

    def expression(self) -> str | None:
        """Render the group with an explicit AND between operands."""
        alternatives = [operands for operands in self.alternatives if operands]
        if not alternatives:
            return None
        if len(alternatives) == 1 and len(alternatives[0]) == 1:
            return alternatives[0][0]
        rendered = [" AND ".join(operands) for operands in alternatives]
        if len(rendered) > 1:
            rendered = [
                f"({text})" if len(operands) > 1 else text
                for text, operands in zip(rendered, alternatives, strict=True)
            ]
        return f"({' OR '.join(rendered)})"


def _quoted_operand(kind: str, text: str) -> str | None:
    """Quote one phrase or word, keeping a trailing ``*``; None if nothing is searchable."""
    searchable = _FTS_SEARCHABLE_RE.search(text)
    if searchable is None:
        return None
    if kind == "phrase":
        return text[: text.rindex('"') + 1] + ("*" if text.endswith("*") else "")
    prefix = "*" if text.startswith("*", searchable.end()) else ""
    return _fts_phrase(searchable.group()) + prefix


def _read_retry_query(query: str) -> _RetryQuery | None:
    """Read a query leniently: quote every operand, forgive stray punctuation.

    Whatever ``NOT`` excludes is excluded from the whole retry, and is only
    ever widened: an exclusion inside an excluded group is dropped. Returns
    None when it is unclear what ``NOT`` covers, because a retry could then
    return exactly what the caller ruled out.
    """
    tokens = [(str(match.lastgroup), match.group()) for match in _FTS_LEXER_RE.finditer(query)]
    depth = 0
    balanced = True
    for kind, _ in tokens:
        depth += (kind == "open") - (kind == "close")
        balanced = balanced and 0 <= depth <= _MAX_QUERY_NESTING
    balanced = balanced and depth == 0
    if query.count('"') % 2 and re.search(r"\bNOT\b", query):
        return None
    if ("operator", "NOT") in tokens and (
        not balanced or _FTS_SPECIAL_SYNTAX_RE.search(re.sub(_FTS_PHRASE, "phrase", query))
    ):
        return None
    if not balanced:
        tokens = [token for token in tokens if token[0] not in {"open", "close"}]

    groups = [_OperandGroup(excluded=False)]
    excluded: list[str] = []
    words: list[str] = []
    for kind, text in tokens:
        group = groups[-1]
        if kind == "operator":
            if text == "OR":
                group.alternatives.append([])
            elif text == "NOT":
                group.negate_next = True
            continue
        if kind == "open":
            groups.append(_OperandGroup(excluded=group.excluded or group.negate_next))
            continue
        if kind == "close":
            if group.negate_next:
                return None
            operand = groups.pop().expression()
            group = groups[-1]
        else:
            operand = _quoted_operand(kind, text)
        if group.negate_next:
            if operand is None:
                return None
            group.negate_next = False
            if not group.excluded:
                excluded.append(operand)
        elif operand is not None:
            group.alternatives[-1].append(operand)
            if kind != "close" and not group.excluded:
                words.extend(_FTS_TOKEN_RE.findall(text))
    if groups[0].negate_next:
        return None
    return _RetryQuery(groups[0].expression(), excluded, words)


def _excluding(expression: str, excluded: list[str]) -> str:
    return expression + "".join(f" NOT {operand}" for operand in excluded)


def _all_terms_expression(query: str) -> str | None:
    """Rewrite a query FTS5 refused so that every operand is still required.

    Quoted phrases, operators, parentheses, and a trailing ``*`` keep their
    meaning. Returns None when nothing may be searched for.
    """
    parts = _read_retry_query(query)
    if parts is None:
        return None
    if parts.required is not None:
        return _excluding(parts.required, parts.excluded)
    # Searching for the whole phrase only helps when no operand was left: any
    # text that holds the phrase also holds every operand.
    return None if parts.excluded else _fts_phrase(query)


def _any_terms_expression(query: str) -> str | None:
    """Build an OR-of-keywords FTS5 expression, or None if no keyword remains.

    Terms are quoted so they can never act as FTS operators. Longer terms use
    prefix matching because the tokenizer does not stem ("restaurant" should
    still find "restaurants"). Whatever the query excluded with ``NOT`` stays
    excluded, so the fallback never returns exactly what the caller ruled out.
    """
    parts = _read_retry_query(query)
    if parts is None:
        return None
    # Folded only to compare: the index folds case its own way, and the
    # casefold of "Straße" or "İstanbul" is a different word to it.
    terms: dict[str, str] = {}
    for word in parts.words:
        folded = word.casefold()
        if folded not in _FALLBACK_STOPWORDS:
            terms.setdefault(folded, word)
        if len(terms) == _FALLBACK_MAX_TERMS:
            break
    if not terms:
        return None
    expression = " OR ".join(
        _fts_phrase(term) + ("*" if len(term) >= _FALLBACK_PREFIX_MIN_CHARS else "")
        for term in terms.values()
    )
    return _excluding(f"({expression})", parts.excluded) if parts.excluded else expression


def _search_sqlite_fts(
    mirror: sqlite3.Connection,
    query: str,
    handles: list[str] | None,
    after_ts: float | None,
    before_ts: float | None,
    limit: int,
    offset: int,
) -> list[dict[str, Any]]:
    """Search the authoritative SQLite mirror without network/API access.

    The query first runs as written (implicit AND, FTS5 syntax allowed). If
    FTS5 refuses its syntax, a rewritten form that still requires every
    operand runs instead. When that expression matches nothing at all, the
    query is retried as an OR of its non-filler keywords. The choice depends
    only on the query and on whether an expression has any match, never on
    ``offset``, so every page of one query uses the same strategy and result
    ordering.

    A reaction quotes the message it answers, so it is listed after every real
    message rather than dropped: it can be the only copy of a message that is
    no longer archived.
    """
    window_clauses, window_params = _date_window("m.date_unix", after_ts, before_ts)
    where = ["m.text IS NOT NULL", "m.text != ''", *window_clauses]
    filter_params: list[Any] = [*window_params]
    if handles:
        handles_sql, handle_params = db.sql_in_list(handles)
        sender_sql, sender_params = db.sql_in_list(handles)
        where.append(
            "(EXISTS (SELECT 1 FROM chat_participants cp "
            f"WHERE cp.chat_id=m.chat_id AND cp.handle IN {handles_sql}) "
            f"OR m.sender_handle IN {sender_sql})"
        )
        filter_params.extend([*handle_params, *sender_params])
    match_where = " AND ".join(["messages_fts MATCH ?", *where])
    sql = f"""
        SELECT m.rowid, m.chat_id, m.date_unix, m.is_from_me,
               substr(m.sender_handle,1,512) AS sender_handle,
               {_text_columns("m")},
               substr(COALESCE(c.participants, ''),1,{_MAX_RESULT_PARTICIPANTS_CHARS})
                   AS participants,
               substr(COALESCE(c.display_name, ''),1,1024) AS group_name,
               CASE WHEN {message_types.tapback_sql("m")} THEN 1 ELSE 0 END AS is_reaction,
               bm25(messages_fts) AS rank
        FROM messages_fts
        JOIN messages m ON m.rowid=messages_fts.rowid
        LEFT JOIN chats c ON c.chat_id=m.chat_id
        WHERE {match_where}
        ORDER BY is_reaction, rank, m.date_unix DESC, m.rowid DESC
        LIMIT ? OFFSET ?
    """

    def run(expression: str) -> list[sqlite3.Row]:
        return mirror.execute(sql, [expression, *filter_params, limit, offset]).fetchall()

    def has_any_match(expression: str) -> bool:
        return (
            mirror.execute(
                "SELECT 1 FROM messages_fts JOIN messages m ON m.rowid=messages_fts.rowid "
                f"WHERE {match_where} LIMIT 1",
                [expression, *filter_params],
            ).fetchone()
            is not None
        )

    expression: str | None = query
    strategy = "exact"
    try:
        rows = run(query)
    except sqlite3.OperationalError as error:
        if not db.is_fts_query_error(error):
            raise
        # Natural-language punctuation may not be valid FTS syntax.
        expression = _all_terms_expression(query)
        strategy = "all_terms"
        rows = [] if expression is None else run(expression)
    if not rows and (offset == 0 or expression is None or not has_any_match(expression)):
        fallback = _any_terms_expression(query)
        if fallback is not None:
            rows = run(fallback)
            strategy = "any_terms"
    name_cache = _build_name_cache(mirror, (r["participants"] for r in rows))
    sender_handles = {r["sender_handle"] for r in rows if r["sender_handle"]} - name_cache.keys()
    if sender_handles:
        name_cache.update(db.get_contact_names(mirror, sorted(sender_handles)))
    out: list[dict[str, Any]] = []
    for row in rows:
        group_name = row["group_name"] or ""
        timestamp = config.format_ts(row["date_unix"])
        out.append(
            {
                "chunk_id": f"msg_{row['rowid']}",
                "message_id": row["rowid"],
                "chat_id": row["chat_id"],
                "participants": group_name
                or _resolve_participants(row["participants"], name_cache),
                "group_name": group_name,
                "sender": _sender_label(row["is_from_me"], row["sender_handle"], name_cache),
                "is_reaction": bool(row["is_reaction"]),
                "start_date": timestamp,
                "end_date": timestamp,
                "relative_time": _relative_time(row["date_unix"]),
                "score": "",
                "text": row["text"],
                "text_truncated": bool(row["text_truncated"]),
                "effective_mode": "local",
                "query_strategy": strategy,
                "external_api_used": False,
            }
        )
    return out


def _search_vector(
    table: Table,
    vec: list[float],
    lance_filter: str | None,
    fetch_limit: int,
) -> list[dict[str, Any]]:
    # ``metric`` is a legacy alias; ``distance_type`` is the canonical API.
    q = (
        table.search(vec)
        .distance_type("cosine")
        .select([*_LANCE_RESULT_COLUMNS, "_distance"])
        .limit(fetch_limit)
    )
    if lance_filter:
        q = q.where(lance_filter)
    rows: list[dict[Any, Any]] = q.to_list(timeout=_LANCE_QUERY_TIMEOUT)
    return rows


def _search_hybrid(
    table: Table,
    query: str,
    vec: list[float],
    lance_filter: str | None,
    fetch_limit: int,
) -> list[dict[str, Any]]:
    """Run the explicitly selected hybrid path: vector plus text, rank-fused.

    LanceDB's own hybrid query hands one column list to both of its
    sub-queries, so it cannot name ``_distance`` (vector only) and ``_score``
    (text only) and instead leans on their deprecated automatic projection.
    Running the two searches here lets each select its score column
    explicitly. The fusion is the same reciprocal-rank fusion (K=60) LanceDB
    applies by default: each list contributes ``1 / (K + rank)``, a chunk in
    both lists keeps its vector row, ties keep first-seen order, and the
    fused list is cut to ``fetch_limit``.
    """
    # The same metric as ``_search_vector``, so both modes rank vectors alike.
    vector_query = (
        table.search(vec).distance_type("cosine").select([*_LANCE_RESULT_COLUMNS, "_distance"])
    )
    text_query = table.search(query, query_type="fts").select([*_LANCE_RESULT_COLUMNS, "_score"])
    scores: dict[str, float] = {}
    first_seen: dict[str, dict[Any, Any]] = {}
    for ranked_query in (vector_query, text_query):
        bounded = ranked_query.limit(fetch_limit)
        if lance_filter:
            bounded = bounded.where(lance_filter)
        try:
            ranking: list[dict[Any, Any]] = bounded.to_list(timeout=_LANCE_QUERY_TIMEOUT)
        except (ValueError, RuntimeError) as err:
            # Older LanceDB FTS indexes built without ``with_position=True``
            # reject double-quoted phrase queries; fall back to unquoted terms
            # rather than discarding valid vector results.
            if ranked_query is text_query and "position is not found" in str(err).casefold():
                unquoted = " ".join(query.replace('"', " ").split())
                if not unquoted:
                    ranking = []
                else:
                    fallback_q = (
                        table.search(unquoted, query_type="fts")
                        .select([*_LANCE_RESULT_COLUMNS, "_score"])
                        .limit(fetch_limit)
                    )
                    if lance_filter:
                        fallback_q = fallback_q.where(lance_filter)
                    ranking = fallback_q.to_list(timeout=_LANCE_QUERY_TIMEOUT)
            else:
                raise
        for rank, row in enumerate(ranking, start=1):
            chunk_id = row.get("chunk_id") if isinstance(row, dict) else None
            if not isinstance(chunk_id, str):
                raise ValueError("hybrid search returned an invalid row")
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (_RRF_K + rank)
            first_seen.setdefault(chunk_id, row)
    # sorted() is stable, so equal scores keep vector-then-text arrival order.
    fused = sorted(first_seen, key=lambda chunk_id: -scores[chunk_id])[:fetch_limit]
    return [
        {
            **{column: first_seen[chunk_id].get(column) for column in _LANCE_RESULT_COLUMNS},
            "_relevance_score": scores[chunk_id],
        }
        for chunk_id in fused
    ]


class _SearchBackendError(RuntimeError):
    """Expected retrieval failure suitable for a structured API error.

    ``query_sent`` is true when the query text had already been handed to the
    embedding provider, which the caller must still disclose.
    """

    def __init__(self, message: str, *, query_sent: bool = False) -> None:
        super().__init__(message)
        self.query_sent = query_sent


class SearchResults(list[dict[str, Any]]):
    """Search hits, or one error row, plus the facts about the whole request.

    ``effective_mode`` is the mode that answered: ``local``, ``semantic``, or
    ``hybrid``. ``external_api_used`` is true once the query text was handed
    to the embedding provider, which an empty hit list, an error row, or a
    local answer after a fallback cannot show by itself. ``contact`` is the
    person a ``contact`` filter resolved to, with how it matched.
    ``fell_back`` marks a local answer given because the configured default
    mode was unavailable. The defaults describe a local answer.
    """

    __slots__ = ("contact", "effective_mode", "external_api_used", "fell_back")

    def __init__(
        self,
        hits: Iterable[dict[str, Any]] = (),
        *,
        effective_mode: SearchMode = "local",
        external_api_used: bool = False,
        contact: dict[str, Any] | None = None,
        fell_back: bool = False,
    ) -> None:
        super().__init__(hits)
        self.effective_mode = effective_mode
        self.external_api_used = external_api_used
        self.contact = contact
        self.fell_back = fell_back


def _search_error(
    message: str,
    code: str | None = None,
    *,
    external_api_used: bool = False,
) -> SearchResults:
    """One error row; it carries a ``code`` when the caller can act on the kind."""
    row = {"error": message} if code is None else {"error": message, "code": code}
    return SearchResults([row], external_api_used=external_api_used)


def _validate_lance_results(results: object) -> list[dict[str, Any]]:
    """Fail closed on malformed/corrupt semantic rows before formatting."""
    if not isinstance(results, list) or len(results) > _MAX_SEMANTIC_FETCH:
        raise _SearchBackendError("Semantic index returned an invalid result set; rebuild it.")
    validated: list[dict[str, Any]] = []
    for raw in results:
        if not isinstance(raw, dict):
            raise _SearchBackendError("Semantic index returned an invalid row; rebuild it.")
        chunk_id = raw.get("chunk_id")
        chat_id = raw.get("chat_id")
        chat_id_has_valid_type = not isinstance(chat_id, bool) and isinstance(chat_id, (str, int))
        chat_id_text = str(chat_id) if chat_id_has_valid_type else ""
        text = raw.get("text")
        start = _safe_float(raw.get("start_date_unix"))
        end = _safe_float(raw.get("end_date_unix"))
        if (
            not isinstance(chunk_id, str)
            or not chunk_id
            or len(chunk_id.encode("utf-8")) > 512
            or not chat_id_has_valid_type
            or len(chat_id_text) > 19
            or not chat_id_text.isdigit()
            or int(chat_id_text) <= 0
            or not isinstance(text, str)
            or len(text) > _MAX_CHUNK_TEXT_CHARS
            or start is None
            or end is None
            or start > end
        ):
            raise _SearchBackendError("Semantic index returned an invalid row; rebuild it.")
        for score_name in ("_distance", "_relevance_score", "_score"):
            score = raw.get(score_name)
            if score is not None and _safe_float(score) is None:
                raise _SearchBackendError("Semantic index returned an invalid score; rebuild it.")
        normalized = dict(raw)
        normalized["chat_id"] = str(int(chat_id_text))
        normalized["start_date_unix"] = start
        normalized["end_date_unix"] = end
        validated.append(normalized)
    return validated


def _retrieve_lance_results(
    table: Table,
    query: str,
    mode: SearchMode,
    lance_filter: str | None,
    fetch_limit: int,
) -> list[dict[str, Any]]:
    """Embed the query remotely, then run the vector or hybrid retrieval path."""
    hybrid = mode == "hybrid"
    label = "hybrid" if hybrid else "vector"
    # Without a key nothing is sent. With one, even a request that fails has
    # handed the query text to the provider.
    query_sent = openai_client.get_openai_client() is not None
    vector = _get_query_embedding(query)
    if vector is None:
        cause = (
            "failed because the embedding request failed; retry or use mode='local'."
            if query_sent
            else "requires OPENAI_API_KEY; use mode='local'."
        )
        raise _SearchBackendError(
            f"{label.capitalize()} search {cause}",
            query_sent=query_sent,
        )
    try:
        if hybrid:
            return _search_hybrid(table, query, vector, lance_filter, fetch_limit)
        return _search_vector(table, vector, lance_filter, fetch_limit)
    except (
        ArithmeticError,
        ImportError,
        LookupError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ) as e:
        # Wide, because LanceDB passes on Arrow errors of all these kinds and
        # any that escaped would hide that the query was already sent.
        print(f"Warning: {label} search failed ({type(e).__name__})", file=sys.stderr)
        raise _SearchBackendError(
            f"{label.capitalize()} search failed; retry with mode='local'.",
            query_sent=True,
        ) from e


def _dedupe_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate Lance hits after authoritative chat-id filtering."""
    seen_ids: set[str] = set()
    output: list[dict[str, Any]] = []
    for result in results:
        chunk_id = str(result.get("chunk_id") or "")
        if chunk_id and chunk_id in seen_ids:
            continue
        if chunk_id:
            seen_ids.add(chunk_id)
        output.append(result)
    return output


def _lance_chat_id(value: object) -> int | None:
    """Numeric chat id of a Lance row (validated rows carry a digit string)."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        chat_id = int(value)
    except ValueError:
        return None
    return chat_id if 1 <= chat_id <= MAX_CHAT_ID else None


def _within_window(
    result: dict[str, Any],
    after_ts: float | None,
    before_ts: float | None,
) -> bool:
    """Refuse a semantic row that is not fully inside the requested window.

    ``_build_lance_filter`` already requires full containment, so this only
    matters if a row slips past that filter; failing closed keeps
    out-of-window text from ever reaching the caller.
    """
    if after_ts is not None:
        start_ts = _safe_float(result.get("start_date_unix"))
        if start_ts is None or start_ts < after_ts:
            return False
    if before_ts is not None:
        end_ts = _safe_float(result.get("end_date_unix"))
        if end_ts is None or end_ts >= before_ts:
            return False
    return True


def _format_lance_results(
    mirror: sqlite3.Connection,
    results: list[dict[str, Any]],
    *,
    offset: int,
    limit: int,
    effective_mode: str,
    external_api_used: bool,
    after_ts: float | None = None,
    before_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Render Lance rows with batched chat/contact lookups.

    Rows outside the window are dropped before the page is cut, so a row
    that slipped past the store's own filter never shortens a page or shifts
    the offsets of the pages after it.
    """
    in_window = [result for result in results if _within_window(result, after_ts, before_ts)]
    top_results = in_window[offset : offset + limit]
    raw_chat_ids = {
        result.get("chat_id") for result in top_results if result.get("chat_id") not in (None, "")
    }
    chat_ids = sorted(raw_chat_ids, key=str)
    chat_names: dict[str, str] = {}
    chat_participants: dict[str, str] = {}
    if chat_ids:
        placeholders = db.sql_placeholders(chat_ids)
        for row in mirror.execute(
            f"SELECT chat_id,substr(display_name,1,1024) AS display_name,"
            f"substr(participants,1,{_MAX_RESULT_PARTICIPANTS_CHARS}) AS participants "
            f"FROM chats WHERE chat_id IN ({placeholders})",
            chat_ids,
        ):
            chat_names[str(row["chat_id"])] = row["display_name"] or ""
            chat_participants[str(row["chat_id"])] = row["participants"] or ""

    name_cache = _build_name_cache(mirror, chat_participants.values())
    formatted: list[dict[str, Any]] = []
    for result in top_results:
        display_chat_id = result.get("chat_id")
        participants_raw = chat_participants.get(str(display_chat_id), "")
        group_name = chat_names.get(str(display_chat_id), "") if display_chat_id else ""
        raw_text = str(result.get("text") or "")
        text_truncated = (
            bool(result.get("text_truncated")) or len(raw_text) > _MAX_RESULT_TEXT_CHARS
        )
        text = raw_text[:_MAX_RESULT_TEXT_CHARS]
        start_date_unix = result.get("start_date_unix", 0)
        end_date_unix = result.get("end_date_unix", 0)
        formatted.append(
            {
                "chunk_id": result.get("chunk_id", ""),
                "chat_id": _lance_chat_id(display_chat_id),
                "participants": group_name or _resolve_participants(participants_raw, name_cache),
                "group_name": group_name,
                "start_date": config.format_ts(start_date_unix),
                "end_date": config.format_ts(end_date_unix),
                "relative_time": _relative_time(start_date_unix),
                "score": _result_score(result),
                "text": text,
                "text_truncated": text_truncated,
                "effective_mode": effective_mode,
                "external_api_used": external_api_used,
            }
        )
    return formatted


def search_messages(
    query: str,
    contact: str | None = None,
    limit: int = 10,
    offset: int = 0,
    mode: SearchMode = "auto",
    after: str | None = None,
    before: str | None = None,
) -> SearchResults:
    """Search iMessage history.

    Args:
        query: Search query text.
        contact: Filter by contact name or handle.
        limit: Max results to return.
        offset: Zero-based result offset. Local modes accept up to 100,000;
            semantic/vector/hybrid modes accept up to 1,000.
        mode: ``"auto"`` (default: ``config.DEFAULT_SEARCH_MODE``, which is
            local unless the owner chose otherwise), ``"local"``
            (SQLite-only), ``"semantic"`` (remote query embedding plus vector
            search), or ``"hybrid"`` (remote query embedding plus vector/FTS
            fusion). Compatibility aliases are ``"fts"`` for local and
            ``"vector"`` for semantic. When the configured default is a
            semantic mode that is unavailable, the first page (``offset``
            0) of an ``"auto"`` search is answered locally and marked
            ``fell_back``; a later page, like a named mode, gets the
            ``semantic_unavailable`` error instead, because local ranking
            cannot continue a semantic page.
        after: Inclusive start-date filter (YYYY-MM-DD or relative like
            "last week").
        before: Exclusive end-date filter (YYYY-MM-DD or relative like
            "today").
            Semantic modes omit chunks that straddle either date boundary so
            out-of-window text cannot influence relevance; use local mode for
            exact message-level boundary matching.

    Returns:
        A ``SearchResults`` list of result dicts with keys: chunk_id,
        participants, group_name, start_date, end_date, relative_time, score,
        text, effective_mode, external_api_used, and optional truncation
        metadata; local hits add message_id, sender, is_reaction, and
        query_strategy. Or one ``{"error": ...}`` row, with a ``code`` when
        the caller can act on the kind of failure. Its attributes describe the
        request whatever the list holds: the mode that answered, whether the
        query text was sent to the embedding provider, and the matched contact.

    """
    if not isinstance(query, str) or not query.strip():
        return _search_error("Search query must be a non-empty string")
    if len(query) > MAX_QUERY_LEN or "\x00" in query:
        return _search_error("Search query must be 1-1000 characters without NUL bytes")
    if not _is_utf8_text(query):
        return _search_error("Search query must be valid UTF-8 text")
    if not isinstance(mode, str) or mode not in _SEARCH_MODES:
        return _search_error("Unsupported search mode")
    try:
        limit = _clamped_int(limit, name="limit", minimum=1, maximum=_MAX_SEARCH_FETCH)
        offset = _clamped_int(offset, name="offset", minimum=0, maximum=MAX_OFFSET)
        _validate_contact_text(contact, required=False)
        after_ts, before_ts = _parse_date_bounds(after, before)
    except ValueError as error:
        return _search_error(str(error))

    mirror = db.get_conn()
    contact_handles, contact_error, matched = _resolve_contact_filter(mirror, contact)
    if contact_error:
        return _search_error("No matching contact found", contact_error)

    run_mode = canonical_mode(resolve_search_mode(mode))
    query_sent = False
    if run_mode != "local":
        results = _search_semantic(
            mirror,
            query=query,
            mode=run_mode,
            contact_handles=contact_handles,
            matched=matched,
            limit=limit,
            offset=offset,
            after_ts=after_ts,
            before_ts=before_ts,
        )
        unavailable = bool(results) and results[0].get("code") == "semantic_unavailable"
        # The owner's default must not turn a busy index into a failed search.
        # Only a first page may change mode: local ranking is unrelated to
        # semantic ranking, so a later page would continue with other hits.
        if not (unavailable and mode == "auto" and offset == 0):
            return results
        query_sent = results.external_api_used
    try:
        hits = _search_sqlite_fts(
            mirror, query, contact_handles, after_ts, before_ts, limit, offset
        )
    except sqlite3.Error as e:
        print(
            f"Warning: local FTS search failed ({type(e).__name__})",
            file=sys.stderr,
        )
        return _search_error("Local FTS search failed", external_api_used=query_sent)
    if query_sent:
        # Each hit repeats the request's disclosure, and the semantic attempt
        # that failed had already sent the query.
        for hit in hits:
            hit["external_api_used"] = True
    return SearchResults(
        hits,
        effective_mode="local",
        external_api_used=query_sent,
        contact=matched,
        fell_back=run_mode != "local",
    )


def _search_semantic(
    mirror: sqlite3.Connection,
    *,
    query: str,
    mode: SearchMode,
    contact_handles: list[str] | None,
    matched: dict[str, Any] | None,
    limit: int,
    offset: int,
    after_ts: float | None,
    before_ts: float | None,
) -> SearchResults:
    """Run one validated semantic or hybrid search.

    An offset past the semantic window is the caller's to correct. Every
    other failure of the semantic path (index state, provider, corrupt rows)
    is a ``semantic_unavailable`` error row: the caller remedy is the same,
    local search.
    """
    if offset > MAX_SEMANTIC_OFFSET:
        return _search_error(
            f"Semantic search offset cannot exceed {MAX_SEMANTIC_OFFSET}; "
            "use mode='local' to page further.",
            "invalid_argument",
        )
    if not config.ENABLE_SEMANTIC_INDEX:
        return _search_error(
            "Semantic search is disabled; use mode='local' or set "
            "IMSG_ENABLE_SEMANTIC_INDEX=1 explicitly.",
            "semantic_unavailable",
        )
    # Exact participant or historical-sender handles resolve to mirror chat IDs.
    contact_chat_ids = (
        None if contact_handles is None else db.chats_showing_handles(mirror, contact_handles)
    )
    if contact_chat_ids == []:
        # The contact shares no chat, so nothing is embedded or queried.
        return SearchResults(effective_mode=mode, contact=matched)

    try:
        semantic_lock = _acquire_semantic_read_lock()
    except (OSError, RuntimeError):
        return _search_error(
            "Semantic search could not safely open its maintenance "
            "lock; use mode='local' and verify private storage permissions.",
            "semantic_unavailable",
        )
    if semantic_lock is None:
        return _search_error(
            "Semantic index maintenance is in progress; retry shortly or use mode='local'.",
            "semantic_unavailable",
        )
    try:
        hits = _search_semantic_locked(
            mirror,
            query=query,
            contact_chat_ids=contact_chat_ids,
            limit=limit,
            offset=offset,
            mode=mode,
            after_ts=after_ts,
            before_ts=before_ts,
        )
    except _SearchBackendError as error:
        return _search_error(str(error), "semantic_unavailable", external_api_used=error.query_sent)
    finally:
        semantic_lock.close()
    # The query embedding crossed the provider boundary even with no hit.
    return SearchResults(hits, effective_mode=mode, external_api_used=True, contact=matched)


def _acquire_semantic_read_lock() -> Any | None:
    """Acquire a non-blocking shared lock for one semantic result lifetime."""
    lock = config.open_private_lock(config.DATA_DIR / "sync.lock")
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    except BaseException:
        lock.close()
        raise
    return lock


def _search_semantic_locked(
    mirror: sqlite3.Connection,
    *,
    query: str,
    contact_chat_ids: list[int] | None,
    limit: int,
    offset: int,
    mode: SearchMode,
    after_ts: float | None,
    before_ts: float | None,
) -> list[dict[str, Any]]:
    """Run and fully materialize semantic hits under the maintenance lock.

    Raises ``_SearchBackendError`` when the index cannot answer.
    """
    semantic_blocked, health_version = _semantic_index_health(mirror)
    if semantic_blocked:
        raise _SearchBackendError(
            "Semantic search is unavailable while the index is "
            "incomplete or under maintenance; use mode='local' and "
            "run saidwhen-sync after checking index_status."
        )
    table = _get_lance_table()
    if table is None:
        raise _SearchBackendError("Semantic search index unavailable; use mode='local'.")
    lance_filter = _build_lance_filter(
        after=after_ts,
        before=before_ts,
        chat_ids=contact_chat_ids,
    )

    # Contact filtering is already applied inside LanceDB via authoritative
    # chat IDs. Hybrid fusion ranks the top ``fetch_limit`` vector and text
    # candidates, so its order changes with that limit: every page must fetch
    # the same window or pages repeat and skip hits. Vector results are a
    # stable prefix, so a small over-fetch is enough there.
    fetch_limit = (
        _MAX_SEMANTIC_FETCH
        if mode == "hybrid"
        else min(max((limit + offset) * 3, 30), _MAX_SEMANTIC_FETCH)
    )

    results = _retrieve_lance_results(table, query, mode, lance_filter, fetch_limit)
    try:
        # Destructive maintenance first commits a new blocked health
        # generation, then mutates LanceDB. A table handle can retain an older
        # snapshot, so discard anything retrieved while that generation changed.
        final_blocked, final_health_version = _semantic_index_health(mirror)
        if final_blocked or final_health_version != health_version:
            raise _SearchBackendError(
                "Semantic index changed during search; no potentially "
                "stale results were returned. Retry or use mode='local'."
            )
        return _format_lance_results(
            mirror,
            _dedupe_results(_validate_lance_results(results)),
            offset=offset,
            limit=limit,
            effective_mode=mode,
            external_api_used=True,
            after_ts=after_ts,
            before_ts=before_ts,
        )
    except _SearchBackendError as error:
        # Retrieval succeeded, so the query text was sent before this failure.
        error.query_sent = True
        raise
    except sqlite3.Error as error:
        print(
            f"Warning: semantic results could not be read ({type(error).__name__})",
            file=sys.stderr,
        )
        raise _SearchBackendError(
            "Semantic results could not be read from the local archive; retry or use mode='local'.",
            query_sent=True,
        ) from error


def _encode_cursor(date_unix: float, rowid: int) -> str:
    safe_date = _safe_float(date_unix)
    cursor_date = 0.0 if safe_date is None else safe_date
    raw = json.dumps([cursor_date, rowid], separators=(",", ":"), allow_nan=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[float, int]:
    try:
        if not isinstance(cursor, str) or not cursor or len(cursor) > 256:
            raise ValueError
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError
        cursor_date, cursor_rowid = value
        if (
            isinstance(cursor_date, bool)
            or not isinstance(cursor_date, (int, float))
            or not math.isfinite(float(cursor_date))
            or isinstance(cursor_rowid, bool)
            or not isinstance(cursor_rowid, int)
            # Beyond SQLite's signed 64-bit ROWID the value cannot be bound.
            or not 0 <= cursor_rowid <= MAX_CHAT_ID
        ):
            raise ValueError
        return float(cursor_date), cursor_rowid
    except (ValueError, TypeError) as e:
        # Base64, UTF-8, and JSON decoding failures are all ``ValueError``s.
        raise ValueError("invalid conversation cursor") from e


def _attachment_type_list(value: Any) -> list[str]:
    """Parse and bound the JSON MIME-type column."""
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item[:256] for item in parsed[:16] if isinstance(item, str)]


def _format_conversation_page_row(row: sqlite3.Row, sender_names: dict[str, str]) -> dict[str, Any]:
    """Render one authoritative message row for raw conversation pagination."""
    sender = _sender_label(row["is_from_me"], row["sender_handle"], sender_names)
    is_reaction = row["associated_message_guid"] is not None and message_types.is_tapback_type(
        row["associated_message_type"]
    )
    raw_edited = row["date_edited"]
    raw_retracted = row["date_retracted"]
    raw_reaction_type = row["associated_message_type"]
    return {
        "message_id": row["rowid"],
        "guid": str(row["guid"] or "")[:512],
        "chat_id": row["chat_id"],
        "timestamp": config.format_ts(row["date_unix"]),
        "date_unix": row["date_unix"],
        "sender": str(sender)[:512],
        "sender_handle": str(row["sender_handle"] or "")[:512] or None,
        "is_from_me": bool(row["is_from_me"]),
        "text": row["text"] or "",
        "text_truncated": bool(row["text_truncated"]),
        "service": str(row["service"] or "")[:128] or None,
        "date_edited": raw_edited or None,
        "date_retracted": raw_retracted or None,
        "edited_at": (config.format_ts(config.apple_to_unix(raw_edited)) if raw_edited else None),
        "retracted_at": (
            config.format_ts(config.apple_to_unix(raw_retracted)) if raw_retracted else None
        ),
        # The shared reaction classification; replies remain visible.
        "is_reaction": is_reaction,
        "reaction_target_guid": (str(row["associated_message_guid"] or "")[:512] or None),
        "reaction_type": (
            raw_reaction_type
            if row["associated_message_guid"] is not None and raw_reaction_type
            else None
        ),
        "effect": str(row["expressive_send_style_id"] or "")[:512] or None,
        "attachment_types": _attachment_type_list(row["attachment_types"]),
        "attachment_types_truncated": bool(row["attachment_types_truncated"]),
    }


def get_conversation_page(
    contact: str,
    limit: int = 30,
    cursor: str | None = None,
    offset: int = 0,
    after: str | None = None,
    before: str | None = None,
    *,
    include_reactions: bool = False,
    scope: ThreadScope = "direct",
    max_identity_candidates: int = _contacts.DEFAULT_RESOLVE_CANDIDATE_LIMIT,
    max_identity_values: int = _contacts.DEFAULT_RESOLVE_VALUE_LIMIT,
    chat_id: int | None = None,
) -> dict[str, Any]:
    """Return a keyset-paginated page of authoritative raw messages.

    ``chat_id`` narrows the page to that one chat (a group chat included)
    instead of the chats ``scope`` selects; the resolved contact must be a
    participant of it, otherwise the page is an ``unknown_chat`` error.
    """
    try:
        _validate_contact_text(contact)
        validated_scope = _validate_scope(scope)
        selected_chat_id = _validate_chat_id(chat_id)
        if not isinstance(include_reactions, bool):
            raise ValueError("include_reactions must be a boolean")
        candidate_limit, value_limit = _identity_limits(
            max_identity_candidates, max_identity_values
        )
        after_ts, before_ts = _parse_date_bounds(after, before)
    except (TypeError, ValueError) as error:
        return {
            "error": {
                "code": "invalid_request",
                "message": str(error),
                "candidates": [],
            }
        }
    try:
        page_limit = _clamped_int(limit, name="limit", minimum=1, maximum=100)
        page_offset = _clamped_int(offset, name="offset", minimum=0, maximum=MAX_OFFSET)
        if cursor is not None and page_offset:
            raise ValueError("cursor and offset cannot be combined")
        cursor_values = _decode_cursor(cursor) if cursor is not None else None
    except ValueError as error:
        return {
            "error": {
                "code": "invalid_pagination",
                "message": str(error),
                "candidates": [],
            }
        }
    mirror = db.get_conn()
    identity, handles = _contacts.resolve_unique_addresses(
        mirror, contact, max_candidates=candidate_limit, max_values=value_limit
    )
    if handles is None:
        return {
            "error": {
                "code": _contact_error_code(identity["status"]),
                "message": f"contact resolution was {identity['status']}",
                "candidates": identity["candidates"],
            }
        }
    selected: dict[str, Any] = {}
    if selected_chat_id is None:
        chat_ids = db.chats_with_handles(mirror, handles, scope=validated_scope)
    else:
        # Only a chat the resolved person participates in or sent messages in
        # (for example before leaving a group) may be opened by id.
        if selected_chat_id not in db.chats_showing_handles(mirror, handles):
            return {
                "error": {
                    "code": "unknown_chat",
                    "message": "no chat with that chat_id includes the contact",
                    "candidates": [],
                }
            }
        chat_ids = [selected_chat_id]
        selected = {"chat_id": selected_chat_id}
    if not chat_ids:
        # The same envelope as a page with messages, so callers read one shape.
        return {
            "contact": _matched_contact(identity),
            "count": 0,
            "total_available": 0,
            "has_more": False,
            "next_cursor": None,
            "order": "newest_to_oldest",
            "scope": validated_scope,
            "results": [],
        }

    window_clauses, window_params = _date_window("m.date_unix", after_ts, before_ts)
    chats_sql, chat_params = db.sql_in_list(chat_ids)
    base_where = [f"m.chat_id IN {chats_sql}", *window_clauses]
    base_params: list[Any] = [*chat_params, *window_params]
    if not include_reactions:
        base_where.append(message_types.non_tapback_sql("m"))

    total = mirror.execute(
        f"SELECT COUNT(*) FROM messages m WHERE {' AND '.join(base_where)}",
        base_params,
    ).fetchone()[0]
    where = list(base_where)
    params = list(base_params)
    if cursor_values is not None:
        cursor_date, cursor_rowid = cursor_values
        where.append(
            "(COALESCE(m.date_unix, 0.0) < ? OR (COALESCE(m.date_unix, 0.0) = ? AND m.rowid < ?))"
        )
        params.extend([cursor_date, cursor_date, cursor_rowid])

    sql = f"""
        SELECT m.rowid, substr(m.guid,1,512) AS guid, m.chat_id, m.date_unix,
               substr(m.sender_handle,1,512) AS sender_handle, m.is_from_me,
               {_text_columns("m")},
               substr(m.service,1,128) AS service, m.date_edited, m.date_retracted,
               substr(m.associated_message_guid,1,512)
                   AS associated_message_guid,
               m.associated_message_type,
               substr(m.expressive_send_style_id,1,512) AS expressive_send_style_id,
               substr(m.attachment_types,1,4096) AS attachment_types,
               LENGTH(COALESCE(m.attachment_types,''))>4096
                   AS attachment_types_truncated
        FROM messages m
        WHERE {" AND ".join(where)}
        ORDER BY COALESCE(m.date_unix, 0.0) DESC, m.rowid DESC
        LIMIT ? OFFSET ?
    """
    # A cursor is never combined with a non-zero offset (rejected above).
    rows = mirror.execute(sql, [*params, page_limit + 1, page_offset]).fetchall()
    has_more = len(rows) > page_limit
    rows = rows[:page_limit]
    sender_names = db.get_contact_names(
        mirror, list({r["sender_handle"] for r in rows if r["sender_handle"]})
    )
    results = [_format_conversation_page_row(row, sender_names) for row in rows]
    next_cursor = None
    if has_more:
        next_cursor = _encode_cursor(rows[-1]["date_unix"], rows[-1]["rowid"])
    return {
        "contact": _matched_contact(identity),
        "count": len(results),
        "total_available": total,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "order": "newest_to_oldest",
        "scope": validated_scope,
        **selected,
        "results": results,
    }


def conversation_stats(
    contact: str,
    after: str | None = None,
    before: str | None = None,
    scope: ThreadScope = "direct",
    max_identity_candidates: int = _contacts.DEFAULT_RESOLVE_CANDIDATE_LIMIT,
    max_identity_values: int = _contacts.DEFAULT_RESOLVE_VALUE_LIMIT,
) -> dict[str, Any]:
    """Compute deterministic conversation activity without exposing bodies."""
    try:
        _validate_contact_text(contact)
        validated_scope = _validate_scope(scope)
        candidate_limit, value_limit = _identity_limits(
            max_identity_candidates, max_identity_values
        )
        after_ts, before_ts = _parse_date_bounds(after, before)
    except (TypeError, ValueError) as error:
        return {
            "error": {
                "code": "invalid_request",
                "message": str(error),
                "candidates": [],
            }
        }
    mirror = db.get_conn()
    identity, handles = _contacts.resolve_unique_addresses(
        mirror, contact, max_candidates=candidate_limit, max_values=value_limit
    )
    if handles is None:
        return {
            "error": {
                "code": _contact_error_code(identity["status"]),
                "candidates": identity["candidates"],
            }
        }
    chat_ids = db.chats_with_handles(mirror, handles, scope=validated_scope)
    if not chat_ids:
        return {
            "contact": _matched_contact(identity),
            "total": 0,
            "scope": validated_scope,
        }
    window_clauses, window_params = _date_window("date_unix", after_ts, before_ts)
    chats_sql, chat_params = db.sql_in_list(chat_ids)
    where = [
        f"chat_id IN {chats_sql}",
        message_types.non_tapback_sql(),
        *window_clauses,
    ]
    params: list[Any] = [*chat_params, *window_params]
    row = mirror.execute(
        f"""
        SELECT COUNT(*) total, SUM(is_from_me) sent,
               SUM(CASE WHEN is_from_me=0 THEN 1 ELSE 0 END) received,
               MIN(date_unix) first_unix, MAX(date_unix) last_unix,
               AVG(LENGTH(COALESCE(text,''))) average_characters,
               COUNT(DISTINCT LOCAL_DATE(date_unix)) active_days
        FROM messages WHERE {" AND ".join(where)}
    """,
        params,
    ).fetchone()
    return {
        "contact": _matched_contact(identity),
        "total": row["total"] or 0,
        "sent_by_me": row["sent"] or 0,
        "received": row["received"] or 0,
        "active_days": row["active_days"] or 0,
        "average_characters": round(row["average_characters"] or 0, 1),
        # Null means no message at all. Zero is a stored value (what sync keeps
        # for a message without a source date) and renders like any other row.
        "first_message": (
            config.format_ts(row["first_unix"]) if row["first_unix"] is not None else None
        ),
        "last_message": (
            config.format_ts(row["last_unix"]) if row["last_unix"] is not None else None
        ),
        "scope": validated_scope,
    }


def _latest_visible_message_sql(date_clause: str = "") -> str:
    """Correlated subquery: ROWID of chat ``c``'s newest unretracted non-reaction message."""
    return f"""(
            SELECT candidate.rowid
            FROM messages candidate
            WHERE candidate.chat_id=c.chat_id
              AND COALESCE(candidate.date_retracted,0)=0
              AND {message_types.non_tapback_sql("candidate")}
              {date_clause}
            ORDER BY candidate.date_unix DESC,candidate.rowid DESC
            LIMIT 1
        )"""


def list_conversations(
    limit: int = 20,
    after: str | None = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List a bounded window of recently active conversations."""
    page_limit = _clamped_int(limit, name="limit", minimum=1, maximum=_MAX_SEARCH_FETCH)
    page_offset = _clamped_int(offset, name="offset", minimum=0, maximum=MAX_OFFSET)
    after_ts, _ = _parse_date_bounds(after, None)
    mirror = db.get_conn()

    def message_count(alias: str, date_clause: str = "") -> str:
        return f"""(SELECT COUNT(*) FROM messages {alias}
                WHERE {alias}.chat_id=c.chat_id
                  AND COALESCE({alias}.date_retracted,0)=0
                  AND {message_types.non_tapback_sql(alias)}
                  {date_clause})"""

    # Parameters follow SQLite's positional order: the page CTE first, then
    # the SELECT list. Without a window, both counts are the same number.
    window = [] if after_ts is None else [after_ts]
    window_count = (
        "NULL" if after_ts is None else message_count("counted", "AND counted.date_unix >= ?")
    )
    latest_date_clause = "" if after_ts is None else "AND candidate.date_unix >= ?"
    # The page is chosen before counting, so only its chats are counted.
    rows = mirror.execute(
        f"""
        WITH page AS (
            SELECT c.chat_id,latest.rowid AS latest_rowid
            FROM chats c
            JOIN messages latest ON latest.rowid={_latest_visible_message_sql(latest_date_clause)}
            ORDER BY latest.date_unix DESC,latest.rowid DESC LIMIT ? OFFSET ?
        )
        SELECT latest.chat_id,latest.rowid,latest.date_unix,latest.is_from_me,
               substr(latest.text,1,240) AS text,
               {window_count} AS window_message_count,
               {message_count("all_messages")} AS total_message_count,
               substr(c.display_name,1,1024) AS display_name,
               substr(c.participants,1,{_MAX_RESULT_PARTICIPANTS_CHARS}) AS participants
        FROM page
        JOIN chats c ON c.chat_id=page.chat_id
        JOIN messages latest ON latest.rowid=page.latest_rowid
        ORDER BY latest.date_unix DESC,latest.rowid DESC
    """,
        [*window, page_limit, page_offset, *window],
    ).fetchall()
    name_cache = _build_name_cache(mirror, (r["participants"] for r in rows))
    conversations: list[dict[str, Any]] = []
    for r in rows:
        window_message_count = (
            r["total_message_count"] if after_ts is None else r["window_message_count"]
        )
        conversations.append(
            {
                "chat_id": r["chat_id"],
                "conversation": r["display_name"]
                or _resolve_participants(r["participants"], name_cache),
                "group_name": r["display_name"] or "",
                "participants_raw": r["participants"],
                "last_message_at": config.format_ts(r["date_unix"]),
                "last_message_from_me": bool(r["is_from_me"]),
                # Compatibility: message_count remains the selected date-window
                # count. The explicit fields remove prior ambiguity.
                "message_count": window_message_count,
                "window_message_count": window_message_count,
                "total_message_count": r["total_message_count"],
                "last_message_preview": (r["text"] or "")[:240],
            }
        )
    return conversations


def find_unreplied(days: int = 3, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    """Return a bounded window of unanswered direct chats."""
    normalized_days = _clamped_int(days, name="days", minimum=0, maximum=MAX_UNREPLIED_DAYS)
    page_limit = _clamped_int(limit, name="limit", minimum=1, maximum=_MAX_SEARCH_FETCH)
    page_offset = _clamped_int(offset, name="offset", minimum=0, maximum=MAX_OFFSET)
    mirror = db.get_conn()
    now = datetime.now(tz=UTC).timestamp()
    cutoff = now - normalized_days * 86400
    rows = mirror.execute(
        f"""
        SELECT latest.chat_id,latest.rowid,latest.date_unix,
               substr(latest.sender_handle,1,512) AS sender_handle,
               substr(latest.text,1,240) AS text
        FROM chats c
        JOIN messages latest ON latest.rowid={_latest_visible_message_sql()}
        WHERE latest.is_from_me=0 AND latest.date_unix <= ?
          AND {db.chat_participant_count_sql("latest.chat_id")}=1
        ORDER BY latest.date_unix DESC,latest.rowid DESC LIMIT ? OFFSET ?
    """,
        (cutoff, page_limit, page_offset),
    ).fetchall()
    names = db.get_contact_names(mirror, [r["sender_handle"] for r in rows if r["sender_handle"]])
    return [
        {
            "chat_id": r["chat_id"],
            "contact": _sender_label(is_from_me=False, handle=r["sender_handle"], names=names),
            "last_message_at": config.format_ts(r["date_unix"]),
            "days_waiting": round((now - r["date_unix"]) / 86400, 1),
            "last_message_preview": (r["text"] or "")[:240],
        }
        for r in rows
    ]


def _raw_conversation_rows(
    mirror: sqlite3.Connection,
    chat_ids: list[int],
    after_ts: float | None,
    before_ts: float | None,
    limit: int,
) -> list[sqlite3.Row]:
    """Read authoritative messages for a legacy conversation request."""
    window_clauses, window_params = _date_window("date_unix", after_ts, before_ts)
    chats_sql, chat_params = db.sql_in_list(chat_ids)
    where = [
        f"chat_id IN {chats_sql}",
        message_types.non_tapback_sql(),
        *window_clauses,
    ]
    params: list[Any] = [*chat_params, *window_params]
    return mirror.execute(
        f"""
        SELECT rowid,substr(sender_handle,1,512) AS sender_handle,
               {_text_columns()},
               date_unix,is_from_me
        FROM messages
        WHERE {" AND ".join(where)}
        ORDER BY date_unix DESC,rowid DESC
        LIMIT ?
    """,
        [*params, limit],
    ).fetchall()


def _mention_rows(
    mirror: sqlite3.Connection,
    contact: str,
    after_ts: float | None,
    before_ts: float | None,
    limit: int,
) -> list[sqlite3.Row]:
    """Find name mentions only when the contact has no shared chat."""
    # A name is literal text, never FTS syntax ("Sam OR Bram" is one phrase), so
    # the quoted phrase cannot raise a query-syntax error; a real FTS fault
    # surfaces instead of silently degrading to a table scan.
    window_clauses, window_params = _date_window("messages.date_unix", after_ts, before_ts)
    where = [
        "messages_fts MATCH ?",
        message_types.non_tapback_sql("messages"),
        *window_clauses,
    ]
    params: list[Any] = [_fts_phrase(contact), *window_params]
    return mirror.execute(
        f"""
        SELECT messages.rowid,
               substr(messages.sender_handle,1,512) AS sender_handle,
               {_text_columns("messages")},
               messages.date_unix,messages.is_from_me
        FROM messages_fts
        JOIN messages ON messages_fts.rowid=messages.rowid
        WHERE {" AND ".join(where)}
        ORDER BY messages.date_unix DESC,messages.rowid DESC
        LIMIT ?
    """,
        [*params, limit],
    ).fetchall()


def _format_conversation_messages(
    mirror: sqlite3.Connection,
    rows: list[sqlite3.Row],
    *,
    is_direct: bool,
) -> list[dict[str, Any]]:
    """Render raw or name-mention message rows with batched sender lookup."""
    sender_names = db.get_contact_names(
        mirror,
        list({row["sender_handle"] for row in rows if row["sender_handle"]}),
    )
    messages: list[dict[str, Any]] = []
    for row in rows:
        timestamp = config.format_ts(row["date_unix"])
        messages.append(
            {
                "chunk_id": f"msg_{row['rowid']}",
                "participants": _sender_label(
                    row["is_from_me"], row["sender_handle"], sender_names
                ),
                "start_date": timestamp,
                "end_date": timestamp,
                "relative_time": _relative_time(row["date_unix"]),
                "text": row["text"] or "",
                "text_truncated": bool(row["text_truncated"]),
                "is_direct": is_direct,
            }
        )
    return messages


def get_conversation(
    contact: str,
    limit: int = 30,
    after: str | None = None,
    before: str | None = None,
) -> list[dict[str, Any]]:
    """Get recent authoritative messages with a specific contact.

    Always uses the authoritative local SQLite mirror rather than LanceDB,
    whose embeddings may be incomplete or disabled.

    If the contact has no direct chat participation, searches message text
    for mentions of their name and returns those messages instead.

    Supports relative date strings in after/before (e.g., "today", "last week",
    "past 3 days") in addition to YYYY-MM-DD format.

    Returns raw message dictionaries sorted newest-first.
    """
    try:
        _validate_contact_text(contact)
        page_limit = _clamped_int(limit, name="limit", minimum=1, maximum=100)
        after_ts, before_ts = _parse_date_bounds(after, before)
    except ValueError as error:
        return [{"error": str(error)}]
    mirror = db.get_conn()

    handles, contact_error, _matched = _resolve_contact_filter(mirror, contact)
    if not handles:
        return [{"error": "No matching contact found", "code": contact_error}]

    # Junction-table matching is handle-exact.
    chat_ids = db.chats_with_handles(mirror, handles, scope="direct")
    if chat_ids:
        raw_rows = _raw_conversation_rows(mirror, chat_ids, after_ts, before_ts, page_limit)
        return _format_conversation_messages(mirror, raw_rows, is_direct=True)

    # Only contacts with no direct chat fall back to name mentions.
    mention_name = str(_matched["name"]) if _matched and _matched.get("name") else contact
    mentions = _mention_rows(mirror, mention_name, after_ts, before_ts, page_limit)
    return _format_conversation_messages(mirror, mentions, is_direct=False)


def list_contacts_page(
    limit: int = 50,
    offset: int = 0,
    query: str | None = None,
) -> dict[str, Any]:
    """Return a database-paginated contact page with batched aliases.

    ``query`` keeps a contact whose name or any alias contains it in folded
    form (case, accents, apostrophe style, and punctuation ignored), or whose
    address contains it as written or as phone digits.
    """
    page_limit = _clamped_int(limit, name="limit", minimum=1, maximum=100)
    page_offset = _clamped_int(offset, name="offset", minimum=0, maximum=MAX_OFFSET)
    validated_query = _validate_contact_text(query, required=False)
    mirror = db.get_conn()
    q = (validated_query or "").strip().casefold()
    params: list[Any] = []
    where = ""
    if q:
        name_key = db.fold_name(q)
        field_chars = config.MIRROR_CONTACT_MAX_FIELD_CHARS
        where = (
            "WHERE instr(FOLD_NAME(substr(c.display_name,1,?)),?)>0 "
            "OR instr(CASEFOLD(c.address),?)>0 "
            "OR EXISTS (SELECT 1 FROM contact_aliases ca "
            "WHERE ca.address=c.address AND ca.alias!=COALESCE(c.display_name,'') "
            "AND instr(FOLD_NAME(substr(ca.alias,1,?)),?)>0)"
        )
        params = [field_chars, name_key, q, field_chars, name_key]
        phone = _contacts.phone_query_forms(q)
        if phone is not None:
            # "(555) 123-4567" and national/international prefix forms must
            # match the stored "+15551234567" / "+447700900123".
            where += " OR c.address=? OR instr(c.address,?)>0"
            params.extend(phone)
    # The page counts its own filtered set, so the filter is evaluated once.
    rows = mirror.execute(
        f"""
        SELECT c.address,c.display_name,
               CASE WHEN {db.named_contact_sql("c")} THEN 1 ELSE 0 END resolved,
               COUNT(*) OVER () AS total
        FROM contacts c {where}
        ORDER BY resolved DESC,
                 CASE WHEN resolved=1 THEN c.display_name ELSE c.address END
                    COLLATE NOCASE,
                 c.address
        LIMIT ? OFFSET ?
    """,
        [*params, page_limit, page_offset],
    ).fetchall()
    if rows:
        total = int(rows[0]["total"])
    elif page_offset:
        # An offset past the end returns no row to carry the count.
        total = mirror.execute(f"SELECT COUNT(*) FROM contacts c {where}", params).fetchone()[0]
    else:
        total = 0
    addresses = [r["address"] for r in rows]
    aliases: dict[str, list[dict[str, Any]]] = {address: [] for address in addresses}
    alias_totals: dict[str, int] = dict.fromkeys(addresses, 0)
    if addresses:
        placeholders = db.sql_placeholders(addresses)
        for alias in mirror.execute(
            f"""
            WITH ranked_aliases AS (
                SELECT address,alias,source,is_current,
                       ROW_NUMBER() OVER (
                           PARTITION BY address
                           ORDER BY is_current DESC,source,alias
                       ) AS alias_rank,
                       COUNT(*) OVER (
                           PARTITION BY address
                       ) AS total_aliases
                FROM contact_aliases
                WHERE address IN ({placeholders})
            )
            SELECT address,substr(alias,1,512) AS alias,
                   substr(source,1,128) AS source,is_current,total_aliases
            FROM ranked_aliases
            WHERE alias_rank <= ?
            ORDER BY address,alias_rank
        """,
            [*addresses, MAX_CONTACT_ALIASES],
        ).fetchall():
            aliases[alias["address"]].append(
                {
                    "name": alias["alias"],
                    "source": alias["source"],
                    "current": bool(alias["is_current"]),
                }
            )
            alias_totals[alias["address"]] = int(alias["total_aliases"])
    results = [
        {
            "name": str(r["display_name"] or r["address"])[:512],
            "address": str(r["address"])[:512],
            "is_resolved": bool(r["resolved"]),
            "aliases": aliases[r["address"]],
            "total_aliases": alias_totals[r["address"]],
            "aliases_truncated": (alias_totals[r["address"]] > len(aliases[r["address"]])),
        }
        for r in rows
    ]
    next_offset = page_offset + len(results)
    has_more = next_offset < total
    return {
        "count": len(results),
        "total_available": total,
        "offset": page_offset,
        "has_more": has_more,
        "next_offset": next_offset if has_more else None,
        "results": results,
    }


def _print_results(results: list[dict[str, Any]], *, verbose: bool = False) -> None:
    """Pretty-print search results to stdout.

    Message bodies are only printed when SHOW_MESSAGE_CONTENT is enabled
    (via env IMSG_SHOW_MESSAGE_CONTENT=1). Otherwise a redacted placeholder
    is shown so conversation text doesn't leak into terminal scrollback.
    """
    if not results:
        print("No results found.")
        return

    if "error" in results[0]:
        print(f"Error: {results[0]['error']}", file=sys.stderr)
        return

    for i, r in enumerate(results, 1):
        score = config.sanitize_untrusted_display(r.get("score", ""), max_chars=64)
        score_str = f" [relevance: {score}]" if score else ""
        participants = config.sanitize_untrusted_display(
            r.get("participants", "Unknown"),
            max_chars=_MAX_RESULT_PARTICIPANTS_CHARS,
        )
        start = config.sanitize_untrusted_display(r.get("start_date", ""), max_chars=128)
        end = config.sanitize_untrusted_display(r.get("end_date", ""), max_chars=128)
        rel = config.sanitize_untrusted_display(r.get("relative_time", ""), max_chars=128)

        print(f"--- Result {i}{score_str} ---")
        print(f"  Participants: {participants}")
        print(f"  Time: {start} -> {end} ({rel})")
        if verbose:
            chunk_id = config.sanitize_untrusted_display(r.get("chunk_id", ""), max_chars=256)
            print(f"  Chunk: {chunk_id}")
        print()
        text = (r.get("text") or "")[:_MAX_RESULT_TEXT_CHARS]
        if config.SHOW_MESSAGE_CONTENT:
            for line in text.split("\n"):
                safe_line = config.sanitize_untrusted_display(
                    line, max_chars=_MAX_RESULT_TEXT_CHARS
                )
                print(f"  {safe_line}")
        else:
            print(f"  [redacted: {len(text)} chars]")
            print("  (set IMSG_SHOW_MESSAGE_CONTENT=1 to see full text)")
        print()


def _print_conversation(results: list[dict[str, Any]]) -> None:
    """Pretty-print conversation results.

    Respects SHOW_MESSAGE_CONTENT; when disabled, message bodies are
    replaced with a length marker.
    """
    if not results:
        print("No messages found.")
        return
    if "error" in results[0]:
        print(f"Error: {results[0]['error']}", file=sys.stderr)
        return

    def _body(text: str) -> str:
        if config.SHOW_MESSAGE_CONTENT:
            return config.sanitize_untrusted_display(
                text,
                max_chars=1_000_000,
                preserve_newlines=True,
            )
        return f"[redacted: {len(text or '')} chars]"

    for r in reversed(results):
        start = config.sanitize_untrusted_display(r.get("start_date", ""), max_chars=128)
        end = config.sanitize_untrusted_display(r.get("end_date", ""), max_chars=128)
        relative = config.sanitize_untrusted_display(
            r.get("relative_time", ""),
            max_chars=128,
        )
        sender = config.sanitize_untrusted_display(r.get("participants", ""), max_chars=512)
        print(f"--- {start} -> {end} ({relative}) {sender} ---")
        print(_body(r.get("text", "")))
        print()


def _print_contacts(contacts: list[dict[str, Any]]) -> None:
    if not contacts:
        print("No contacts found. Run saidwhen-sync first.")
        return
    safe_contacts = [
        (
            config.sanitize_untrusted_display(c["name"], max_chars=512),
            config.sanitize_untrusted_display(c["address"], max_chars=512),
        )
        for c in contacts
    ]
    max_name = max((len(name) for name, _ in safe_contacts), default=0)
    for name, address in safe_contacts:
        print(f"  {name:<{max_name}}  {address}")


def _bounded_tree_size(path: os.PathLike[str], *, max_entries: int = 100_000) -> tuple[int, bool]:
    """Measure a directory without following symlinks or walking forever."""
    total = 0
    entries_seen = 0
    pending = [os.fspath(path)]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                entries_seen += 1
                if entries_seen > max_entries:
                    return total, True
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
    return total, False


def get_stats() -> dict[str, Any]:
    """Return archive-wide counts and the mirrored date range."""
    mirror = db.get_conn()
    row = mirror.execute(f"""
        SELECT
            (SELECT COUNT(*) FROM messages) AS messages,
            (SELECT COUNT(*) FROM contacts) AS contacts_total,
            (SELECT COUNT(*) FROM contacts
                WHERE {db.named_contact_sql()}) AS contacts_resolved,
            (SELECT COUNT(*) FROM chats) AS chats,
            (SELECT COUNT(*) FROM chunks) AS chunks_total,
            (SELECT COUNT(*) FROM chunks WHERE embedded = 1) AS chunks_embedded,
            (SELECT COUNT(*) FROM messages WHERE chat_id IS NULL) AS orphaned_messages
    """).fetchone()
    stats: dict[str, Any] = dict(row)

    db_path = config.SQLITE_DB
    sqlite_bytes = sum(
        path.stat().st_size
        for path in (
            db_path,
            db_path.parent / f"{db_path.name}-wal",
            db_path.parent / f"{db_path.name}-shm",
        )
        if path.is_file() and not path.is_symlink()
    )
    if sqlite_bytes:
        stats["sqlite_size_mb"] = round(sqlite_bytes / 1024 / 1024, 1)
    lance_dir = config.LANCEDB_DIR
    if lance_dir.is_dir() and not lance_dir.is_symlink():
        try:
            total, truncated = _bounded_tree_size(lance_dir)
        except OSError:
            stats["lancedb_size_unavailable"] = True
        else:
            stats["lancedb_size_mb"] = round(total / 1024 / 1024, 1)
            stats["lancedb_size_truncated"] = truncated

    stats["resolution_rate"] = (
        f"{stats['contacts_resolved']}/{stats['contacts_total']} "
        f"({stats['contacts_resolved'] / max(stats['contacts_total'], 1) * 100:.1f}%)"
    )
    stats["embedding_rate"] = (
        f"{stats['chunks_embedded']}/{stats['chunks_total']} "
        f"({stats['chunks_embedded'] / max(stats['chunks_total'], 1) * 100:.1f}%)"
    )
    return stats


def _print_stats() -> None:
    stats = get_stats()
    print("SaidWhen statistics")
    print("=" * 40)
    print(f"  Messages:          {stats['messages']:,}")
    print(f"  Contacts:          {stats['resolution_rate']}")
    print(f"  Chats:             {stats['chats']:,}")
    print(f"  Chunks:            {stats['embedding_rate']}")
    print(f"  Orphaned msgs:     {stats['orphaned_messages']:,}")
    if "sqlite_size_mb" in stats:
        print(f"  SQLite DB:         {stats['sqlite_size_mb']} MB")
    if "lancedb_size_mb" in stats:
        print(f"  LanceDB:           {stats['lancedb_size_mb']} MB")


def main() -> int:
    """Run the search CLI and return its exit code."""
    config.harden_umask()
    parser = argparse.ArgumentParser(
        description="Search iMessage history",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("query", nargs="?", help="Search query")
    parser.add_argument("--contact", "-c", help="Filter by contact name")
    parser.add_argument(
        "--limit",
        "-n",
        type=int,
        default=10,
        help="Maximum results or contacts (clamped to 1-100; default: 10)",
    )
    parser.add_argument(
        "--mode",
        "-m",
        choices=get_args(SearchMode),
        default="auto",
        help=(
            "Search mode (default: auto, which is IMSG_DEFAULT_SEARCH_MODE, normally "
            "local; semantic modes require explicit opt-in)"
        ),
    )
    parser.add_argument("--after", help="Start date (YYYY-MM-DD or relative)")
    parser.add_argument("--before", help="End date (YYYY-MM-DD or relative)")
    parser.add_argument("--conversation", help="Get recent conversation with contact")
    parser.add_argument(
        "--contacts",
        action="store_true",
        help="List up to --limit contacts from the local mirror",
    )
    parser.add_argument("--stats", action="store_true", help="Show database statistics")
    parser.add_argument("--verbose", "-v", action="store_true")

    args = parser.parse_args()
    # ``search_messages`` accepts one row more, the sentinel MCP pages with.
    args.limit = max(1, min(args.limit, _MAX_CLI_LIMIT))

    if args.stats:
        _print_stats()
        return 0

    if args.contacts:
        _print_contacts(list_contacts_page(limit=args.limit, query=args.query)["results"])
        return 0

    if args.conversation:
        results = get_conversation(
            args.conversation,
            limit=args.limit,
            after=args.after,
            before=args.before,
        )
        _print_conversation(results)
        return int(bool(results and "error" in results[0]))

    if not args.query:
        parser.print_help()
        return 1

    results = search_messages(
        query=args.query,
        contact=args.contact,
        limit=args.limit,
        mode=args.mode,
        after=args.after,
        before=args.before,
    )
    if results.fell_back:
        print("Note: semantic search is unavailable; showing local results.", file=sys.stderr)
    _print_results(results, verbose=args.verbose)
    return int(bool(results and "error" in results[0]))


def _entrypoint() -> int:
    """CLI boundary that avoids dumping paths/upstream payloads in tracebacks."""
    try:
        try:
            return main()
        except KeyboardInterrupt:
            print("ERROR: search interrupted.", file=sys.stderr)
            return 130
        except Exception as error:  # noqa: BLE001  # CLI boundary; message never leaks private data
            print(
                f"ERROR: {type(error).__name__}: search failed. "
                "Check permissions, configuration, and index status.",
                file=sys.stderr,
            )
            return 1
    finally:
        openai_client.close_clients()
        db.close_conn()


if __name__ == "__main__":
    raise SystemExit(_entrypoint())
