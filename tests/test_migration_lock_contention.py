"""Opening a current-schema mirror never waits on another writer.

``_run_migrations`` used to open ``BEGIN IMMEDIATE`` unconditionally, so a
connection opened during the sync's long write transaction (the MCP server,
the action scanner) blocked for the whole busy timeout and then failed with
"database is locked" although no migration was pending.
"""

from __future__ import annotations

import sqlite3
import time

import pytest

from saidwhen import config
from saidwhen.store import db


def test_get_conn_on_current_schema_does_not_wait_for_a_writer(tmp_path, monkeypatch):
    path = tmp_path / "imessages.db"
    db.get_conn(path).close()
    db.close_conn()
    monkeypatch.setattr(config, "SQLITE_BUSY_TIMEOUT_MS", 500)
    writer = sqlite3.connect(path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO chats(chat_id,guid,display_name,participants) VALUES(9,'g','n','')"
        )
        started = time.monotonic()

        conn = db.get_conn(path)

        elapsed = time.monotonic() - started
        assert elapsed < 0.4, elapsed
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db._MIGRATIONS[-1][0]
        assert conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 0
    finally:
        writer.rollback()
        writer.close()
        db.close_conn()


def test_pending_migration_still_waits_for_the_write_lock(tmp_path, monkeypatch):
    path = tmp_path / "imessages.db"
    db.get_conn(path).close()
    db.close_conn()
    monkeypatch.setattr(config, "SQLITE_BUSY_TIMEOUT_MS", 100)
    writer = sqlite3.connect(path)
    try:
        writer.execute("BEGIN IMMEDIATE")
        # Roll the stamp back one version so a migration looks pending.
        latest = db._MIGRATIONS[-1][0]
        writer.execute(f"PRAGMA user_version = {latest - 1}")
        writer.commit()
        writer.execute("BEGIN IMMEDIATE")

        with pytest.raises(sqlite3.OperationalError, match="locked"):
            db.get_conn(path)
    finally:
        writer.rollback()
        writer.close()
        db.close_conn()


def test_migrations_rerun_only_from_the_recorded_stamp():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA user_version = {db._MIGRATIONS[-1][0]}")

    db._run_migrations(conn)

    assert conn.in_transaction is False
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db._MIGRATIONS[-1][0]
