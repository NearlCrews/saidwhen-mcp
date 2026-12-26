"""How far the action scanner is behind, read without running it.

A scanner that is stuck, or was not running for a while, falls behind without
a failed run that anyone would notice: each later run succeeds and still leaves
messages waiting. ``index_status`` reports this backlog.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from typing import Any

from saidwhen import config
from saidwhen.actions.extraction import _TRIGGER_FILTER_SQL


@dataclass(slots=True, frozen=True)
class ScanBacklog:
    """The messages a live scan has yet to read."""

    pending_messages: int
    oldest_unix: float | None


def parse_scanner_state_dict(data: object) -> dict[str, Any]:
    """Validate persisted ``scanner_state.json`` structure identically across readers."""
    if not isinstance(data, dict):
        raise RuntimeError("scanner state must be a JSON object")
    last_scan = data.get("last_scan_unix", 0)
    last_rowid = data.get("last_rowid", 0)
    if isinstance(last_rowid, bool) or not isinstance(last_rowid, int) or last_rowid < 0:
        raise RuntimeError("scanner state has an invalid last_rowid")
    rowid_initialized = data.get(
        "rowid_watermark_initialized",
        last_rowid > 0,
    )
    last_revision_apple = data.get("last_revision_apple", 0)
    last_revision_rowid = data.get("last_revision_rowid", 0)
    revision_initialized = data.get(
        "revision_watermark_initialized",
        "last_revision_apple" in data and "last_revision_rowid" in data,
    )
    if (
        isinstance(last_scan, bool)
        or not isinstance(last_scan, (int, float))
        or not math.isfinite(last_scan)
        or last_scan < 0
    ):
        raise RuntimeError("scanner state has an invalid last_scan_unix")
    if not isinstance(rowid_initialized, bool):
        raise RuntimeError("scanner state has an invalid rowid_watermark_initialized")
    if (
        isinstance(last_revision_apple, bool)
        or not isinstance(last_revision_apple, int)
        or last_revision_apple < 0
    ):
        raise RuntimeError("scanner state has an invalid last_revision_apple")
    if (
        isinstance(last_revision_rowid, bool)
        or not isinstance(last_revision_rowid, int)
        or last_revision_rowid < 0
    ):
        raise RuntimeError("scanner state has an invalid last_revision_rowid")
    if not isinstance(revision_initialized, bool):
        raise RuntimeError("scanner state has an invalid revision_watermark_initialized")
    return {
        "last_scan_unix": float(last_scan),
        "last_rowid": last_rowid,
        "rowid_watermark_initialized": rowid_initialized,
        "last_revision_apple": last_revision_apple,
        "last_revision_rowid": last_revision_rowid,
        "revision_watermark_initialized": revision_initialized,
    }


def _scanned_to_rowid() -> int | None:
    """Return the last row a live scan passed, or ``None`` before the first one."""
    try:
        raw_state = config.read_private_json(config.DATA_DIR / config.SCANNER_STATE_NAME)
    except FileNotFoundError:
        return None
    except (config.PrivateFileError, UnicodeError, json.JSONDecodeError) as e:
        raise RuntimeError("scanner state is unreadable") from e
    state = parse_scanner_state_dict(raw_state)
    return int(state["last_rowid"]) if state["rowid_watermark_initialized"] else None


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
