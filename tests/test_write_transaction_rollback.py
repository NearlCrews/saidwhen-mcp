"""Every exit from a ``BEGIN IMMEDIATE`` block rolls it back.

These blocks used to roll back only on the errors they expected. Anything
else (an interrupt, an unexpected ``TypeError``) left the write lock held and
half the work pending on the shared connection, where the next unrelated
``commit()`` would have saved it.
"""

from __future__ import annotations

import sqlite3
import sys

import pytest

from saidwhen import sync
from saidwhen.actions import ledger
from saidwhen.store import db
from tests._chat_db_harness import add_chat, add_messages
from tests._helpers import make_action
from tests._provider_contacts import PHONE, use_providers

_UNEXPECTED = [KeyboardInterrupt, TypeError, SystemExit]


def _ledger_rows(conn) -> tuple[int, int]:
    return (
        conn.execute("SELECT COUNT(*) FROM action_log").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM action_extraction_batches").fetchone()[0],
    )


def _assert_released(conn, before: tuple[int, int]) -> None:
    assert not conn.in_transaction
    assert _ledger_rows(conn) == before
    # The write lock is free: another connection can take it at once.
    other = db.sqlite3.connect(db.config.SQLITE_DB, timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
    finally:
        other.close()


@pytest.mark.parametrize("error", _UNEXPECTED)
def test_parking_unextracted_triggers_rolls_back_on_any_exit(mirror, monkeypatch, error):
    before = _ledger_rows(mirror)

    def interrupted(*_args, **_kwargs):
        # Runs after this trigger's review row was inserted.
        assert mirror.execute("SELECT COUNT(*) FROM action_log").fetchone()[0] == before[0] + 1
        raise error

    monkeypatch.setattr(ledger, "_encode_action_snapshot", interrupted)

    with pytest.raises(error):
        ledger._park_unextracted_triggers(mirror, {7: 0}, {7: "unusable response"})

    _assert_released(mirror, before)


@pytest.mark.parametrize("error", _UNEXPECTED)
def test_reserving_action_batches_rolls_back_on_any_exit(mirror, monkeypatch, error):
    before = _ledger_rows(mirror)

    def interrupted(conn, trigger_rowid, *_args, **_kwargs):
        conn.execute(
            "INSERT INTO action_extraction_batches(trigger_rowid,candidate_keys_json,updated_unix) "
            "VALUES(?,'[]',0)",
            (trigger_rowid,),
        )
        raise error

    monkeypatch.setattr(ledger, "_freeze_trigger_snapshot", interrupted)

    with pytest.raises(error):
        ledger._reserve_action_batches(mirror, [make_action(source_rowids=[7])], [7])

    _assert_released(mirror, before)


@pytest.mark.parametrize("error", _UNEXPECTED)
def test_invalidating_action_triggers_rolls_back_on_any_exit(mirror, monkeypatch, error):
    ledger._park_unextracted_triggers(mirror, {7: 0}, {7: "unusable response"})
    before = _ledger_rows(mirror)
    assert before == (1, 1)

    def interrupted() -> float:
        assert mirror.in_transaction
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(ledger.time, "time", interrupted)
        with pytest.raises(error):
            ledger._invalidate_action_triggers(mirror, [7])

    _assert_released(mirror, before)
    assert mirror.execute("SELECT status FROM action_log").fetchone()[0] == "needs_review"


@pytest.mark.parametrize("error", _UNEXPECTED)
def test_contact_refresh_rolls_back_on_any_exit(mirror, monkeypatch, error):
    db.upsert_contact(mirror, PHONE, PHONE, 1)
    mirror.commit()
    use_providers(monkeypatch, apple={PHONE: "Sam Example"}, google={})
    real_put = db.put_integration_state

    def interrupted(conn, key, *args, **kwargs):
        if key == db.CONTACT_REFRESH_KEY:
            # The aliases and names were already written in this transaction.
            assert conn.in_transaction
            raise error
        real_put(conn, key, *args, **kwargs)

    monkeypatch.setattr(db, "put_integration_state", interrupted)

    with pytest.raises(error):
        db.refresh_contact_names(mirror)

    assert not mirror.in_transaction
    assert mirror.execute("SELECT COUNT(*) FROM contact_aliases").fetchone()[0] == 0
    assert db.get_contact_names(mirror, [PHONE]) == {PHONE: PHONE}


def test_recording_a_failed_sync_does_not_publish_half_of_it(mirror, chat_db, monkeypatch):
    add_chat(chat_db, 2, "Work")
    add_messages(chat_db, [1])
    sync.sync()
    with sqlite3.connect(chat_db) as source:
        source.execute("UPDATE chat SET display_name='Renamed '||ROWID")
    real_upsert_chat = db.upsert_chat

    def fail_on_second_chat(conn, chat_id, *args):
        if chat_id == 2:
            raise sqlite3.OperationalError("disk I/O error")
        real_upsert_chat(conn, chat_id, *args)

    monkeypatch.setattr(db, "upsert_chat", fail_on_second_chat)
    monkeypatch.setattr(sys, "argv", ["saidwhen-sync"])

    assert sync._entrypoint() == 1

    # The entry point closed the shared connection; read what it committed.
    conn = db.get_conn()
    names = dict(conn.execute("SELECT chat_id,display_name FROM chats").fetchall())
    assert names == {1: "Family", 2: "Work"}
    assert not db.has_pending_chunk_rebuilds(conn)
    assert db.get_integration_state(conn, "last_sync")["status"] == "error"


def test_recording_an_error_drops_whatever_the_failed_operation_left_open(mirror):
    mirror.execute("INSERT INTO chunk_rebuild_queue(chat_id,reason,queued_unix) VALUES(1,'x',1)")
    assert mirror.in_transaction

    sync._record_sync_error(RuntimeError("synthetic"))

    assert not db.has_pending_chunk_rebuilds(mirror)
    assert db.get_integration_state(mirror, "last_sync")["error"] == "RuntimeError"
