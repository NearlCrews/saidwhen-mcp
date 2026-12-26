"""Calendar and Reminders sinks plus the notes/title formatting they share.

Both sinks consume an already-validated :class:`Action`. Calendar writes use
deterministic event IDs and private origin properties; Reminders are written
by a fixed AppleScript run with the built-in ``osascript``, or by
``remindctl`` when it is installed and the reminder has a place to geofence.
Model text is sanitized, origin tagged, and length-budgeted before it reaches
either synced surface.
"""

from __future__ import annotations

import functools
import html
import re
import shutil
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date as date_type
from datetime import datetime, timedelta
from typing import Any

from googleapiclient.errors import HttpError

from saidwhen import config
from saidwhen.actions.extraction import Action, _calendar_event_datetimes, _parse_action_date
from saidwhen.actions.ledger import _unclaimed_reminder
from saidwhen.actions.text import (
    _UNTRUSTED_NOTE_PREFIX,
    _calendar_text,
    _calendar_title,
    _private_log_value,
    _safe_extraction_error,
    _sanitize_arg,
    _sanitize_origin_component,
    _tagged_title,
)
from saidwhen.integrations import bounded_subprocess, google_api
from saidwhen.store import bursts, db

_REMINDER_TOOL_MAX_OUTPUT_BYTES = 64 * 1024
_REMINDER_TOOL_TIMEOUT_SECONDS = 10
_OSASCRIPT = "/usr/bin/osascript"
# The Reminders scripting dictionary: 0 is no priority, 1-4 high, 5 medium,
# 6-9 low.
_APPLESCRIPT_PRIORITY = {"none": "0", "high": "1", "medium": "5", "low": "9"}
# Arguments of ``_ADD_REMINDER_SCRIPT``, in order. Every value reaches the
# script as data through ``argv``; nothing is spliced into its source. An
# empty list means the default list, and an empty year means no due date. The
# date is built field by field because AppleScript parses date text by the
# user's locale.
_ADD_REMINDER_ARGUMENTS = (
    "title",
    "notes",
    "list",
    "priority",
    "year",
    "month",
    "day",
    "seconds",
)
_ADD_REMINDER_SCRIPT = """\
on run argv
    set {theTitle, theNotes, listName, thePriority, dueYear, dueMonth, dueDay, dueSeconds} to argv
    with timeout of 8 seconds
        tell application "Reminders"
            if listName is "" then
                set targetList to default list
            else
                set targetList to list listName
            end if
            set props to {name:theTitle, body:theNotes, priority:(thePriority as integer)}
            if dueYear is not "" then
                set dueDate to current date
                set hours of dueDate to 12
                set minutes of dueDate to 0
                set seconds of dueDate to 0
                set day of dueDate to 1
                set year of dueDate to dueYear as integer
                set month of dueDate to dueMonth as integer
                set day of dueDate to dueDay as integer
                if dueSeconds is "" then
                    set props to props & {allday due date:dueDate}
                else
                    set totalSecs to dueSeconds as integer
                    set hours of dueDate to (totalSecs div 3600)
                    set minutes of dueDate to ((totalSecs mod 3600) div 60)
                    set seconds of dueDate to (totalSecs mod 60)
                    set props to props & {due date:dueDate}
                end if
            end if
            return id of (make new reminder at end of targetList with properties props)
        end tell
    end timeout
end run
"""
# Finds the reminders this project wrote for one action: the exact title, and
# notes that begin with one of the given heads (see ``_notes_heads``). Prints
# one id per line, or nothing when there is none.
_FIND_REMINDER_SCRIPT = """\
on run argv
    set theTitle to item 1 of argv
    set notesHeads to rest of argv
    set headCount to count of notesHeads
    set foundIds to {}
    with timeout of 25 seconds
        tell application "Reminders"
            repeat with candidate in (reminders whose name is theTitle)
                try
                    set theNotes to body of candidate
                    repeat with i from 1 to headCount
                        if theNotes starts with (item i of notesHeads) then
                            set end of foundIds to (id of candidate)
                            exit repeat
                        end if
                    end repeat
                end try
            end repeat
        end tell
    end timeout
    set AppleScript's text item delimiters to linefeed
    return foundIds as text
end run
"""
# Looking through every reminder takes seconds, so the lookup gets longer
# than a write. It runs only when a write's outcome is unknown.
_REMINDER_LOOKUP_TIMEOUT_SECONDS = 30
_REMINDER_ID_RE = re.compile(r"x-apple-reminder://[0-9A-Fa-f-]{36}")
_REMINDERS_PROBE_SCRIPT = """\
with timeout of 8 seconds
    tell application "Reminders" to count lists
end timeout
"""


