"""Shared test factories. Imported by test modules as
``from tests._helpers import action_payload, make_action, ...``.

Lives outside ``conftest.py`` because pytest's conftest discovery doesn't
expose its symbols as a normal importable module.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from saidwhen import config, sync
from saidwhen.actions import extraction as action_extraction
from saidwhen.actions import ledger as action_ledger
from saidwhen.store import db

# The repository root, for tests that read tracked files.
ROOT = Path(__file__).resolve().parent.parent


def action_payload(**overrides: Any) -> dict:
    """Build an LLM-action JSON dict (the input to ``Action.from_json``)."""
    base: dict[str, Any] = {
        "type": "reminder",
        "trigger_rowid": 1,
        "title": "x",
        "description": "",
        "date": None,
        "time": None,
        "end_time": None,
        "sender": "Alice",
        "involves_user_directly": True,
        "priority": "low",
        "confidence": 0.9,
    }
    base.update(overrides)
    return base


def make_action(**overrides: Any):
    """Build an ``Action`` instance with sensible defaults."""
    from saidwhen.actions.scanner import Action

    base: dict[str, Any] = {
        "type": "calendar_event",
        "title": "T",
        "description": "",
        "sender": "A",
        "confidence": 0.9,
        "involves_user_directly": True,
        "date": "2025-07-15",
        "time": "10:00",
    }
    base.update(overrides)
    return Action(**base)


# ---------------------------------------------------------------------------
# OpenAI fake-client builders.
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, content):
        self.status = "completed"
        self.error = None
        self.incomplete_details = None
        self.output_text = content


class _FakeResponses:
    """Returns ``content`` on each ``create()`` call.

    ``content`` may be a single string, a list of strings/Exceptions consumed
    in order (raises when an Exception is hit), or a callable that takes the
    user prompt text and returns a string.
    """

    def __init__(self, content):
        self._content = content
        self.calls: list = []
        self.requests: list[dict] = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        self.calls.append(kwargs.get("input", ""))
        if isinstance(self._content, list):
            behavior = self._content.pop(0)
            if isinstance(behavior, Exception):
                raise behavior
            return _FakeResp(behavior)
        if callable(self._content):
            return _FakeResp(self._content(kwargs.get("input", "")))
        return _FakeResp(self._content)


class _FakeOpenAIClient:
    def __init__(self, content):
        self.responses = _FakeResponses(content)


def make_fake_openai(content):
    """Build a fake OpenAI client. ``content`` forwards to ``_FakeResponses``."""
    return _FakeOpenAIClient(content)


# ---------------------------------------------------------------------------
# Fake Google Calendar service.
# ---------------------------------------------------------------------------


def fake_calendar_service(monkeypatch, *, raise_http_error: bool = False) -> dict:
    """Patch ``google_api.get_calendar_service`` to a recorder.

    Returns a dict that captures ``calendar_id`` and ``body`` passed to
    ``events().insert(...)``, plus every ``interactive`` authorization flag.
    When ``raise_http_error=True`` the insert raises a synthetic
    :class:`googleapiclient.errors.HttpError`.
    """
    from googleapiclient.errors import HttpError

    captured: dict = {"interactive": []}

    class _FakeInsertOp:
        def execute(self):
            if raise_http_error:
                resp = type("R", (), {"status": 500, "reason": "boom"})()
                raise HttpError(resp, b"server error")
            return {"id": "fake-event-id"}

    class _FakeEvents:
        def insert(self, calendarId, body):
            captured["calendar_id"] = calendarId
            captured["body"] = body
            return _FakeInsertOp()

    class _FakeService:
        def events(self):
            return _FakeEvents()

    def _get_calendar_service(*, interactive: bool = True):
        captured["interactive"].append(interactive)
        return _FakeService()

    from saidwhen.integrations import google_api

    monkeypatch.setattr(
        google_api,
        "get_calendar_service",
        _get_calendar_service,
    )
    return captured


def failing_calendar_service(monkeypatch, error: Exception) -> dict:
    """Patch ``google_api.get_calendar_service`` so every call raises ``error``.

    ``events().insert/get/patch(...).execute()`` all raise. Returns a dict
    recording every ``interactive`` authorization flag.
    """
    captured: dict = {"interactive": []}

    class _FailingOp:
        def execute(self):
            raise error

    class _FailingEvents:
        def insert(self, **_kwargs):
            return _FailingOp()

        def get(self, **_kwargs):
            return _FailingOp()

        def patch(self, **_kwargs):
            return _FailingOp()

    class _FailingService:
        def events(self):
            return _FailingEvents()

    def _get_calendar_service(*, interactive: bool = True):
        captured["interactive"].append(interactive)
        return _FailingService()

    from saidwhen.integrations import google_api

    monkeypatch.setattr(
        google_api,
        "get_calendar_service",
        _get_calendar_service,
    )
    return captured


# ---------------------------------------------------------------------------
# Mirror rows and a fake LanceDB table.
# ---------------------------------------------------------------------------


# Action-scanner tests: one fixed send time, and an automated sender's text
# that differs between orders only by its reference code.
ACTION_TS = 1_785_800_000.0  # 2026-08-03 local


def ready_text(code: str) -> str:
    """Return a pharmacy's "ready" text about the prescription ``code``."""
    return f"Pharmacy alert: Rx {code} is ready for pick up. One msg per Rx."


