"""How far the action scanner is behind, read without running it.

A scanner that is stuck, or was not running for a while, falls behind without
a failed run that anyone would notice: each later run succeeds and still leaves
messages waiting. ``index_status`` reports this backlog.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from saidwhen import config
from saidwhen.actions.extraction import _TRIGGER_FILTER_SQL


@dataclass(slots=True, frozen=True)
class ScanBacklog:
    """The messages a live scan has yet to read."""

    pending_messages: int
    oldest_unix: float | None


def _scanned_to_rowid() -> int | None:
    """Return the last row a live scan passed, or ``None`` before the first one."""
    try:
        state = config.read_private_json(config.DATA_DIR / config.SCANNER_STATE_NAME)
    except FileNotFoundError:
        return None
    except (config.PrivateFileError, UnicodeError, json.JSONDecodeError) as e:
        raise RuntimeError("scanner state is unreadable") from e
    if not isinstance(state, dict):
        raise RuntimeError("scanner state must be a JSON object")
    rowid = state.get("last_rowid", 0)
    if isinstance(rowid, bool) or not isinstance(rowid, int) or rowid < 0:
        raise RuntimeError("scanner state has an invalid last_rowid")
    return rowid if state.get("rowid_watermark_initialized", rowid > 0) else None


def scan_backlog(conn: sqlite3.Connection) -> ScanBacklog | None:
    """Count the messages past the scanner's watermark that it would read.

    ``None`` means that no live scan has set a watermark yet. Raises
    ``RuntimeError`` for a state file that the scanner would refuse too.
    """
    rowid = _scanned_to_rowid()
    if rowid is None:
        return None
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS pending, MIN(m.date_unix) AS oldest
        FROM messages m
        WHERE m.rowid > ? AND {_TRIGGER_FILTER_SQL}
        """,
        (rowid, config.ACTION_MIN_CHARS),
    ).fetchone()
    return ScanBacklog(pending_messages=int(row["pending"]), oldest_unix=row["oldest"])