def _display_sender(handle: str) -> str:
    """Resolve a sender handle to its mirror contact display name.

    Titles show the human name; the raw handle stays in the notes'
    provenance and in the candidate identity (names may change, handles
    are stable). Unresolved handles fall back to themselves; never guess.
    """
    if not handle:
        return handle
    try:
        names = db.get_contact_names(db.get_conn(), [handle])
    except sqlite3.Error:
        return handle
    return names.get(handle, handle) or handle


def _action_source_identity(action: Action) -> tuple[str, str]:
    """Return the bounded ``(display_name, handle)`` origin pair for an action.

    Extracted actions carry both: ``sender`` is the mirror display name and
    ``sender_handle`` the trigger's address. Legacy/manual actions carry one
    identity string in ``sender``; it is treated as the handle and resolved
    through the mirror so older ledger payloads keep rendering a name.
    """
    if action.sender_handle:
        handle = _sanitize_arg(action.sender_handle, max_len=80)
        name = _sanitize_arg(action.sender, max_len=80)
    else:
        handle = _sanitize_arg(action.sender, max_len=80)
        name = _sanitize_arg(_display_sender(action.sender), max_len=80)
    return name, handle


def _fit_tail_lines(lines: list[str], budget: int) -> list[str]:
    """Drop the oldest lines until the newline-joined block fits ``budget`` characters."""
    kept = list(lines)
    while kept and len("\n".join(kept)) > budget:
        kept.pop(0)
    return kept


def _backref_head(stamp: str) -> str:
    """Start of every back-reference: fixed by the trigger message alone."""
    return f"From iMessage conversation on {stamp}"


def _action_excerpt_and_backref(trigger_rowid: int | None) -> tuple[str, str]:
    """Mirror-derived conversation excerpt (opt-in) plus a chat back-reference.

    The excerpt is assembled from authoritative mirror rows, never from model
    output, so quotes cannot be fabricated. Each component is sanitized
    individually with newlines collapsed, and sender names cannot emit
    ``[``/``]`` — a message body cannot forge an extra excerpt line.
    A missing trigger row, or one whose date is missing or cannot be
    represented, yields empty results, never a failure.
    """
    if trigger_rowid is None:
        return "", ""
    conn = db.get_conn()
    trigger = conn.execute(
        f"SELECT chat_id,date_unix,substr(sender_handle,1,512) AS sender_handle,"
        f"is_from_me,substr(text,1,{config.ACTION_MAX_MESSAGE_BYTES + 1}) AS text "
        "FROM messages WHERE rowid=?",
        (trigger_rowid,),
    ).fetchone()
    if trigger is None or trigger["chat_id"] is None or trigger["date_unix"] is None:
        return "", ""
    try:
        trigger_ts = float(trigger["date_unix"])
        stamp = datetime.fromtimestamp(trigger_ts, config.TZ).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError, TypeError):
        # A row mirrored by an earlier version with a date no calendar holds.
        return "", ""
    if config.ACTION_EXCERPT_MAX_MESSAGES <= 0:
        return "", f"{_backref_head(stamp)}."

    context = bursts.fetch_burst_context(trigger["chat_id"], trigger_ts)
    # Context rows already carry display names from one batched lookup.
    rows: list[dict[str, Any]] = [
        {
            "name": str(m.get("sender") or ""),
            "handle": str(m.get("sender_handle") or ""),
            "is_from_me": (bool(m["is_from_me"]) if "is_from_me" in m else m.get("sender") == "Me"),
            "text": str(m.get("text") or ""),
            "date_unix": float(m.get("date_unix") or 0.0),
        }
        for m in context
    ]
    rows.append(
        {
            "name": _display_sender(str(trigger["sender_handle"] or "")),
            "handle": str(trigger["sender_handle"] or ""),
            "is_from_me": bool(trigger["is_from_me"]),
            "text": str(trigger["text"] or ""),
            "date_unix": trigger_ts,
        }
    )
    rows = rows[-config.ACTION_EXCERPT_MAX_MESSAGES :]
    lines: list[str] = []
    for message in rows:
        line_stamp = datetime.fromtimestamp(message["date_unix"], config.TZ).strftime("%H:%M")
        if message["is_from_me"]:
            name = "Me"
        else:
            name = _sanitize_origin_component(message["name"], max_len=40) or "Unknown"
            if name.casefold() == "me":
                name = _sanitize_origin_component(message["handle"], max_len=40) or "Unknown"
        text = config.sanitize_untrusted_display(
            message["text"],
            max_chars=200,
            preserve_newlines=False,
        )
        lines.append(f"[{line_stamp}] {name}: {text}")
    lines = _fit_tail_lines(lines, config.ACTION_EXCERPT_MAX_CHARS)
    span_start = datetime.fromtimestamp(rows[0]["date_unix"], config.TZ).strftime("%H:%M")
    backref = f"{_backref_head(stamp)} ({len(rows)} messages, {span_start}–{stamp[-5:]})."
    return "\n".join(lines), backref