def enable_fake_extraction(monkeypatch: Any, content: str) -> None:
    """Turn the scanner on with a provider that answers ``content``."""
    from saidwhen import config

    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr("openai.OpenAI", lambda **_: make_fake_openai(content))


def capture_reminder_command(monkeypatch: Any, *, returncode: int = 0) -> list[str]:
    """Record the command a reminder write would run instead of running it."""
    from saidwhen.integrations import bounded_subprocess

    captured: list[str] = []

    def _run(cmd: list[str], **_kwargs: Any) -> Any:
        captured[:] = cmd
        return bounded_subprocess.ProcessResult(
            args=tuple(cmd), returncode=returncode, stdout=b"", stderr=b""
        )

    monkeypatch.setattr(bounded_subprocess, "run", _run)
    return captured


def reminder_script_fields(cmd: list[str]) -> dict[str, str]:
    """Name the values an AppleScript add-reminder command hands to its script."""
    from saidwhen.actions import delivery as action_delivery

    assert cmd[:2] == [action_delivery._OSASCRIPT, "-e"]
    assert cmd[2] == action_delivery._ADD_REMINDER_SCRIPT
    assert cmd[3] == "--"
    return dict(zip(action_delivery._ADD_REMINDER_ARGUMENTS, cmd[4:], strict=True))


