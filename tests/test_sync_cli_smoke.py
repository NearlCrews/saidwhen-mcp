"""Every sync CLI action runs end to end against a synthetic chat.db.

Guards the wiring between the CLI, rebuild helpers, and their return types
on paths the focused tests reach only in isolation.
"""

from __future__ import annotations

import sqlite3
import subprocess
from datetime import datetime

import pytest

from saidwhen import config, sync
from saidwhen.integrations import bounded_subprocess
from saidwhen.store import db
from tests._chat_db_harness import BASE_APPLE_NS, add_messages


def _local_date(rowid: int) -> str:
    unix = config.apple_to_unix(BASE_APPLE_NS + rowid * 86_400 * 10**9)
    return datetime.fromtimestamp(unix, tz=config.TZ).date().isoformat()


def test_every_cli_action_completes(mirror, chat_db, monkeypatch):
    add_messages(chat_db, [1, 2, 3, 4, 5, 6])
    monkeypatch.setattr(config, "MAX_SOURCE_DELETE_FRACTION", 1.0)

    assert sync.main([]) == 0
    assert sync.main(["--full"]) == 0
    assert sync.main(["--refresh-names"]) == 0
    assert sync.main(["--rebuild-fts"]) == 0
    assert sync.main(["--reconcile-source"]) == 0
    with sqlite3.connect(chat_db) as conn:
        conn.execute("DELETE FROM message WHERE ROWID=6")
    assert sync.main(["--reconcile-source", "--apply-source-deletions"]) == 0
    assert sync.main(["--purge-before", _local_date(2)]) == 0
    assert sync.main(["--rebuild-local-index"]) == 0
    add_messages(chat_db, [7])
    assert sync.main([]) == 0

    # Six rows, one reconciled away, one purged, one new.
    assert mirror.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5


@pytest.mark.parametrize("source", ["missing", "unreadable"])
def test_unreadable_chat_db_fails_with_full_disk_access_guidance(
    mirror, tmp_path, monkeypatch, capsys, source
):
    """``chat.db`` is the only message source: no helper process is tried."""
    chat_db_path = tmp_path / "denied-chat.db"
    if source == "unreadable":
        # No read permission, as without Full Disk Access; the contents are
        # not a database either, so the open also fails for a privileged user.
        chat_db_path.write_bytes(b"not a database")
        chat_db_path.chmod(0)
    monkeypatch.setattr(config, "CHAT_DB", chat_db_path)
    monkeypatch.setattr(sync.sys, "argv", ["saidwhen-sync"])
    started: list[object] = []

    def record_process(*args, **_kwargs):
        started.append(args)
        raise AssertionError("sync must not start a process to read Messages")

    monkeypatch.setattr(bounded_subprocess, "run", record_process)
    monkeypatch.setattr(subprocess, "Popen", record_process)

    assert sync._entrypoint() == 1

    stderr = capsys.readouterr().err
    assert "ERROR [source_unavailable]" in stderr
    assert "Full Disk Access" in stderr
    assert str(chat_db_path) not in stderr
    assert started == []
    assert sync.load_state()["last_rowid"] == 0


def test_index_rebuilt_by_a_full_sync_is_not_compared_by_the_next_run(mirror, chat_db, monkeypatch):
    add_messages(chat_db, [1, 2])
    sync.sync()
    # A day later the comparison is due again, and a full sync rebuilds.
    mirror.execute(
        "UPDATE integration_state SET updated_unix=updated_unix-? WHERE key=?",
        (sync._FTS_CHECK_SECONDS + 1, db._FTS_CHECK_KEY),
    )
    mirror.commit()
    sync.sync(full=True)

    def unexpected_comparison(_conn: sqlite3.Connection) -> bool:
        raise AssertionError("the index was rebuilt from the messages a moment ago")

    monkeypatch.setattr(db, "fts_index_matches_messages", unexpected_comparison)
    sync.sync()


def test_local_index_rebuild_records_that_the_index_matches(mirror, chat_db):
    add_messages(chat_db, [1, 2])
    sync.sync()
    mirror.execute("DELETE FROM integration_state WHERE key=?", (db._FTS_CHECK_KEY,))
    mirror.commit()

    sync.rebuild_local_index()

    assert db.fts_check_age(mirror) is not None
