"""Sync rebuilds the local full-text index when it stops matching the messages.

An index written by another SQLite version can tokenize a newly assigned
character differently, which fails the content comparison without any data
being lost. Sync compares daily and after a SQLite change, and rebuilds.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator

import pytest

from saidwhen import mcp_server, sync
from saidwhen.store import db
from tests._helpers import seed_one_contact_chat


@pytest.fixture
def stale_index(mirror) -> sqlite3.Connection:
    """A mirror whose index holds a token its messages do not."""
    seed_one_contact_chat(mirror, ["dinner at seven", "see you then"])
    mirror.execute("INSERT INTO messages_fts(rowid, text) VALUES (999, 'ghost')")
    mirror.commit()
    return mirror


def test_matching_index_passes_and_leaves_no_transaction(mirror):
    seed_one_contact_chat(mirror, ["dinner at seven"])

    assert db.fts_index_matches_messages(mirror) is True
    assert not mirror.in_transaction


def test_index_with_other_tokens_fails_without_changing_anything(stale_index):
    assert db.fts_index_matches_messages(stale_index) is False
    assert not stale_index.in_transaction
    assert stale_index.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_sync_rebuilds_a_stale_index_once_and_records_the_check(stale_index, capsys):
    sync._repair_fts_if_stale(stale_index)

    assert "Local full-text index did not match the messages" in capsys.readouterr().out
    assert db.fts_index_matches_messages(stale_index) is True
    assert db.fts_check_age(stale_index) is not None


def test_check_runs_daily_and_after_a_sqlite_change(mirror, monkeypatch):
    seed_one_contact_chat(mirror, ["dinner at seven"])
    checks: list[int] = []
    monkeypatch.setattr(db, "fts_index_matches_messages", lambda _conn: not checks.append(1))

    sync._repair_fts_if_stale(mirror)
    sync._repair_fts_if_stale(mirror)
    assert len(checks) == 1

    mirror.execute(
        "UPDATE integration_state SET updated_unix=updated_unix-? WHERE key=?",
        (sync._FTS_CHECK_SECONDS + 1, db._FTS_CHECK_KEY),
    )
    sync._repair_fts_if_stale(mirror)
    assert len(checks) == 2

    db.put_integration_state(mirror, db._FTS_CHECK_KEY, {"sqlite": "0.0.0"})
    assert db.fts_check_age(mirror) is None
    sync._repair_fts_if_stale(mirror)
    assert len(checks) == 3


@contextlib.contextmanager
def _write_lock_held_elsewhere(mirror: sqlite3.Connection) -> Iterator[None]:
    """Hold the mirror's write lock on another connection, as a running sync does."""
    writer = sqlite3.connect(mirror.execute("PRAGMA database_list").fetchone()["file"])
    writer.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        writer.rollback()
        writer.close()


def test_a_locked_mirror_is_an_error_not_a_mismatch(mirror):
    seed_one_contact_chat(mirror, ["dinner at seven"])
    mirror.commit()
    mirror.execute("PRAGMA busy_timeout=0")

    with _write_lock_held_elsewhere(mirror), pytest.raises(sqlite3.OperationalError):
        db.fts_index_matches_messages(mirror)

    assert not mirror.in_transaction
    assert db.fts_index_matches_messages(mirror) is True


@pytest.mark.parametrize("checked_by_sync", [True, False])
def test_status_reports_the_recorded_check_while_sync_holds_the_lock(mirror, checked_by_sync):
    seed_one_contact_chat(mirror, ["dinner at seven"])
    if checked_by_sync:
        db.record_fts_check(mirror)
    mirror.commit()
    busy_timeout = mirror.execute("PRAGMA busy_timeout").fetchone()[0]

    with _write_lock_held_elsewhere(mirror):
        assert mcp_server._fts_matches_messages(mirror) is checked_by_sync

    assert mirror.execute("PRAGMA busy_timeout").fetchone()[0] == busy_timeout
    assert mcp_server._fts_matches_messages(mirror) is True


def test_index_status_reports_the_mismatch_until_it_is_repaired(stale_index, monkeypatch):
    monkeypatch.setattr(mcp_server.db, "get_conn", lambda: stale_index)

    assert mcp_server.tool_index_status()["local_search_available"] is False

    sync._repair_fts_if_stale(stale_index)

    assert mcp_server.tool_index_status()["local_search_available"] is True


def test_status_never_vouches_for_an_index_it_could_not_open(mirror):
    """Only a held write lock falls back to the recorded check; a broken index does not."""
    seed_one_contact_chat(mirror, ["dinner at seven"])
    db.record_fts_check(mirror)
    mirror.commit()
    mirror.execute("DROP TABLE messages_fts")
    mirror.commit()

    with pytest.raises(sqlite3.OperationalError) as raised:
        db.fts_index_matches_messages(mirror)
    assert raised.value.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    assert db.fts_check_age(mirror) is not None

    assert mcp_server._fts_matches_messages(mirror) is False
    assert mcp_server._fts_matches_messages(mirror) is False


@pytest.mark.parametrize(
    ("code", "healthy"),
    [
        (sqlite3.SQLITE_BUSY, True),
        (sqlite3.SQLITE_BUSY_SNAPSHOT, True),
        (sqlite3.SQLITE_LOCKED, True),
        (sqlite3.SQLITE_IOERR, False),
        (sqlite3.SQLITE_IOERR_READ, False),
        (sqlite3.SQLITE_ERROR, False),
        (None, False),
    ],
)
def test_only_lock_errors_fall_back_to_the_recorded_check(mirror, monkeypatch, code, healthy):
    seed_one_contact_chat(mirror, ["dinner at seven"])
    db.record_fts_check(mirror)
    mirror.commit()

    def fail(_conn):
        error = sqlite3.OperationalError("private detail")
        if code is not None:
            error.sqlite_errorcode = code
        raise error

    monkeypatch.setattr(db, "fts_index_matches_messages", fail)

    assert mcp_server._fts_matches_messages(mirror) is healthy