def mirror_message(
    rowid: int,
    text: str | None,
    *,
    chat_id: int = 1,
    date_unix: float | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build a ``messages`` mirror row; consecutive ROWIDs are a minute apart."""
    message: dict[str, Any] = {
        "rowid": rowid,
        "guid": f"guid-{rowid}",
        "date_apple": rowid,
        "date_unix": 1_000.0 + 60.0 * rowid if date_unix is None else date_unix,
        "sender_handle": "+15551234567",
        "is_from_me": 0,
        "text": text,
        "chat_id": chat_id,
        "service": "iMessage",
    }
    message.update(extra)
    return message


def insert_chunk(mirror: sqlite3.Connection, chunk_id: str, *, embedded: bool) -> None:
    """Insert one chunk of chat 1, marked as embedded or as waiting for it."""
    mirror.execute(
        "INSERT INTO chunks(chunk_id,chat_id,chunk_index,start_date_unix,end_date_unix,"
        "participants,document,embedded) VALUES(?,1,0,1,2,'','private chunk text',?)",
        (chunk_id, int(embedded)),
    )


def make_lance_store() -> None:
    """Leave a LanceDB store on disk: the directory plus one table folder.

    An empty directory is not a store (``sync._semantic_store_absent``), so
    tests modelling an earlier opt-in must put a table in it.
    """
    (config.LANCEDB_DIR / "messages.lance").mkdir(parents=True)


class FakeLanceTable:
    """In-memory semantic store honoring the ``chunk_id`` filters sync emits."""

    def __init__(self, chunk_ids: Iterable[str] = ()) -> None:
        self.vectors: dict[str, list[float]] = {chunk_id: [0.5] for chunk_id in chunk_ids}
        self.deleted: list[str] = []
        self.delete_predicates: list[str] = []
        self.optimize_calls: list[dict[str, Any]] = []
        self.small_fragments = 0

    @staticmethod
    def _targets(predicate: str) -> set[str]:
        assert predicate.startswith("chunk_id")
        return set(re.findall(r"'([^']*)'", predicate))

    def delete(self, predicate: str) -> None:
        self.delete_predicates.append(predicate)
        for chunk_id in sorted(self._targets(predicate)):
            if self.vectors.pop(chunk_id, None) is not None:
                self.deleted.append(chunk_id)

    def count_rows(self, predicate: str | None = None) -> int:
        if predicate is None:
            return len(self.vectors)
        return len(self._targets(predicate) & set(self.vectors))

    def optimize(self, **kwargs: Any) -> None:
        self.optimize_calls.append(kwargs)
        self.small_fragments = min(self.small_fragments, 1)

    def stats(self) -> dict[str, Any]:
        """The part of LanceDB's table statistics (a plain dict) that sync reads."""
        return {"fragment_stats": {"num_small_fragments": self.small_fragments}}

    def search(self) -> _FakeLanceScan:
        return _FakeLanceScan(self)


class _FakeLanceScan:
    """The ``table.search().select([...]).to_batches(...)`` projection."""

    def __init__(self, table: FakeLanceTable) -> None:
        self._table = table

    def select(self, columns: list[str]) -> _FakeLanceScan:
        assert columns == ["chunk_id"]
        return self

    def to_batches(self, batch_size: int | None = None) -> Iterator[Any]:
        import pyarrow as pa

        chunk_ids = sorted(self._table.vectors)
        size = batch_size or max(1, len(chunk_ids))
        for start in range(0, len(chunk_ids), size):
            yield pa.record_batch(
                [pa.array(chunk_ids[start : start + size], pa.string())],
                names=["chunk_id"],
            )


def seed_body_repair_mirror(
    mirror: Any,
    rows: Mapping[int, tuple[int, str | None, list[str]]],
    *,
    user_version: int,
) -> None:
    """Mirror ``{rowid: (chat_id, text, attachment MIME types)}``, chunked, at a version.

    Sets up the archive a body-repair migration (v19 and later) runs against:
    chats and messages as stored, their chunks, an empty rebuild queue, and
    ``PRAGMA user_version`` just below the migration under test.
    """
    chat_ids = sorted({chat_id for chat_id, _text, _types in rows.values()})
    for chat_id in chat_ids:
        db.upsert_chat(mirror, chat_id, f"guid-{chat_id}", f"Chat {chat_id}", "+15551234567")
    db.upsert_messages(
        mirror,
        [
            mirror_message(rowid, text, chat_id=chat_id, attachment_types=json.dumps(types))
            for rowid, (chat_id, text, types) in rows.items()
        ],
    )
    sync._rebuild_mirror_chunks_for_chats(mirror, chat_ids)
    mirror.execute("DELETE FROM chunk_rebuild_queue")
    mirror.execute(f"PRAGMA user_version={int(user_version)}")
    mirror.commit()


def mirror_texts(mirror: Any) -> dict[int, str | None]:
    """Return every mirrored message body by ROWID."""
    return {row["rowid"]: row["text"] for row in mirror.execute("SELECT rowid,text FROM messages")}


def fetch_messages_direct(
    conn: sqlite3.Connection, since_rowid: int = 0, since_edited: int = 0
) -> list[dict]:
    """Collect every direct chat.db message batch the sync would stream."""
    return [
        message
        for batch in sync._iter_messages_direct(conn, since_rowid, since_edited)
        for message in batch
    ]


def fetch_handles_direct(conn: sqlite3.Connection) -> list[dict]:
    """Collect every direct chat.db handle the sync would stream."""
    return list(sync._iter_handles_direct(conn))


def build_chunks(
    messages: list[dict],
    chat_id: int,
    chat_label: str,
    participants_str: str,
    contacts: dict[str, str],
    start_chunk_index: int = 0,
) -> list[dict]:
    """Chunk one chat's messages the way sync does, as a list."""
    ordered = sorted(messages, key=lambda message: (message["date_unix"], message["rowid"]))
    return list(
        sync._iter_built_chunks(
            ordered,
            chat_id,
            chat_label,
            participants_str,
            contacts,
            start_chunk_index=start_chunk_index,
        )
    )


def pending_vector_deletions(conn: sqlite3.Connection) -> list[str]:
    """Return the queued vector deletions in deterministic order."""
    return [
        str(row[0])
        for row in conn.execute("SELECT chunk_id FROM semantic_pending_deletions ORDER BY chunk_id")
    ]


def action_status(conn: sqlite3.Connection, key: str) -> str | None:
    """Ledger status of a candidate, resolved the way the scanner resolves it."""
    row = conn.execute(
        f"""
        SELECT status FROM action_log
        WHERE {action_ledger._CANDIDATE_MATCH_SQL}
        ORDER BY CASE WHEN candidate_key = ? THEN 0 WHEN fingerprint = ? THEN 1 ELSE 2 END
        LIMIT 1
        """,
        (key,) * 5,
    ).fetchone()
    return row["status"] if row else None


def reserve_candidate(conn: sqlite3.Connection, action: Any) -> tuple[Any, bool]:
    """Persist one candidate as ``reserved`` and commit, as a scan would."""
    reserved = action_ledger._insert_action_candidate(conn, action)
    conn.commit()
    return reserved


def new_messages(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """The trigger messages one scan would fetch, without its scan metadata."""
    messages, _metadata = action_extraction.fetch_new_messages(*args, **kwargs)
    return messages


def seed_one_contact_chat(mirror: sqlite3.Connection, texts: list[str]) -> None:
    """Mirror one named contact's direct chat holding ``texts``, a minute apart."""
    db.upsert_contact(mirror, "+15551234567", "Sam Example", 1)
    db.upsert_chat(mirror, 1, "sam-chat", "", "+15551234567")
    db.upsert_messages(mirror, [mirror_message(i, text) for i, text in enumerate(texts, start=1)])
    mirror.commit()
