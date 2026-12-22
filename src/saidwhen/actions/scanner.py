"""Extract reminders, appointments, and todos from incoming iMessages.

Extraction is off unless ``IMSG_ACTIONS_ENABLED=1``: an extraction run with
eligible triggers sends bounded message text/context to the configured model
provider, and dry-run controls writes, not model disclosure. Local review
commands do not call the model. Preview-only is the default; external
Calendar/Reminders writes additionally require an explicit ``--live``
invocation.

This module is the CLI entry point: scanner state and watermarks, the shared
run lock, review commands, and the delivery loop that joins the ledger
(``ledger``), extraction (``extraction``), sinks (``delivery``), and plan
changes (``plan_changes``).

Usage:
    .venv/bin/saidwhen-actions --lookback 2 --dry-run
    .venv/bin/saidwhen-actions --live
    .venv/bin/saidwhen-actions --backfill EVENT_ID --dry-run
    .venv/bin/saidwhen-actions --review-actions
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import re
import sqlite3
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date as date_type
from datetime import datetime
from typing import Any, Literal, TextIO

from saidwhen import config
from saidwhen.actions.delivery import (
    _REMINDER_TOOL_MAX_OUTPUT_BYTES,
    ReminderLookupError,
    _action_excerpt_and_backref,
    _assemble_calendar_notes,
    _assemble_notes,
    _get_calendar_event,
    _patch_event_description,
    create_calendar_event,
    create_reminder,
    find_reminder,
    process_action,
    reminder_sink_ready,
)
from saidwhen.actions.duplicates import _PriorAction, find_restatement, prior_from_action
from saidwhen.actions.extraction import (
    _MESSAGE_TRUNCATION_MARKER,
    _RUN_REQUEST_BUDGET,
    ACTION_MAX_OUTPUT_TOKENS,
    Action,
    ActionType,
    ExtractionOutcome,
    _action_payload_signature,
    _action_request_kwargs,
    _ActionScanMetadata,
    _build_bursts_with_context,
    _completion_request_size,
    _create_bounded_response,
    _extraction_disclosure_if_needed,
    _extraction_disclosure_marker,
    _format_bursts,
    _message_revision,
    _MessageRevision,
    _render_user_context,
    _reset_run_request_budget,
    extract_actions,
    fetch_new_messages,
)
from saidwhen.actions.ledger import (
    _MAX_LEDGER_KEY_CHARS,
    _MAX_PERSISTED_ACTION_JSON_CHARS,
    _action_fingerprint,
    _action_source_is_current,
    _ActionRecord,
    _calendar_event_id,
    _decode_action_snapshot,
    _deserialize_action_payload,
    _frozen_triggers,
    _invalidate_action_triggers,
    _load_action_record,
    _mark_action_attempting,
    _mark_action_created,
    _mark_action_dismissed,
    _mark_action_needs_review,
    _note_delivery_failure,
    _park_unextracted_triggers,
    _queued_actions,
    _QueuedAction,
    _reserve_action_batches,
    _serialize_action_payload,
)
from saidwhen.actions.plan_changes import (
    _appended_note,
    _apply_plan_change,
    _calendar_source_contact,
    _change_candidates,
    _ChangeCandidate,
    _fetch_messages_around,
    _find_chat_for_contact,
    _matching_actions_for_event,
    _parse_event_summary_contact,
    _parse_local_datetime,
    _score_candidates,
    _tiebreak_change_target,
    backfill_event,
)
from saidwhen.actions.text import (
    _UNTRUSTED_NOTE_PREFIX,
    _calendar_text,
    _private_log_value,
    _redact,
    _safe_extraction_error,
    _sanitize_arg,
    _tagged_notes,
    _tagged_title,
)
from saidwhen.integrations import google_api, openai_client
from saidwhen.store import db

# Names that tests and in-process callers address through this module
# (``saidwhen.actions.scanner``) but that live in the modules above. Keep
# them resolving here; code in this module that calls them also resolves them
# from this namespace, so a monkeypatch on this module still intercepts those
# calls.
__all__ = [
    "ACTION_MAX_OUTPUT_TOKENS",
    "_MAX_PERSISTED_ACTION_JSON_CHARS",
    "_MESSAGE_TRUNCATION_MARKER",
    "_REMINDER_TOOL_MAX_OUTPUT_BYTES",
    "_RUN_REQUEST_BUDGET",
    "_UNTRUSTED_NOTE_PREFIX",
    "Action",
    "ActionType",
    "_ActionRecord",
    "_ActionScanMetadata",
    "_ChangeCandidate",
    "_MessageRevision",
    "_action_excerpt_and_backref",
    "_action_fingerprint",
    "_action_payload_signature",
    "_action_request_kwargs",
    "_action_source_is_current",
    "_appended_note",
    "_apply_plan_change",
    "_assemble_calendar_notes",
    "_assemble_notes",
    "_build_bursts_with_context",
    "_calendar_event_id",
    "_calendar_source_contact",
    "_calendar_text",
    "_change_candidates",
    "_completion_request_size",
    "_create_bounded_response",
    "_decode_action_snapshot",
    "_deserialize_action_payload",
    "_extraction_disclosure_if_needed",
    "_extraction_disclosure_marker",
    "_fetch_messages_around",
    "_find_chat_for_contact",
    "_format_bursts",
    "_get_calendar_event",
    "_invalidate_action_triggers",
    "_load_action_record",
    "_mark_action_attempting",
    "_mark_action_created",
    "_mark_action_needs_review",
    "_matching_actions_for_event",
    "_message_revision",
    "_parse_event_summary_contact",
    "_parse_local_datetime",
    "_patch_event_description",
    "_private_log_value",
    "_redact",
    "_render_user_context",
    "_reserve_action_batches",
    "_reset_run_request_budget",
    "_safe_extraction_error",
    "_sanitize_arg",
    "_score_candidates",
    "_serialize_action_payload",
    "_tagged_notes",
    "_tagged_title",
    "_tiebreak_change_target",
    "backfill_event",
    "create_calendar_event",
    "create_reminder",
    "extract_actions",
    "fetch_new_messages",
    "main",
    "process_action",
]


STATE_FILE = config.DATA_DIR / config.SCANNER_STATE_NAME


# A trigger whose model answer cannot be used (cut off, refused, or invalid) is
# asked again until this many answers in a row failed, then parked so one
# unanswerable message cannot hold the watermark (and every later message)
# forever.
_MAX_UNUSABLE_RESPONSE_RUNS = 3


_MAX_UNUSABLE_COUNT_ENTRIES = 200


# An accepted action that could not be written waits in the ledger for a later
# live run. A write long after the message would surprise the person, so it then
# goes to review instead. So does any action for a day that is over.
_QUEUE_MAX_AGE_DAYS = 7


# Bounds the external calls one run spends on that queue. A failed action goes
# to the back of it, so stuck ones cannot keep the others waiting.
_QUEUED_ACTIONS_PER_RUN = 20


def _valid_unusable_counts(value: object) -> dict[str, int]:
    """Keep well-formed ``"<rowid>:<revision>" -> consecutive failures`` entries.

    The counters only delay parking, so a malformed entry is dropped instead
    of failing the whole state file closed.
    """
    if not isinstance(value, dict):
        return {}
    counts: dict[str, int] = {}
    for key, count in value.items():
        if len(counts) >= _MAX_UNUSABLE_COUNT_ENTRIES:
            break
        if (
            isinstance(key, str)
            and re.fullmatch(r"[1-9][0-9]{0,18}:[0-9]{1,19}", key)
            and type(count) is int
            and 0 < count < _MAX_UNUSABLE_RESPONSE_RUNS
        ):
            counts[key] = count
    return counts


def _count_key(key: str) -> tuple[int, int]:
    """Split a well-formed counter key into ``(rowid, revision)``."""
    rowid, _, revision = key.partition(":")
    return int(rowid), int(revision)


# The append-only ROWID cursor and the composite edit/retraction cursor are
# independent. Apple edit epochs can tie, so the latter is
# ``(last_revision_apple, last_revision_rowid)`` rather than a timestamp alone.
def load_state() -> dict[str, Any]:
    try:
        data = config.read_private_json(STATE_FILE)
    except FileNotFoundError:
        return {
            "last_scan_unix": 0,
            "last_rowid": 0,
            "rowid_watermark_initialized": False,
            "last_revision_apple": 0,
            "last_revision_rowid": 0,
            "revision_watermark_initialized": False,
            "unusable_response_counts": {},
        }
    except (config.PrivateFileError, UnicodeError, json.JSONDecodeError) as e:
        raise RuntimeError(f"scanner state is unreadable: {STATE_FILE.name}") from e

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
        "unusable_response_counts": _valid_unusable_counts(data.get("unusable_response_counts")),
    }


def save_state(state: dict[str, Any]) -> None:
    config.atomic_write_json(
        STATE_FILE,
        {
            "last_scan_unix": state.get("last_scan_unix", 0),
            "last_rowid": state.get("last_rowid", 0),
            "rowid_watermark_initialized": state.get(
                "rowid_watermark_initialized",
                False,
            ),
            "last_revision_apple": state.get("last_revision_apple", 0),
            "last_revision_rowid": state.get("last_revision_rowid", 0),
            "revision_watermark_initialized": state.get(
                "revision_watermark_initialized",
                bool(state.get("last_revision_apple", 0) or state.get("last_revision_rowid", 0)),
            ),
            "unusable_response_counts": _valid_unusable_counts(
                state.get("unusable_response_counts")
            ),
        },
    )


def _park_for_review(conn: sqlite3.Connection, fingerprint: str, reason: str | None = None) -> bool:
    """Mark a candidate ``needs_review``; ``False`` (with a diagnostic) if that failed."""
    try:
        _mark_action_needs_review(conn, fingerprint, reason)
    except (sqlite3.Error, RuntimeError) as e:
        print(
            f"  Could not persist manual-review status ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return False
    return True


# Scanner-written review reason for a reminder that is known not to exist.
_REMINDER_NOT_WRITTEN_REASON = "the write failed and Reminders has no such reminder"


def _looked_up_reminder(action: Action) -> tuple[bool, str | None]:
    """Ask Reminders whether ``action`` was written.

    Returns ``(answered, reminder_id)``; the id is ``None`` when Reminders
    holds no such reminder, and ``answered`` is ``False`` when it gave no
    answer, which says nothing either way.
    """
    try:
        return True, find_reminder(action)
    except ReminderLookupError as e:
        print(
            f"  Could not ask Reminders whether the reminder exists ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return False, None


def _write_reminder_once_confirmed(action: Action) -> tuple[bool | str, bool]:
    """Write a reminder, checking Reminders itself whenever a write reports failure.

    Returns ``(outcome, known_absent)``. ``outcome`` is truthy when the
    reminder exists (its id when known). A reported failure can still have
    written it, so Reminders is asked: found means written; confirmed absent
    makes one more attempt safe. ``known_absent`` says the last answer was
    "no such reminder", as opposed to no answer at all.
    """
    for attempt in (1, 2):
        try:
            outcome = process_action(action, dry_run=False)
        except Exception as e:  # noqa: BLE001  # never lose remaining actions to one bad item
            print(
                f"  Error processing action {_private_log_value(action.title)}: "
                f"{_safe_extraction_error(e)}",
                file=sys.stderr,
            )
            outcome = False
        if outcome:
            return outcome, False
        answered, existing = _looked_up_reminder(action)
        if not answered:
            return False, False
        if existing is not None:
            print("  The reminder is in Reminders despite the reported failure; recorded it.")
            return existing, False
        if attempt == 1:
            print("  Reminders has no such reminder; trying once more.")
    return False, True


def _deliver_change_action(
    conn: sqlite3.Connection,
    action: Action,
    fingerprint: str,
    *,
    dry_run: bool,
) -> tuple[int, bool]:
    """Run one plan-change delivery; returns (created_increment, failed)."""
    try:
        outcome = _apply_plan_change(conn, action, fingerprint, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001  # never lose remaining actions to one bad item
        print(
            f"  Error applying plan change ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        outcome = "failed"
    return (1 if outcome == "created" else 0, outcome == "failed")


# Share the synchronization lock with ``saidwhen.sync``. A scanner must never retain
# message text across a concurrent purge/source-deletion run and then send that
# stale text to a provider or create an external action from it.
_LOCK_FILE = config.DATA_DIR / "sync.lock"


class _RunLockBusyError(RuntimeError):
    """Raised when another sync or action run owns the maintenance lock."""


def _acquire_run_lock() -> TextIO:
    """Take the exclusive, non-blocking run lock.

    Concurrent invocations (e.g. cron overlap, manual run during cron) must
    not both extract the same burst window and create duplicate calendar
    events.

    Returns the open file descriptor. The lock is released automatically
    when the process exits or the descriptor is closed; callers should
    keep the returned object alive for the run's duration.
    """
    # Deliberately not a context manager: the descriptor must stay open for
    # the entire process run so the advisory lock remains held.
    fd = config.open_private_lock(_LOCK_FILE)
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fd.close()
        raise _RunLockBusyError from None
    return fd


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scan iMessages for actionable items")
    scan_mode = parser.add_mutually_exclusive_group()
    scan_mode.add_argument(
        "--lookback",
        type=float,
        default=None,
        help="One-off scan of the last N hours; does not advance saved state",
    )
    scan_mode.add_argument(
        "--backfill",
        type=str,
        default=None,
        metavar="EVENT_ID",
        help=(
            "Read a Calendar event and send bounded iMessage context to the "
            "model; PATCH only with --live and IMSG_ACTIONS_ENABLED=1"
        ),
    )
    scan_mode.add_argument(
        "--review-actions",
        action="store_true",
        help="List bounded uncertain action writes (content redacted by default)",
    )
    scan_mode.add_argument(
        "--resolve-action",
        metavar="CANDIDATE_KEY",
        help="Resolve one listed uncertain action after checking the target app",
    )
    write_mode = parser.add_mutually_exclusive_group()
    write_mode.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Suppress Calendar/Reminders writes (the default); model calls "
            "still occur and scanner state never advances"
        ),
    )
    write_mode.add_argument(
        "--live",
        action="store_true",
        help="Allow writes; also requires IMSG_ACTIONS_ENABLED=1",
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument(
        "--resolution",
        choices=("created", "dismissed"),
        help="Resolution for --resolve-action",
    )
    parser.add_argument(
        "--review-limit",
        type=int,
        default=25,
        help="Review rows per page (1-100; default 25)",
    )
    parser.add_argument(
        "--review-offset",
        type=int,
        default=0,
        help="Review pagination offset (default 0)",
    )
    return parser


def _busy_lock_exit_code(args: argparse.Namespace) -> int:
    """Return temp-failure for an explicit command, clean no-op for cron."""
    explicitly_requested = any(
        (
            args.live,
            args.dry_run,
            args.lookback is not None,
            args.backfill is not None,
            args.review_actions,
            args.resolve_action is not None,
        )
    )
    return 75 if explicitly_requested else 0


def _validate_cli_args(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> None:
    """Validate cross-option constraints before taking the run lock."""
    if args.lookback is not None and (not math.isfinite(args.lookback) or args.lookback <= 0):
        parser.error("--lookback must be a positive finite number of hours")
    if not 1 <= args.review_limit <= 100:
        parser.error("--review-limit must be from 1 to 100")
    if args.review_offset < 0:
        parser.error("--review-offset must be non-negative")
    # An empty value is usually an unset shell variable. Treating it as "not
    # given" would start a full scan instead of the command that was asked for.
    if args.backfill is not None and not args.backfill.strip():
        parser.error("--backfill requires an event ID")
    if args.resolve_action is not None and not args.resolve_action.strip():
        parser.error("--resolve-action requires a candidate key")
    if args.resolve_action is not None and not args.resolution:
        parser.error("--resolve-action requires --resolution")
    if args.resolution and args.resolve_action is None:
        parser.error("--resolution requires --resolve-action")
    if (args.review_actions or args.resolve_action is not None) and (args.live or args.dry_run):
        parser.error("review commands cannot be combined with --live or --dry-run")


def _resolve_dry_run(*, live_requested: bool, actions_enabled: bool) -> bool:
    """Require both the persistent and per-run gates for external writes."""
    if live_requested and not actions_enabled:
        raise ValueError("--live requires IMSG_ACTIONS_ENABLED=1")
    return not live_requested


# An outcome a person may settle: parked for review, or a write that was
# started and never confirmed. Live runs keep retrying the latter, so it is
# listed for the case where a retry can never succeed.
_REVIEWABLE_SQL = "status IN ('needs_review', 'attempting')"
_UNCONFIRMED_WRITE_REASON = "write not confirmed yet; retried by live runs"


def _list_action_reviews(*, limit: int, offset: int) -> int:
    """Print a bounded, privacy-safe page of uncertain action outcomes."""
    conn = db.get_conn()
    total = int(
        conn.execute(f"SELECT COUNT(*) FROM action_log WHERE {_REVIEWABLE_SQL}").fetchone()[0]
    )
    rows = conn.execute(
        f"""
        SELECT substr(candidate_key,1,?) AS candidate_key,
               substr(fingerprint,1,?) AS fingerprint,
               substr(action_type,1,32) AS action_type, status,
               substr(payload_json,1,?) AS payload_json,
               LENGTH(COALESCE(payload_json,''))>? AS payload_truncated,
               substr(review_reason,1,512) AS review_reason,updated_unix
        FROM action_log
        WHERE {_REVIEWABLE_SQL}
        ORDER BY updated_unix DESC, candidate_key, fingerprint
        LIMIT ? OFFSET ?
        """,
        (
            _MAX_LEDGER_KEY_CHARS,
            _MAX_LEDGER_KEY_CHARS,
            _MAX_PERSISTED_ACTION_JSON_CHARS,
            _MAX_PERSISTED_ACTION_JSON_CHARS,
            limit,
            offset,
        ),
    ).fetchall()
    if not rows:
        print("No uncertain action writes need review.")
        return 0
    print(f"Uncertain action writes ({offset + 1}-{offset + len(rows)} of {total}):")
    for row in rows:
        key = _sanitize_arg(
            str(row["candidate_key"] or row["fingerprint"]),
            max_len=_MAX_LEDGER_KEY_CHARS,
        )
        action_type = _sanitize_arg(str(row["action_type"] or "unknown"), max_len=32)
        title = "persisted payload unavailable"
        if row["payload_json"] and row["candidate_key"] and not row["payload_truncated"]:
            try:
                action = _deserialize_action_payload(
                    row["payload_json"],
                    expected_candidate_key=row["candidate_key"],
                )
                title = action.title
            except RuntimeError:
                pass
        # The stored reason is scanner-written status text (not message
        # content) and is what makes a parked row actionable at a glance.
        reason = _sanitize_arg(str(row["review_reason"] or ""), max_len=200)
        if row["status"] == "attempting":
            reason = _UNCONFIRMED_WRITE_REASON
        reason_part = f"  [{reason}]" if reason else ""
        print(
            f"  {key}  {action_type}  "
            f"{config.format_ts(float(row['updated_unix']))}  "
            f"{_private_log_value(title)}{reason_part}"
        )
    next_offset = offset + len(rows)
    if next_offset < total:
        print(f"More results remain; rerun with --review-actions --review-offset {next_offset}.")
    print(
        "After checking Calendar/Reminders, resolve one with "
        "--resolve-action KEY --resolution created|dismissed."
    )
    return 0


def _resolve_action_review(candidate_key: str, resolution: str) -> int:
    """Mark one uncertain write as manually confirmed or dismissed."""
    if resolution not in {"created", "dismissed"}:
        print("Invalid action review resolution.", file=sys.stderr)
        return 2
    if not re.fullmatch(r"[0-9a-f]{64}", candidate_key):
        print("Invalid action candidate key.", file=sys.stderr)
        return 2
    conn = db.get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            f"""
            UPDATE action_log
            SET status=?, updated_unix=?
            WHERE candidate_key=? AND {_REVIEWABLE_SQL}
            """,
            (resolution, time.time(), candidate_key),
        )
        if cursor.rowcount != 1:
            conn.rollback()
            print(
                "No matching action currently needs review.",
                file=sys.stderr,
            )
            return 1
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        print(
            f"Could not update action review ({_safe_extraction_error(e)}).",
            file=sys.stderr,
        )
        return 1
    print(f"Action review marked {resolution}: {candidate_key}")
    return 0


_DeliveryGate = Literal["deliver", "skip", "failed"]


def _gate_restatement(
    conn: sqlite3.Connection,
    action: Action,
    fingerprint: str,
) -> _DeliveryGate:
    """Keep a plan that a later message repeats from becoming a second item.

    Runs before the candidate is marked ``attempting``: a clear restatement of
    an action already created from the same chat is finalized as a duplicate,
    a partial match is parked for review, and a failed check leaves the
    candidate untouched for the next run. Nothing is written externally.
    """
    try:
        restatement = find_restatement(conn, action, fingerprint)
        if restatement is None:
            return "deliver"
        if restatement.kind == "duplicate":
            _mark_action_dismissed(conn, fingerprint, restatement.reason)
        else:
            _mark_action_needs_review(conn, fingerprint, reason=restatement.reason)
    except (sqlite3.Error, RuntimeError, ValueError) as e:
        print(
            f"  Could not settle a possible duplicate ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return "failed"
    if restatement.kind == "duplicate":
        print(f"  Skipping {_private_log_value(action.title)}: {restatement.reason}.")
    else:
        print(
            f"  Not writing {_private_log_value(action.title)}: {restatement.reason}. "
            "Run saidwhen-actions --review-actions.",
            file=sys.stderr,
        )
    return "skip"


def _preview_restatement(
    conn: sqlite3.Connection,
    action: Action,
    fingerprint: str,
    previewed: Sequence[_PriorAction],
) -> _DeliveryGate:
    """Dry-run twin of :func:`_gate_restatement`; reports and writes nothing."""
    try:
        restatement = find_restatement(conn, action, fingerprint, previewed=previewed)
    except (sqlite3.Error, ValueError) as e:
        print(
            f"  Could not check for a possible duplicate ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return "failed"
    if restatement is None:
        return "deliver"
    outcome = "skip" if restatement.kind == "duplicate" else "park for review"
    print(f"  [DRY RUN] Would {outcome} {_private_log_value(action.title)}: {restatement.reason}.")
    return "skip"


_DATE_PASSED_REASON = "its date had passed before the scan reached it"


def _today() -> date_type:
    """Return the current day in the configured time zone."""
    return datetime.fromtimestamp(time.time(), config.TZ).date()


def _date_has_passed(action: Action) -> bool:
    """Return whether the action is for a day that is over; today is not."""
    if not action.date:
        return False
    return config.parse_calendar_date(action.date) < _today()


def _overdue_reason(
    action: Action, record: _ActionRecord, queued: _QueuedAction | None
) -> str | None:
    """Say why an action comes too late to write unasked, or ``None``.

    ``queued`` is given for an action left from an earlier run. A new one can
    be late too: a scan that is days behind reads plans that are over.
    """
    if queued is None:
        overdue = _DATE_PASSED_REASON if _date_has_passed(action) else None
    elif queued.queued_unix is None:
        overdue = "no record of when it was queued"
    # ``abs``: a time far in the future is a wrong clock, not a fresh action.
    elif abs(time.time() - queued.queued_unix) > _QUEUE_MAX_AGE_DAYS * 86_400:
        overdue = f"queued for more than {_QUEUE_MAX_AGE_DAYS} days"
    else:
        overdue = "its date passed while it was queued" if _date_has_passed(action) else None
    if overdue is None:
        return None
    if record.status == "reserved":
        return f"{overdue}; it was never written"
    return f"{overdue}; an earlier attempt may have written it"


def _gate_persisted_record(
    conn: sqlite3.Connection,
    action: Action | None,
    record: _ActionRecord,
    *,
    queued: _QueuedAction | None = None,
) -> _DeliveryGate:
    """Decide whether a reserved ledger record may cross the external boundary.

    Records exist only on the live path. Only ``"deliver"`` proceeds;
    ``"skip"`` leaves the record untouched for review or finality, and
    ``"failed"`` marks the run as failed. ``queued`` is given for an action
    left from an earlier run, which must also not have waited too long.
    """
    fingerprint = record.candidate_key
    if record.status in {"created", "dismissed"}:
        title = action.title if action is not None else "persisted action"
        print(
            f"  Skipping manually finalized action ({record.status}): {_private_log_value(title)}"
        )
        return "skip"
    if record.status not in {"reserved", "attempting", "pending", "needs_review"}:
        print("  Refusing action with an unknown persisted status.", file=sys.stderr)
        return "failed"
    if action is None:
        parked = record.status == "needs_review" or _park_for_review(
            conn, fingerprint, "the stored item is unavailable or no longer valid"
        )
        print(
            "  Persisted action payload is unavailable or no longer valid; not retrying. "
            "Run saidwhen-actions --review-actions.",
            file=sys.stderr,
        )
        return "skip" if parked else "failed"
    try:
        source_is_current = _action_source_is_current(conn, action)
        if not source_is_current:
            _invalidate_action_triggers(conn, action.source_rowids)
    except (sqlite3.Error, RuntimeError, ValueError) as e:
        print(
            f"  Could not validate the action trigger revision ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return "failed"
    if not source_is_current:
        print(
            "  Trigger changed or was retracted before delivery; the stale action was not written.",
            file=sys.stderr,
        )
        return "failed"
    overdue = _overdue_reason(action, record, queued) if record.status != "needs_review" else None
    if overdue is not None:
        if record.status == "reserved":
            # A late repeat of something already written needs no review.
            restated = _gate_restatement(conn, action, fingerprint)
            if restated != "deliver":
                return restated
        print(
            f"  Not writing {_private_log_value(action.title)}: {overdue}. "
            "Run saidwhen-actions --review-actions.",
            file=sys.stderr,
        )
        return "skip" if _park_for_review(conn, fingerprint, overdue) else "failed"
    # A change to a reminder is only ever parked, so it needs nothing from Reminders.
    writes_reminder = action.type != "calendar_event" and not action.change_type
    if writes_reminder and record.status in {"attempting", "pending"}:
        # An earlier run stopped between starting this write and recording
        # its outcome. Reminders itself says which way it went.
        answered, existing = _looked_up_reminder(action)
        if not answered:
            parked = _park_for_review(conn, fingerprint)
            print(
                "  Non-idempotent action write outcome is uncertain; "
                f"not retrying {_private_log_value(action.title)}. "
                "Run saidwhen-actions --review-actions after checking Reminders.",
                file=sys.stderr,
            )
            return "skip" if parked else "failed"
        if existing is not None:
            try:
                _mark_action_created(conn, fingerprint, existing)
            except (sqlite3.Error, RuntimeError) as e:
                print(
                    f"  Could not record the confirmed reminder ({_safe_extraction_error(e)})",
                    file=sys.stderr,
                )
                return "failed"
            print(
                "  An earlier run already wrote this reminder; recorded it: "
                f"{_private_log_value(action.title)}"
            )
            return "skip"
        print(
            "  An earlier run did not write this reminder; writing it now: "
            f"{_private_log_value(action.title)}"
        )
    if record.status == "needs_review":
        print(
            f"  Action is awaiting manual review; not retrying {_private_log_value(action.title)}.",
            file=sys.stderr,
        )
        return "skip"
    restated = _gate_restatement(conn, action, fingerprint)
    if restated != "deliver":
        return restated
    if writes_reminder and not reminder_sink_ready(action):
        # Still ``reserved``: the next run delivers it once Reminders answers.
        print(
            "  Reminders cannot be reached; left queued "
            f"{_private_log_value(action.title)}. Approve the macOS prompt that lets "
            "this program control Reminders (System Settings > Privacy & Security > "
            "Automation).",
            file=sys.stderr,
        )
        return "failed"
    if record.status == "reserved":
        try:
            _mark_action_attempting(conn, fingerprint)
        except (sqlite3.Error, RuntimeError) as e:
            print(
                f"  Could not persist action-attempt state ({_safe_extraction_error(e)})",
                file=sys.stderr,
            )
            return "failed"
    return "deliver"


def _gate_preview_action(conn: sqlite3.Connection, action: Action) -> str | None:
    """Return the candidate key for a dry-run preview, or ``None`` to fail it."""
    try:
        source_is_current = _action_source_is_current(conn, action)
    except (sqlite3.Error, RuntimeError) as e:
        print(
            f"  Could not validate the action trigger revision ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return None
    if not source_is_current:
        print(
            "  Trigger changed or was retracted before preview; the stale action was skipped.",
            file=sys.stderr,
        )
        return None
    try:
        return _action_fingerprint(action)
    except ValueError as e:
        print(
            f"  Refusing action with invalid candidate identity ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return None


def _deliver_one_action(
    conn: sqlite3.Connection,
    action: Action,
    fingerprint: str,
    *,
    dry_run: bool,
) -> tuple[int, bool]:
    """Deliver one gated action; returns ``(created_increment, failed)``."""
    if action.change_type:
        return _deliver_change_action(conn, action, fingerprint, dry_run=dry_run)
    event_id = _calendar_event_id(fingerprint) if action.type == "calendar_event" else None
    succeeded: bool | str
    if action.type != "calendar_event" and not dry_run:
        # A reminder write cannot be repeated blindly, so its outcome is
        # confirmed against Reminders before anything is left for a person.
        succeeded, known_absent = _write_reminder_once_confirmed(action)
        if not succeeded:
            _park_for_review(
                conn, fingerprint, _REMINDER_NOT_WRITTEN_REASON if known_absent else None
            )
            return 0, True
    else:
        try:
            succeeded = process_action(action, dry_run=dry_run, event_id=event_id)
        except Exception as e:  # noqa: BLE001  # never lose remaining actions to one bad item
            print(
                f"  Error processing action {_private_log_value(action.title)}: "
                f"{_safe_extraction_error(e)}",
                file=sys.stderr,
            )
            succeeded = False
        if not succeeded:
            return 0, True
    if dry_run:
        return 1, False
    try:
        _mark_action_created(
            conn, fingerprint, succeeded if isinstance(succeeded, str) else event_id
        )
    except (sqlite3.Error, RuntimeError) as e:
        print(
            "  External write completed but its local status "
            f"could not be saved ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return 1, True
    return 1, False


def _deliver_record(
    conn: sqlite3.Connection,
    record: _ActionRecord,
    *,
    queued: _QueuedAction | None = None,
) -> tuple[int, bool]:
    """Gate and deliver one ledger record; returns ``(created_increment, failed)``."""
    action = record.action
    gate = _gate_persisted_record(conn, action, record, queued=queued)
    if gate != "deliver" or action is None:
        return 0, gate == "failed"
    return _deliver_one_action(conn, action, record.candidate_key, dry_run=False)


def _deliver_queued_actions() -> bool:
    """Deliver what earlier live runs accepted but could not write.

    The watermark moves on once a trigger's candidates are frozen, so this is
    the only path that retries them. Every gate of a first delivery applies
    again, and an overdue action is parked. Returns whether any failed; one
    that fails never stops the others.
    """
    # No model call here: they are budgeted for this run's extraction. A
    # queued plan change that would need a tie-break parks for review.
    _reset_run_request_budget(runtime_seconds=0)
    conn = db.get_conn()
    try:
        queued = _queued_actions(conn, limit=_QUEUED_ACTIONS_PER_RUN)
    except sqlite3.Error as e:
        print(f"  Could not read queued actions ({_safe_extraction_error(e)})", file=sys.stderr)
        return True
    if not queued:
        return False
    print(f"Retrying {len(queued)} action(s) queued by earlier runs...")
    any_failed = False
    for item in queued:
        try:
            record = _load_action_record(conn, item.candidate_key)
            if record is None:
                raise RuntimeError("queued action record was not found")
            _created, failed = _deliver_record(conn, record, queued=item)
        except (sqlite3.Error, OSError, RuntimeError, ValueError) as e:
            print(
                f"  Could not retry a queued action ({_safe_extraction_error(e)})", file=sys.stderr
            )
            failed = True
        if not failed:
            continue
        any_failed = True
        try:
            _note_delivery_failure(conn, item.candidate_key)
        except sqlite3.Error as e:
            print(f"  Could not requeue an action ({_safe_extraction_error(e)})", file=sys.stderr)
    return any_failed


def _deliver_actions(
    actions: list[Action],
    *,
    dry_run: bool,
    trigger_rowids: Sequence[int] = (),
    authoritative_refresh_rowids: Sequence[int] = (),
    trigger_revisions: Mapping[int, int] | None = None,
) -> bool:
    """Deliver actions and return whether any delivery failed.

    Live runs atomically freeze every trigger's complete accepted candidate
    list before the first external call. Retries ignore changed model output
    and replay that exact snapshot, including an authoritative empty result.
    """
    action_conn = db.get_conn()
    queued: list[tuple[Action | None, _ActionRecord | None]]
    if dry_run:
        queued = [(action, None) for action in actions]
    else:
        try:
            reservation = _reserve_action_batches(
                action_conn,
                actions,
                trigger_rowids,
                authoritative_refresh_rowids,
                trigger_revisions,
            )
        except (sqlite3.Error, RuntimeError, ValueError) as e:
            print(
                f"  Could not safely reserve action snapshot ({_safe_extraction_error(e)})",
                file=sys.stderr,
            )
            return True
        queued = [
            (
                record.action,
                record,
            )
            for record in reservation.records
        ]

    if not queued:
        print("No actionable items found.")
        return False

    print(f"Found {len(queued)} actionable item(s):")
    created = 0
    action_failed = False
    # A dry run reserves nothing, so earlier previews stand in for the ledger
    # rows a live run would compare later candidates against.
    previewed: list[_PriorAction] = []
    for action, record in queued:
        if record is not None:
            increment, failed = _deliver_record(action_conn, record)
            created += increment
            action_failed = action_failed or failed
            continue
        fingerprint = _gate_preview_action(action_conn, action) if action is not None else None
        if fingerprint is None or action is None:
            action_failed = True
            continue
        gate = _preview_restatement(action_conn, action, fingerprint, previewed)
        if gate != "deliver":
            action_failed = action_failed or gate == "failed"
            continue
        if _date_has_passed(action):
            print(
                f"  [DRY RUN] Would park for review {_private_log_value(action.title)}: "
                f"{_DATE_PASSED_REASON}."
            )
            continue
        increment, failed = _deliver_one_action(action_conn, action, fingerprint, dry_run=True)
        created += increment
        action_failed = action_failed or failed
        if increment and not failed:
            prior = prior_from_action(action_conn, fingerprint, action)
            if prior is not None:
                previewed.append(prior)
    verb = "Would create" if dry_run else "Created"
    print(f"\n{verb} {created}/{len(queued)} items.")
    return action_failed


def _prepare_scan_revisions(
    revisions: Sequence[_MessageRevision],
    *,
    dry_run: bool,
) -> bool:
    """Invalidate stale local snapshots, returning whether it was safe."""
    if not revisions or dry_run:
        return True
    try:
        conn = db.get_conn()
        stale_rowids: list[int] = []
        for revision in revisions:
            snapshot = conn.execute(
                """
                SELECT candidate_keys_json
                FROM action_extraction_batches
                WHERE trigger_rowid = ?
                """,
                (revision.rowid,),
            ).fetchone()
            if revision.retracted or snapshot is None:
                stale_rowids.append(revision.rowid)
                continue
            decoded = _decode_action_snapshot(snapshot["candidate_keys_json"])
            if decoded.source_revision != revision.revision_apple:
                stale_rowids.append(revision.rowid)
        _invalidate_action_triggers(conn, stale_rowids)
    except (sqlite3.Error, RuntimeError, ValueError) as e:
        print(
            "Action revision state could not be updated safely "
            f"({_safe_extraction_error(e)}); watermarks not advanced.",
            file=sys.stderr,
        )
        return False
    return True


def _triggers_to_extract(
    messages: Sequence[dict[str, Any]],
    *,
    retire_stale: bool,
) -> list[dict[str, Any]] | None:
    """Return the messages whose answer is not frozen for their current revision.

    The others need no model call: the ledger decides what happens to their
    candidates, and another answer would be ignored. ``retire_stale`` clears
    a snapshot of an earlier revision so that a new answer can be frozen.
    ``None`` means the ledger could not be read or updated safely.
    """
    try:
        conn = db.get_conn()
        settled, stale = _frozen_triggers(
            conn, {message["rowid"]: _message_revision(message) for message in messages}
        )
        if retire_stale:
            _invalidate_action_triggers(conn, sorted(stale))
    except (sqlite3.Error, RuntimeError, ValueError) as e:
        print(
            "Action extraction state could not be read safely "
            f"({_safe_extraction_error(e)}); watermarks not advanced.",
            file=sys.stderr,
        )
        return None
    return [message for message in messages if message["rowid"] not in settled]


def _settle_unusable_triggers(
    state: dict[str, Any],
    messages: Sequence[Mapping[str, Any]],
    outcome: ExtractionOutcome,
    *,
    extraction_failed: bool,
) -> bool:
    """Count consecutive unusable model answers and park exhausted triggers.

    A trigger is asked again until ``_MAX_UNUSABLE_RESPONSE_RUNS`` answers in
    a row could not be used, then parked as a review-only ledger row. A usable
    answer clears its count; a run that got no answer for it leaves the count
    alone. Returns the extraction failure status that remains: it clears only
    when unusable answers were the run's sole failures and every one of them
    is now parked.
    """
    previous = _valid_unusable_counts(state.get("unusable_response_counts"))
    counts: dict[str, int] = {}
    exhausted: dict[int, int] = {}
    reasons: dict[int, str] = {}
    unusable = dict.fromkeys(outcome.unusable_trigger_rowids)
    try:
        by_rowid = {message["rowid"]: message for message in messages}
        for rowid in unusable:
            message = by_rowid[rowid]
            revision = _message_revision(message)
            key = f"{rowid}:{revision}"
            count = previous.get(key, 0) + 1
            if count < _MAX_UNUSABLE_RESPONSE_RUNS:
                counts[key] = count
                continue
            exhausted[rowid] = revision
            reasons[rowid] = (
                f"the model gave no usable answer {_MAX_UNUSABLE_RESPONSE_RUNS} times; "
                f"message sent {config.format_ts(float(message['date_unix']))}"
            )
        if exhausted:
            _park_unextracted_triggers(db.get_conn(), exhausted, reasons)
            print(
                f"Parked {len(exhausted)} message(s) for manual review after "
                f"{_MAX_UNUSABLE_RESPONSE_RUNS} unusable model answers. "
                "Run saidwhen-actions --review-actions.",
                file=sys.stderr,
            )
    except (sqlite3.Error, RuntimeError, ValueError, KeyError, TypeError) as e:
        print(
            f"  Could not settle unusable model answers ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return True
    unsettled = bool(counts)
    answered = {*outcome.answered_trigger_rowids, *unusable}
    counts |= {key: count for key, count in previous.items() if _count_key(key)[0] not in answered}
    if counts != previous:
        state["unusable_response_counts"] = counts
        save_state(state)
    return unsettled or (extraction_failed and not outcome.only_unusable_answers)


@dataclass(slots=True, frozen=True)
class _ScanWindow:
    """Boundary inputs for one scan, derived from saved state and CLI args."""

    since_unix: float
    since_rowid: int
    since_revision_apple: int
    since_revision_rowid: int
    revision_initialized: bool
    rowid_initialized: bool
    effective_lookback: float | None

    @property
    def description(self) -> str:
        if self.effective_lookback is not None:
            return f"last {self.effective_lookback:g}h"
        if self.rowid_initialized:
            return f"since rowid {self.since_rowid}"
        return (
            f"since {datetime.fromtimestamp(self.since_unix, config.TZ).strftime('%Y-%m-%d %H:%M')}"
        )


def _scan_window(state: Mapping[str, Any], lookback_hours: float | None) -> _ScanWindow:
    """Resolve the scan boundary, honoring the first-run seed."""
    since_unix = state.get("last_scan_unix", 0)
    since_rowid = state.get("last_rowid", 0)
    rowid_initialized = state.get(
        "rowid_watermark_initialized",
        since_rowid > 0,
    )
    effective_lookback = lookback_hours
    # First run: seed from the last 24 hours, then establish watermarks.
    if since_unix == 0 and not rowid_initialized and effective_lookback is None:
        effective_lookback = 24.0
    return _ScanWindow(
        since_unix=since_unix,
        since_rowid=since_rowid,
        since_revision_apple=state.get("last_revision_apple", 0),
        since_revision_rowid=state.get("last_revision_rowid", 0),
        revision_initialized=state.get("revision_watermark_initialized", False),
        rowid_initialized=rowid_initialized,
        effective_lookback=effective_lookback,
    )


def _advance_watermarks(
    state: dict[str, Any],
    *,
    since_rowid: int,
    scan_metadata: _ActionScanMetadata,
    max_message_rowid: int | None,
    seed_revision_cursor: bool,
) -> None:
    """Checkpoint the composite revision cursor or the append-only ROWID cursor."""
    state["last_scan_unix"] = time.time()
    revisions = scan_metadata.revisions
    if revisions:
        last_revision = revisions[-1]
        state["last_revision_apple"] = last_revision.revision_apple
        state["last_revision_rowid"] = last_revision.rowid
        state["revision_watermark_initialized"] = True
    else:
        state["last_rowid"] = max(
            since_rowid,
            scan_metadata.observed_max_rowid if max_message_rowid is None else max_message_rowid,
        )
        state["rowid_watermark_initialized"] = True
    if seed_revision_cursor:
        # Fresh and pre-revision state files must not treat years-old edits or
        # retractions as newly actionable. Seeding to the same SQLite
        # snapshot's maximum revision skips that backlog; a later edit
        # remains eligible.
        state["last_revision_apple"] = scan_metadata.observed_max_revision_apple
        state["last_revision_rowid"] = scan_metadata.observed_max_revision_rowid
        state["revision_watermark_initialized"] = True
    # A message behind both cursors is settled or gone, so nothing will clear
    # its count later.
    passed = (state.get("last_revision_apple", 0), state.get("last_revision_rowid", 0))
    state["unusable_response_counts"] = {
        key: count
        for key, count in _valid_unusable_counts(state.get("unusable_response_counts")).items()
        for rowid, revision in (_count_key(key),)
        if rowid > state.get("last_rowid", 0) or (revision, rowid) > passed
    }
    save_state(state)


def _print_message_preview(messages: Sequence[Mapping[str, Any]]) -> None:
    """Verbose, content-opt-in preview of the first few triggers."""
    for m in messages[:10]:
        preview = _private_log_value(
            f"[{m['date_str']}] {m['sender']}: {m['text']}",
            max_len=1_000,
        )
        print(f"  {preview}")
    if len(messages) > 10:
        print(f"  ... and {len(messages) - 10} more")


def _run_review_command(args: argparse.Namespace) -> int | None:
    """Run a local, model-free review command; ``None`` when none was requested."""
    if args.review_actions:
        return _list_action_reviews(
            limit=args.review_limit,
            offset=args.review_offset,
        )
    if args.resolve_action is not None:
        # ``_validate_cli_args`` already required ``--resolution``.
        return _resolve_action_review(args.resolve_action, args.resolution)
    return None


def _extract_and_deliver(
    state: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    dry_run: bool,
    skip_advance: bool,
    refreshed: bool,
) -> tuple[bool, bool]:
    """Extract and deliver from ``messages``; returns ``(settled, failed)``.

    ``settled`` means every message's answer is frozen, so the watermark may
    pass them. ``failed`` also covers a delivery that failed after that, which
    a later run retries from the ledger.
    """
    try:
        burst_list = _build_bursts_with_context(messages)
    except (sqlite3.Error, RuntimeError, ValueError) as e:
        print(
            "Action context could not be read safely "
            f"({_safe_extraction_error(e)}); watermarks not advanced.",
            file=sys.stderr,
        )
        return False, True
    outcome = ExtractionOutcome()
    actions = extract_actions(burst_list, outcome=outcome)
    extraction_failed = outcome.failed
    if not skip_advance:
        extraction_failed = _settle_unusable_triggers(
            state,
            messages,
            outcome,
            extraction_failed=extraction_failed,
        )
    if extraction_failed and not dry_run:
        # Do not freeze a partial model response: failed chunks could otherwise
        # be recorded as authoritative empty snapshots and skipped forever.
        print(
            "At least one extraction batch failed; no live actions were delivered.",
            file=sys.stderr,
        )
        return False, True
    rowids = [message["rowid"] for message in messages]
    revisions = {message["rowid"]: _message_revision(message) for message in messages}
    delivery_failed = _deliver_actions(
        actions,
        dry_run=dry_run,
        trigger_rowids=rowids,
        authoritative_refresh_rowids=rowids if refreshed else (),
        trigger_revisions=revisions,
    )
    if dry_run:
        return False, extraction_failed or delivery_failed
    settled = _triggers_to_extract(messages, retire_stale=False) == []
    return settled, delivery_failed or not settled


def _run_scan(args: argparse.Namespace, *, dry_run: bool) -> int:
    """Retry queued actions, then scan new and edited messages; returns the exit code."""
    try:
        state = load_state()
    except RuntimeError as e:
        print(f"Cannot scan safely: {e}", file=sys.stderr)
        return 2
    queue_failed = False if dry_run else _deliver_queued_actions()
    window = _scan_window(state, args.lookback)
    explicit_lookback = args.lookback is not None
    seed_revision_cursor = not window.revision_initialized
    print(f"Scanning messages ({window.description})...")

    messages, scan_metadata = fetch_new_messages(
        window.since_unix,
        window.since_rowid,
        window.effective_lookback,
        since_revision_apple=window.since_revision_apple,
        since_revision_rowid=window.since_revision_rowid,
        scan_revisions=window.revision_initialized,
        use_rowid_watermark=window.rowid_initialized,
    )
    revisions = scan_metadata.revisions
    skip_advance = explicit_lookback or dry_run

    if not _prepare_scan_revisions(revisions, dry_run=dry_run):
        return 1

    # The watermark passes a message once its answer is frozen, even if a
    # delivery then fails: that is retried from the ledger, so one stuck item
    # neither holds up later messages nor has this one sent again.
    settled, scan_failed = True, False
    if not messages:
        if revisions:
            print(f"Processed {len(revisions)} non-actionable message edit/retraction revision(s).")
        else:
            print("No new messages to scan.")
    else:
        print(f"Found {len(messages)} new incoming messages")
        if args.verbose:
            _print_message_preview(messages)
        unread = _triggers_to_extract(messages, retire_stale=not dry_run)
        if unread is None:
            return 1
        if unread:
            print("Analyzing for actionable items...")
            settled, scan_failed = _extract_and_deliver(
                state,
                unread,
                dry_run=dry_run,
                skip_advance=skip_advance,
                refreshed=bool(revisions),
            )
        else:
            print("All of them were analyzed by an earlier run.")

    if settled and not skip_advance:
        _advance_watermarks(
            state,
            since_rowid=window.since_rowid,
            scan_metadata=scan_metadata,
            max_message_rowid=max((m["rowid"] for m in messages), default=None),
            seed_revision_cursor=seed_revision_cursor,
        )
    elif messages:
        # A one-off ``--lookback`` leaves the watermarks alone so that the
        # range it skipped stays scannable.
        if dry_run:
            reason = "dry-run preview"
        elif explicit_lookback:
            reason = "one-off --lookback scan"
        else:
            reason = "action extraction failed"
        print(f"({reason}; watermarks not advanced so messages can be retried)", file=sys.stderr)
    return 1 if queue_failed or scan_failed else 0


def main() -> int:
    """Run the action-scanner CLI and return its exit code."""
    config.harden_umask()

    parser = _build_parser()
    args = parser.parse_args()
    _validate_cli_args(parser, args)
    try:
        _lock = _acquire_run_lock()
    except _RunLockBusyError:
        print(
            "Another sync or saidwhen-actions run is in progress; no work was performed.",
            file=sys.stderr,
        )
        return _busy_lock_exit_code(args)
    review_result = _run_review_command(args)
    if review_result is not None:
        return review_result
    try:
        dry_run = _resolve_dry_run(
            live_requested=args.live,
            actions_enabled=config.ACTIONS_ENABLED,
        )
    except ValueError as e:
        parser.error(str(e))
    if not config.ACTIONS_ENABLED:
        print(
            "Action extraction is off. It sends message text to the model provider, "
            "so it runs only when IMSG_ACTIONS_ENABLED=1 is set. Without --live it "
            "still writes nothing to Calendar or Reminders.",
            file=sys.stderr,
        )
        return 2
    if dry_run:
        print(
            "  [dry run] No Calendar or Reminders writes, but extraction still "
            "sends message text to the model provider. Add --live to write.",
            file=sys.stderr,
        )

    if args.backfill is not None:
        return backfill_event(args.backfill, dry_run=dry_run)

    return _run_scan(args, dry_run=dry_run)


def _entrypoint() -> int:
    """CLI boundary that never emits private paths/provider payloads."""
    try:
        try:
            return main()
        except KeyboardInterrupt:
            print("ERROR: action scan interrupted.", file=sys.stderr)
            return 130
        except Exception as error:  # noqa: BLE001  # CLI boundary; message never leaks private data
            print(
                f"ERROR: {type(error).__name__}: action scan failed. "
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