def _assemble_notes(
    description: str,
    sender: str,
    *,
    excerpt: str = "",
    backref: str = "",
) -> str:
    """Budgeted delivery notes: provenance and back-reference never truncate.

    Mirrors ``_tagged_title``'s reserve-the-prefix budget math. The excerpt
    block arrives pre-sanitized per component and is appended with real
    newlines; it must not be re-sanitized here in newline-collapsing mode.
    """
    safe_sender = _sanitize_origin_component(sender)
    origin = f" (From: {safe_sender})" if safe_sender else ""
    backref_part = f" {_sanitize_arg(backref, max_len=120)}" if backref else ""
    reserved = len(_UNTRUSTED_NOTE_PREFIX) + len(backref_part) + len(origin)
    body = _sanitize_arg(description, max_len=max(1, 2000 - reserved))
    head = f"{_UNTRUSTED_NOTE_PREFIX}{body}{backref_part}{origin}"
    if not excerpt:
        return head
    lines = _fit_tail_lines(excerpt.split("\n"), 2000 - len(head) - 1)
    if not lines:
        return head
    return head + "\n" + "\n".join(lines)


_BACKREF_HEAD_RE = re.compile(re.escape(_backref_head("")) + r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")


def _notes_heads(action: Action, description: str, sender: str, backref: str) -> tuple[str, ...]:
    """Return how the notes of this reminder can begin, whenever it was written.

    A message that is mirrored late changes the excerpt and the message count
    and time span before it, so a head ends at the conversation's time.
    ``description`` says where the reminder is unless ``remindctl`` geofenced
    it, and ``remindctl`` can come or go between the write and the lookup, so
    a reminder with a place has two heads.
    """
    described = [description]
    geofence = _reminder_geofence(action)
    if geofence:
        described.append(_with_place(description, geofence))
    stamped = _BACKREF_HEAD_RE.match(backref)
    if stamped is None:
        return tuple(_assemble_notes(text, sender) for text in described)
    return tuple(_assemble_notes(text, "", backref=stamped.group()) for text in described)


def _with_place(description: str, place: str) -> str:
    """Keep a venue readable in the notes of a reminder without a geofence."""
    return f"{description} (Place: {place})"


def _assemble_calendar_notes(
    description: str,
    sender: str,
    *,
    display_sender: str = "",
    excerpt: str = "",
    backref: str = "",
) -> str:
    """Readable, bounded sections with the source and safety label preserved."""
    sections = [_UNTRUSTED_NOTE_PREFIX.strip()]
    details = _calendar_text(description, max_len=500)
    if details:
        sections.append(f"Details\n{details}")

    safe_sender = _sanitize_origin_component(sender)
    safe_name = _sanitize_origin_component(display_sender)
    contact = safe_name or safe_sender
    if safe_name and safe_sender and safe_name != safe_sender:
        contact = f"{safe_name} ({safe_sender})"
    # Both identity components are already bounded to 80 plain-text chars.
    # Reserve their full escaped form so a name containing many ampersands
    # cannot push the original handle out of the Source section.
    source = [html.escape(contact, quote=False), _calendar_text(backref, max_len=120)]
    source_text = "\n".join(part for part in source if part)
    if source_text:
        sections.append(f"Source\n{source_text}")

    notes = "\n\n".join(sections)
    if excerpt:
        heading = "\n\nConversation excerpt\n"
        remaining = 2000 - len(notes) - len(heading)
        # These are code-built speaker lines. Escape each whole line, keeping
        # the most recent complete messages when the encoded budget is tight.
        lines = _fit_tail_lines(
            [html.escape(line, quote=False) for line in excerpt.split("\n") if line],
            remaining,
        )
        if lines:
            notes += heading + "\n".join(lines)
    return notes


def _calendar_origin_properties(event: Mapping[str, Any]) -> Mapping[str, Any]:
    """Read the versioned origin marker; malformed/unknown metadata fails closed."""
    extended = event.get("extendedProperties")
    private = extended.get("private") if isinstance(extended, Mapping) else None
    if not isinstance(private, Mapping) or private.get("imessage_search") != "1":
        return {}
    return private


class _CalendarNotConfiguredError(RuntimeError):
    """No Google Calendar ID is configured for live Calendar API calls."""


def _calendar_id() -> str:
    """Return the configured Calendar ID or raise before any API call.

    An empty ID would build a malformed events path whose errors (a 404 in
    particular) could be misread as facts about the target event.
    """
    if not config.CALENDAR_ID:
        raise _CalendarNotConfiguredError("IMSG_CALENDAR_ID not configured (set in .env)")
    return config.CALENDAR_ID


def create_calendar_event(
    action: Action,
    *,
    dry_run: bool = False,
    event_id: str | None = None,
) -> bool:
    """Create a Google Calendar event."""
    title = _calendar_title(action.title)
    date = action.date
    start_time = action.time
    end_time = action.end_time
    description = _sanitize_arg(action.description, max_len=2000)
    display_sender, sender = _action_source_identity(action)
    log_detail = _private_log_value(
        f"{title} on {date or 'no date'}" + (f" at {start_time}" if start_time else "")
    )

    if not date:
        print(f"  Skipping calendar event: {log_detail} -- no date")
        return False

    excerpt, backref = _action_excerpt_and_backref(action.trigger_rowid)
    desc_full = _assemble_calendar_notes(
        description, sender, display_sender=display_sender, excerpt=excerpt, backref=backref
    )

    try:
        timed = _calendar_event_datetimes(date, start_time, end_time)
    except ValueError as e:
        print(
            f"  Skipping calendar event {log_detail}: invalid date/time "
            f"({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return False

    # Build the Calendar API Event resource. Timed events use ``dateTime``
    # + ``timeZone``; all-day events use ``date`` (the API does the right
    # thing across DST automatically).
    if timed is not None:
        start_dt, end_dt = timed
        event_body = {
            "summary": title,
            "description": desc_full,
            "start": {
                "dateTime": start_dt.isoformat(),
                "timeZone": config.TIMEZONE,
            },
            "end": {"dateTime": end_dt.isoformat(), "timeZone": config.TIMEZONE},
        }
    else:
        end_date = (config.parse_calendar_date(date) + timedelta(days=1)).strftime("%Y-%m-%d")
        event_body = {
            "summary": title,
            "description": desc_full,
            "start": {"date": date},
            "end": {"date": end_date},
        }
    if action.location:
        event_body["location"] = _sanitize_arg(action.location, max_len=120)
    # Private properties retain the stable source handle without crowding the
    # title. They supplement the local ledger and deterministic ID, never
    # replace it.
    # The key names are stored on events already written to Calendar and are how
    # later runs recognize them, so they are a stable format: do not rename them
    # with the project.
    event_body["extendedProperties"] = {
        "private": {"imessage_search": "1", "imessage_sender": sender}
    }
    # Notification lead times: an hour's warning for timed events; the prior
    # evening (18:00 = 360 minutes before local midnight) for all-day ones.
    event_body["reminders"] = {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": 60 if timed is not None else 360}],
    }
    if event_id:
        event_body["id"] = event_id

    if dry_run:
        print(f"  [DRY RUN] Calendar: {log_detail}")
        return True

    try:
        calendar_id = _calendar_id()
    except _CalendarNotConfiguredError as e:
        print(f"  Skipping calendar event: {e}", file=sys.stderr)
        return False

    try:
        service = google_api.get_calendar_service(interactive=False)
        service.events().insert(
            calendarId=calendar_id,
            body=event_body,
        ).execute()
        print(f"  Created calendar event: {log_detail}")
        return True
    except google_api.API_CALL_ERRORS as e:
        if isinstance(e, HttpError) and getattr(e.resp, "status", None) == 409:
            # Calendar event IDs are deterministic. A conflict therefore
            # means a prior run completed the same insert before crashing.
            return True
        print(
            f"  Error creating calendar event {log_detail}: {_safe_extraction_error(e)}",
            file=sys.stderr,
        )
        return False


class ReminderLookupError(RuntimeError):
    """Reminders could not say whether a reminder exists."""


@dataclass(frozen=True, slots=True)
class _ReminderContent:
    """What one action becomes in Reminders, and how it is written."""

    title: str
    notes: str
    # How the notes of an earlier write of this reminder can begin.
    notes_heads: tuple[str, ...]
    priority: str
    due_day: date_type | None
    due_seconds: int | None
    list_name: str
    # The venue to geofence through ``remindctl``; empty for AppleScript.
    geofence: str

    @property
    def log_detail(self) -> str:
        due = f" due {self.due_day.isoformat()}" if self.due_day else ""
        return _private_log_value(self.title + due)

    def command(self) -> list[str]:
        """Return the helper command that writes this reminder."""
        if not self.geofence:
            return _osascript_argv(
                self.title,
                due_day=self.due_day,
                due_seconds=self.due_seconds,
                notes=self.notes,
                priority=self.priority,
                list_name=self.list_name,
            )
        due = self.due_day.isoformat() if self.due_day else None
        if due and self.due_seconds is not None:
            due += f" {self.due_seconds // 3600:02d}:{self.due_seconds % 3600 // 60:02d}"
        return _remindctl_argv(
            self.title,
            due=due,
            notes=self.notes,
            priority=self.priority,
            list_name=self.list_name,
            geofence=self.geofence,
        )


def _reminder_content(action: Action) -> _ReminderContent:
    """Build the reminder for ``action``; ``ValueError`` for an invalid date or time."""
    raw_title = _sanitize_arg(action.title or "Untitled", max_len=200)
    description = _sanitize_arg(action.description, max_len=2000)
    # Same origin pair as Calendar: the title names the person, the notes keep
    # the stable trigger handle. Reading ``action.sender`` alone would drop the
    # handle for extracted actions, whose ``sender`` is the display name.
    display_sender, sender = _action_source_identity(action)
    raw_priority = action.priority or ""

    due_day: date_type | None = None
    due_seconds: int | None = None
    if action.date:
        due_day = _parse_action_date(action.date)
        if action.time:
            wall_time = config.parse_naive_datetime(f"{action.date} {action.time}")
            # Both helpers read a due time in this Mac's own zone, which can
            # differ from the configured one.
            due = config.localize_wall_time(wall_time).astimezone()
            due_day = due.date()
            due_seconds = due.hour * 3600 + due.minute * 60

    geofence = _reminder_geofence(action)
    use_remindctl = bool(geofence) and _remindctl_available()
    excerpt, backref = _action_excerpt_and_backref(action.trigger_rowid)
    return _ReminderContent(
        title=_tagged_title(raw_title, display_sender),
        notes=_assemble_notes(
            _with_place(description, geofence) if geofence and not use_remindctl else description,
            sender,
            excerpt=excerpt,
            backref=backref,
        ),
        notes_heads=_notes_heads(action, description, sender, backref),
        priority=raw_priority if raw_priority in {"high", "medium", "low"} else "none",
        due_day=due_day,
        due_seconds=due_seconds,
        list_name=_reminder_list(action),
        geofence=geofence if use_remindctl else "",
    )


def create_reminder(action: Action, *, dry_run: bool = False) -> bool | str:
    """Create an Apple Reminder.

    Returns the new reminder's id when Reminders reported one, ``True`` for a
    write that reported none (a dry run, or ``remindctl``), and ``False`` when
    the write failed or its outcome is unknown.
    """
    try:
        reminder = _reminder_content(action)
    except ValueError as e:
        detail = _private_log_value(str(action.title or "Untitled"))
        print(
            f"  Skipping reminder {detail}: invalid date/time ({_safe_extraction_error(e)})",
            file=sys.stderr,
        )
        return False
    log_detail = reminder.log_detail

    if dry_run:
        priority_label = f" [{reminder.priority}]" if reminder.priority != "none" else ""
        print(f"  [DRY RUN] Reminder: {log_detail}{priority_label}")
        return True

    try:
        result = bounded_subprocess.run(
            reminder.command(),
            timeout=_REMINDER_TOOL_TIMEOUT_SECONDS,
            max_output_bytes=_REMINDER_TOOL_MAX_OUTPUT_BYTES,
        )
    except (
        FileNotFoundError,
        bounded_subprocess.ProcessOutputLimitError,
        bounded_subprocess.ProcessTimeoutError,
        OSError,
    ) as e:
        print(
            f"  Error creating reminder {log_detail}: {_safe_extraction_error(e)}",
            file=sys.stderr,
        )
        return False
    if result.returncode != 0:
        print(
            f"  Failed to create reminder {log_detail}: "
            f"the Reminders helper exited with status {result.returncode}",
            file=sys.stderr,
        )
        return False
    print(f"  Created reminder: {log_detail}")
    return _reminder_id(result.stdout) or True


def _reminder_id(output: bytes) -> str | None:
    """Return the reminder id a helper printed, if that is all it printed."""
    text = output.decode("utf-8", errors="replace").strip()
    return text if _REMINDER_ID_RE.fullmatch(text) else None


def find_reminder(action: Action) -> str | None:
    """Return the id of the reminder already written for ``action``, or ``None``.

    ``None`` means Reminders answered and holds no such reminder, so writing
    it cannot make a second copy. Raises ``ReminderLookupError`` when that
    could not be established (no permission, no answer in time, an invalid
    date in the action, or a reminder that may be a sibling action's).
    """
    try:
        reminder = _reminder_content(action)
        result = bounded_subprocess.run(
            [
                _OSASCRIPT,
                "-e",
                _FIND_REMINDER_SCRIPT,
                "--",
                reminder.title,
                *reminder.notes_heads,
            ],
            timeout=_REMINDER_LOOKUP_TIMEOUT_SECONDS,
            max_output_bytes=_REMINDER_TOOL_MAX_OUTPUT_BYTES,
        )
    except (
        ValueError,
        bounded_subprocess.ProcessOutputLimitError,
        bounded_subprocess.ProcessTimeoutError,
        OSError,
    ) as e:
        raise ReminderLookupError(type(e).__name__) from e
    if result.returncode != 0:
        raise ReminderLookupError(f"lookup exited with status {result.returncode}")
    found = [_reminder_id(line) for line in result.stdout.splitlines() if line.strip()]
    reminder_ids = [reminder_id for reminder_id in found if reminder_id is not None]
    if len(reminder_ids) != len(found):
        raise ReminderLookupError("lookup returned an unexpected answer")
    if not reminder_ids:
        return None
    try:
        return _unclaimed_reminder(db.get_conn(), action, reminder_ids)
    except (sqlite3.Error, LookupError) as e:
        raise ReminderLookupError(type(e).__name__) from e


def _reminder_geofence(action: Action) -> str:
    """Return the venue to geofence, or ``""`` when the action names none."""
    if not action.location or action.change_type:
        return ""
    geofence = _sanitize_arg(action.location, max_len=120)
    # remindctl's argument parser reads a leading dash as an option, so an
    # option-looking venue would fail the whole add; skip only the geofence.
    return "" if geofence.startswith("-") else geofence


def _reminder_list(action: Action) -> str:
    """Return the list a title keyword routes the reminder to, or ``""``."""
    title = (action.title or "").casefold()
    for keyword, list_name in config.REMINDER_LIST_RULES.items():
        if keyword in title:
            return _sanitize_arg(list_name, max_len=64)
    return ""


def _remindctl_available() -> bool:
    """Whether the optional ``remindctl`` is on the path helper processes get."""
    search_path = bounded_subprocess.minimal_child_env().get("PATH")
    return shutil.which("remindctl", path=search_path) is not None


def _remindctl_argv(
    title: str,
    *,
    due: str | None,
    notes: str,
    priority: str,
    list_name: str,
    geofence: str,
) -> list[str]:
    """Build the ``remindctl`` command for a reminder with a place.

    AppleScript cannot set a location alarm, so this is the only way such a
    reminder gets its geofence.
    """
    cmd = ["remindctl", "add", title, "--no-input", "--quiet"]
    if due:
        cmd.extend(["--due", due])
    if notes:
        cmd.extend(["--notes", notes])
    if priority != "none":
        cmd.extend(["--priority", priority])
    cmd.extend(["--location", geofence, "--radius", str(config.ACTION_GEOFENCE_RADIUS_METERS)])
    if list_name and not list_name.startswith("-"):
        cmd.extend(["--list", list_name])
    return cmd


def _osascript_argv(
    title: str,
    *,
    due_day: date_type | None,
    due_seconds: int | None,
    notes: str,
    priority: str,
    list_name: str,
) -> list[str]:
    """Build the ``osascript`` command that adds one reminder.

    ``due_seconds`` is the time of day; without it the reminder is due all
    day. ``--`` ends option parsing, so a value that starts with a dash stays
    a value.
    """
    year = month = day = seconds = ""
    if due_day is not None:
        year, month, day = str(due_day.year), str(due_day.month), str(due_day.day)
        if due_seconds is not None:
            seconds = str(due_seconds)
    values = {
        "title": title,
        "notes": notes,
        "list": list_name,
        "priority": _APPLESCRIPT_PRIORITY[priority],
        "year": year,
        "month": month,
        "day": day,
        "seconds": seconds,
    }
    return [
        _OSASCRIPT,
        "-e",
        _ADD_REMINDER_SCRIPT,
        "--",
        *(values[name] for name in _ADD_REMINDER_ARGUMENTS),
    ]


@functools.cache
def _reminders_scriptable() -> bool:
    """Ask Reminders one harmless question; cached, so a run asks once."""
    try:
        result = bounded_subprocess.run(
            [_OSASCRIPT, "-e", _REMINDERS_PROBE_SCRIPT],
            timeout=_REMINDER_TOOL_TIMEOUT_SECONDS,
            max_output_bytes=_REMINDER_TOOL_MAX_OUTPUT_BYTES,
        )
    except (
        bounded_subprocess.ProcessOutputLimitError,
        bounded_subprocess.ProcessTimeoutError,
        OSError,
    ):
        return False
    return result.returncode == 0


def reminder_sink_ready(action: Action) -> bool:
    """Whether a reminder for ``action`` can be written by this process now.

    macOS asks the person once whether this program may control Reminders,
    and the question can only appear when the program first tries. Asking
    before the write is recorded as attempted lets an unanswered question
    leave the reminder queued for the next run instead of parked for review.
    The probe starts Reminders, so it runs only when a reminder is due.
    """
    if _reminder_geofence(action) and _remindctl_available():
        return True
    return _reminders_scriptable()


def process_action(
    action: Action,
    *,
    dry_run: bool = False,
    event_id: str | None = None,
) -> bool | str:
    """Deliver one action to its sink; falsy unless it was created.

    A reminder's id is returned in place of ``True`` when Reminders gave one.
    """
    # Typed as ``str``: a value outside ``ActionType`` must still write nothing.
    action_type: str = action.type
    if action_type == "calendar_event":
        return create_calendar_event(action, dry_run=dry_run, event_id=event_id)
    if action_type in ("reminder", "todo"):
        return create_reminder(action, dry_run=dry_run)
    print(
        f"  Unknown or missing action type: {_private_log_value(action_type)}",
        file=sys.stderr,
    )
    return False


def _get_calendar_event(event_id: str) -> dict[str, Any]:
    """Fetch a Google Calendar event by ID via the Calendar API."""
    calendar_id = _calendar_id()
    try:
        service = google_api.get_calendar_service(interactive=False)
        event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
    except google_api.API_CALL_ERRORS as e:
        raise RuntimeError(f"Calendar API get failed ({_safe_extraction_error(e)})") from None
    except UnicodeDecodeError:
        event = None
    # The client returns a body that is not JSON as plain text.
    if not isinstance(event, dict):
        raise RuntimeError("Calendar API get failed (the reply was not an event)")
    return event


def _patch_event_description(event_id: str, new_description: str) -> bool:
    """PATCH formatter-built notes, preserving their code-generated line breaks."""
    calendar_id = _calendar_id()
    desc = config.sanitize_untrusted_display(
        new_description, max_chars=2000, preserve_newlines=True
    )
    try:
        service = google_api.get_calendar_service(interactive=False)
        service.events().patch(
            calendarId=calendar_id,
            eventId=event_id,
            body={"description": desc},
        ).execute()
        return True
    except google_api.API_CALL_ERRORS as e:
        print(
            "  Failed to patch calendar event "
            f"{_private_log_value(event_id)}: {_safe_extraction_error(e)}",
            file=sys.stderr,
        )
        return False
