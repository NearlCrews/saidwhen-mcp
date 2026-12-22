"""Sync refreshes contact names when there is a reason to, not only daily.

Besides the ``IMSG_CONTACT_REFRESH_HOURS`` timer and the explicit flags, a
run refreshes (at most hourly) when the Apple AddressBook files change or a
new handle appears, so a new contact or a first message from someone already
in the address book is named without waiting for the timer.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from saidwhen import config, mcp_server, sync
from saidwhen.store import contacts, db
from tests._chat_db_harness import HANDLE, add_handle, add_messages
from tests._provider_contacts import (
    add_handles,
    card,
    nth_address,
    refresh_attempt,
    use_providers,
)

SECOND_HANDLE = nth_address(2)
THIRD_HANDLE = nth_address(3)
TIMER_SECONDS = config.CONTACT_REFRESH_HOURS * 3600


def _write_database(root: Path, source: str) -> Path:
    """Create one AddressBook source directory holding a database file."""
    database = root / source / "AddressBook-v22.abcddb"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"synthetic")
    return database


@pytest.fixture
def addressbook(tmp_path, monkeypatch) -> Path:
    """A directory standing in for the AddressBook root, holding one database file."""
    root = tmp_path / "AddressBook" / "Sources"
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", root)
    return _write_database(root, "SOURCE-1")


@pytest.fixture
def provider_calls(monkeypatch) -> list[str]:
    """Count provider refreshes; Apple knows only the harness handle."""
    calls: list[str] = []

    def apple_snapshot() -> db.ProviderSnapshot:
        calls.append("apple")
        return db.ProviderSnapshot((card("apple:icloud:1", "Alice Example", HANDLE),), ok=True)

    monkeypatch.setattr(db, "_load_apple_contacts", apple_snapshot)
    monkeypatch.setattr(db, "_load_google_contacts", db.ProviderSnapshot)
    return calls


def _age_last_attempt(mirror: sqlite3.Connection, seconds: float) -> None:
    """Move the last attempt, and the last stored refresh, into the past."""
    mirror.execute(
        "UPDATE integration_state SET updated_unix=updated_unix-? WHERE key IN (?,?)",
        (seconds, db.CONTACT_REFRESH_KEY, db.CONTACT_REFRESH_ATTEMPT_KEY),
    )
    mirror.commit()


def _pass_the_hourly_limit(mirror: sqlite3.Connection) -> None:
    _age_last_attempt(mirror, sync._TRIGGERED_REFRESH_MIN_SECONDS + 1)


def _pass_the_timer(mirror: sqlite3.Connection) -> None:
    _age_last_attempt(mirror, TIMER_SECONDS + 1)


def _standalone_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run ``saidwhen-sync --refresh-names`` without the embedding pass."""
    monkeypatch.setattr(sync, "embed_and_upsert", lambda *_args, **_kwargs: 0)
    sync._run_cli(sync._parse_cli(["--refresh-names"]))


def _refresh_reason(mirror: sqlite3.Connection, address_book: dict[str, str]) -> str | None:
    refresh = sync._contact_refresh_due(mirror, full=False, address_book=address_book)
    return None if refresh is None else refresh.reason


def _first_sync(chat_db: Path, provider_calls: list[str]) -> None:
    """Run the initial sync, which always refreshes (no attempt is recorded yet)."""
    add_messages(chat_db, [1])
    sync.sync()
    assert provider_calls == ["apple"]


# ---------------------------------------------------------------------------
# The fingerprint itself
# ---------------------------------------------------------------------------


def test_fingerprint_is_stable_while_the_files_are_untouched(addressbook):
    first = db.apple_addressbook_fingerprint()

    assert first is not None
    assert db.apple_addressbook_fingerprint() == first
    # A digest only: no file name, size, or time is stored in the mirror.
    assert len(first) == 64
    assert "SOURCE-1" not in first


def test_fingerprint_changes_with_size_mtime_and_the_wal_file(addressbook):
    seen = {db.apple_addressbook_fingerprint()}

    addressbook.write_bytes(b"synthetic, one contact longer")
    seen.add(db.apple_addressbook_fingerprint())

    status = addressbook.stat()
    os.utime(addressbook, ns=(status.st_atime_ns, status.st_mtime_ns + 5_000_000_000))
    seen.add(db.apple_addressbook_fingerprint())

    wal = addressbook.with_name(addressbook.name + "-wal")
    wal.write_bytes(b"pending")
    seen.add(db.apple_addressbook_fingerprint())

    wal.write_bytes(b"pending change")
    seen.add(db.apple_addressbook_fingerprint())

    _write_database(addressbook.parent.parent, "SOURCE-2")
    seen.add(db.apple_addressbook_fingerprint())

    assert None not in seen
    assert len(seen) == 6


def test_fingerprint_ignores_file_contents_and_unrelated_files(addressbook):
    status = addressbook.stat()
    before = db.apple_addressbook_fingerprint()

    # Same length and the same mtime: the content is never read.
    addressbook.write_bytes(b"SYNTHETIC")
    os.utime(addressbook, ns=(status.st_atime_ns, status.st_mtime_ns))
    # The shared-memory file changes whenever any process reads the database.
    addressbook.with_name(addressbook.name + "-shm").write_bytes(b"index")
    (addressbook.parent / "Images").mkdir()
    (addressbook.parent / "Images" / "thumbnail").write_bytes(b"image")

    assert db.apple_addressbook_fingerprint() == before


def test_reading_the_address_book_does_not_change_its_fingerprint(addressbook):
    # A cleanly closed WAL-mode database, as Contacts leaves it. Opening it
    # read-only, as the contact loader does, rewrites ``-shm`` and can leave
    # an empty ``-wal`` behind; neither may look like an address-book change.
    addressbook.unlink()
    with contextlib.closing(sqlite3.connect(addressbook)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE synthetic(value TEXT)")
        writer.execute("INSERT INTO synthetic VALUES('Alice Example')")
        writer.commit()
    wal = addressbook.with_name(addressbook.name + "-wal")
    assert not wal.exists()
    before = db.apple_addressbook_fingerprint()

    uri = addressbook.resolve().as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as reader:
        assert reader.execute("SELECT value FROM synthetic").fetchone()[0] == "Alice Example"
    assert db.apple_addressbook_fingerprint() == before

    # The same holds whichever SQLite build did the reading.
    wal.write_bytes(b"")
    os.utime(wal, ns=(1_000_000_000, 1_000_000_000))
    assert db.apple_addressbook_fingerprint() == before

    wal.write_bytes(b"pending change")
    assert db.apple_addressbook_fingerprint() != before


def test_fingerprint_is_unavailable_without_listable_database_files(
    addressbook, tmp_path, monkeypatch
):
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", tmp_path / "missing")
    assert db.apple_addressbook_fingerprint() is None

    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", empty)
    assert db.apple_addressbook_fingerprint() is None

    # More databases than the contact loader accepts.
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", addressbook.parent.parent)
    monkeypatch.setattr(db, "_APPLE_CONTACT_DB_MAX_FILES", 0)
    assert db.apple_addressbook_fingerprint() is None


def test_fingerprint_is_unavailable_when_a_database_cannot_be_statted(tmp_path, monkeypatch):
    root = tmp_path / "Sources"
    (root / "SOURCE-1").mkdir(parents=True)
    # Listed by name, but ``stat`` fails: the link's target does not exist.
    (root / "SOURCE-1" / "AddressBook-v22.abcddb").symlink_to(tmp_path / "gone")
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", root)

    assert db.apple_addressbook_fingerprint() is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list any directory")
def test_fingerprint_is_unavailable_for_an_unreadable_root(addressbook):
    root = addressbook.parent.parent
    root.chmod(0)
    try:
        assert db.apple_addressbook_fingerprint() is None
    finally:
        root.chmod(0o700)


# ---------------------------------------------------------------------------
# Address-book change trigger
# ---------------------------------------------------------------------------


def test_unchanged_address_book_does_not_refresh_before_the_timer(
    mirror, chat_db, addressbook, provider_calls
):
    _first_sync(chat_db, provider_calls)

    sync.sync()
    sync.sync()

    assert provider_calls == ["apple"]
    assert db.get_contact_names(mirror, [HANDLE]) == {HANDLE: "Alice Example"}


def test_changed_address_book_size_or_mtime_refreshes_once_each(
    mirror, chat_db, addressbook, provider_calls, capsys
):
    _first_sync(chat_db, provider_calls)
    capsys.readouterr()

    # A change inside the hour after an attempt waits for the limit.
    addressbook.write_bytes(b"synthetic, one contact longer")
    sync.sync()
    assert provider_calls == ["apple"]

    _pass_the_hourly_limit(mirror)
    sync.sync()
    assert provider_calls == ["apple"] * 2
    assert "Apple address book changed since the last contact refresh" in capsys.readouterr().out

    _pass_the_hourly_limit(mirror)
    sync.sync()
    assert provider_calls == ["apple"] * 2

    status = addressbook.stat()
    os.utime(addressbook, ns=(status.st_atime_ns, status.st_mtime_ns + 5_000_000_000))
    sync.sync()
    assert provider_calls == ["apple"] * 3

    sync.sync()
    assert provider_calls == ["apple"] * 3


def test_address_book_change_renames_and_rebuilds_the_affected_chat(
    mirror, chat_db, addressbook, monkeypatch
):
    use_providers(monkeypatch, apple={HANDLE: "Alice Example"})
    add_messages(chat_db, [1])
    sync.sync()
    assert "Alice Example" in mirror.execute("SELECT document FROM chunks").fetchone()[0]

    use_providers(monkeypatch, apple={HANDLE: "Alicia Example"})
    addressbook.write_bytes(b"synthetic, renamed")
    _pass_the_hourly_limit(mirror)
    sync.sync()

    document = mirror.execute("SELECT document FROM chunks").fetchone()[0]
    assert "Alicia Example" in document
    assert "Alice Example" not in document
    assert db.pending_chunk_rebuild_chat_ids(mirror) == []


def test_unlistable_address_book_falls_back_to_the_timer(
    mirror, chat_db, tmp_path, monkeypatch, provider_calls
):
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", tmp_path / "missing")
    _first_sync(chat_db, provider_calls)

    sync.sync()
    assert provider_calls == ["apple"]

    _pass_the_timer(mirror)
    sync.sync()
    assert provider_calls == ["apple"] * 2


def test_address_book_that_becomes_listable_refreshes(
    mirror, chat_db, tmp_path, monkeypatch, provider_calls
):
    root = tmp_path / "Sources"
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", root)
    _first_sync(chat_db, provider_calls)

    _write_database(root, "SOURCE-1")
    _pass_the_hourly_limit(mirror)
    sync.sync()
    _pass_the_hourly_limit(mirror)
    sync.sync()

    assert provider_calls == ["apple"] * 2


def test_full_sync_and_timer_still_refresh_an_unchanged_address_book(
    mirror, chat_db, addressbook, provider_calls
):
    _first_sync(chat_db, provider_calls)

    sync.sync(full=True)
    assert provider_calls == ["apple"] * 2

    _pass_the_timer(mirror)
    sync.sync()
    assert provider_calls == ["apple"] * 3


def test_touched_address_book_cannot_postpone_the_timers_refresh(
    mirror, chat_db, addressbook, provider_calls
):
    _first_sync(chat_db, provider_calls)

    # Touched, not edited: the providers return what the mirror holds.
    addressbook.write_bytes(b"synthetic, touched")
    _pass_the_hourly_limit(mirror)
    sync.sync()
    assert refresh_attempt(mirror) == {"status": "unchanged"}

    # Touched again an hour later, with the names stored a whole interval
    # ago: the attempts in between restarted the timer, and this refresh
    # stores its result all the same.
    addressbook.write_bytes(b"synthetic, touched once more")
    _pass_the_hourly_limit(mirror)
    mirror.execute(
        "UPDATE integration_state SET updated_unix=updated_unix-? WHERE key=?",
        (TIMER_SECONDS, db.CONTACT_REFRESH_KEY),
    )
    mirror.commit()
    sync.sync()

    assert provider_calls == ["apple"] * 3
    assert refresh_attempt(mirror) == {"status": "ok"}


def test_attempt_that_keeps_nothing_still_records_the_address_book(
    mirror, chat_db, addressbook, monkeypatch
):
    # Neither provider answers: the attempt is recorded, no name is written.
    attempts: list[str] = []

    def unavailable() -> db.ProviderSnapshot:
        attempts.append("apple")
        return db.ProviderSnapshot()

    monkeypatch.setattr(db, "_load_apple_contacts", unavailable)
    db.upsert_contact(mirror, nth_address(9), "Bram Example")
    mirror.commit()
    add_messages(chat_db, [1])
    sync.sync()
    assert attempts == ["apple"]
    _pass_the_hourly_limit(mirror)

    sync.sync()
    sync.sync()

    assert attempts == ["apple"]


def test_mirror_without_any_name_refreshes_at_most_hourly(
    mirror, chat_db, addressbook, monkeypatch
):
    # Neither provider answers, so no contact is ever named.
    attempts: list[str] = []

    def unavailable() -> db.ProviderSnapshot:
        attempts.append("apple")
        return db.ProviderSnapshot()

    monkeypatch.setattr(db, "_load_apple_contacts", unavailable)
    add_messages(chat_db, [1])

    # The first attempt is not held back.
    sync.sync()
    assert attempts == ["apple"]

    sync.sync()
    sync.sync()
    assert attempts == ["apple"]

    _pass_the_hourly_limit(mirror)
    sync.sync()
    sync.sync()
    assert attempts == ["apple"] * 2


def test_rolled_back_attempt_does_not_refresh_again_on_every_run(
    mirror, chat_db, addressbook, provider_calls, monkeypatch
):
    _first_sync(chat_db, provider_calls)
    guarded: list[str] = []

    def rolled_back_refresh(conn: sqlite3.Connection, **_kwargs: object) -> int:
        # What a refresh refused by a safety guard leaves behind: no change,
        # only the attempt.
        guarded.append("attempt")
        conn.rollback()
        db.put_integration_state(conn, db.CONTACT_REFRESH_ATTEMPT_KEY, {"status": "guarded"})
        conn.commit()
        return 0

    monkeypatch.setattr(db, "refresh_contact_names", rolled_back_refresh)
    addressbook.write_bytes(b"synthetic, half of the contacts removed")

    for _run in range(3):
        _pass_the_hourly_limit(mirror)
        sync.sync()

    assert guarded == ["attempt"]


def test_failed_refresh_records_nothing_and_is_retried(
    mirror, chat_db, addressbook, provider_calls, monkeypatch
):
    _first_sync(chat_db, provider_calls)
    real_refresh = db.refresh_contact_names
    addressbook.write_bytes(b"synthetic, one contact longer")
    _pass_the_hourly_limit(mirror)

    def failing_refresh(conn: sqlite3.Connection, **_kwargs: object) -> int:
        raise RuntimeError("synthetic refresh failure")

    monkeypatch.setattr(db, "refresh_contact_names", failing_refresh)
    with pytest.raises(RuntimeError, match="synthetic refresh failure"):
        sync.sync()

    monkeypatch.setattr(db, "refresh_contact_names", real_refresh)
    sync.sync()
    assert provider_calls == ["apple"] * 2


def test_standalone_refresh_records_the_address_book(
    mirror, addressbook, provider_calls, monkeypatch
):
    add_handles(mirror, HANDLE)

    _standalone_refresh(monkeypatch)

    assert provider_calls == ["apple"]
    _pass_the_hourly_limit(mirror)
    address_book = contacts.build_address_book_from_mirror(mirror)
    assert _refresh_reason(mirror, address_book) is None
    addressbook.write_bytes(b"synthetic, one contact longer")
    assert _refresh_reason(mirror, address_book) == "addressbook"


def test_refreshing_run_reads_the_address_book_fingerprint_once(
    mirror, chat_db, addressbook, provider_calls, monkeypatch
):
    _first_sync(chat_db, provider_calls)
    addressbook.write_bytes(b"synthetic, one contact longer")
    _pass_the_hourly_limit(mirror)
    changed = db.apple_addressbook_fingerprint()
    real_fingerprint = db.apple_addressbook_fingerprint
    reads: list[str | None] = []
    monkeypatch.setattr(
        db, "apple_addressbook_fingerprint", lambda: reads.append(real_fingerprint()) or reads[-1]
    )

    sync.sync()

    # The fingerprint that decided is the one recorded for the attempt.
    assert provider_calls == ["apple"] * 2
    assert reads == [changed]
    record = db.get_integration_state_dict(mirror, sync._CONTACT_REFRESH_TRIGGER_KEY)
    assert record["addressbook"] == changed


def test_refresh_that_changes_no_name_keeps_the_address_book(
    mirror, chat_db, addressbook, provider_calls, monkeypatch
):
    _first_sync(chat_db, provider_calls)
    _pass_the_timer(mirror)
    builds: list[int] = []
    real_build = sync.build_address_book_from_mirror
    monkeypatch.setattr(
        sync, "build_address_book_from_mirror", lambda conn: builds.append(1) or real_build(conn)
    )

    sync.sync()

    # Read once to start the run; the refresh renamed nobody.
    assert provider_calls == ["apple"] * 2
    assert builds == [1]


# ---------------------------------------------------------------------------
# New-handle trigger
# ---------------------------------------------------------------------------


def test_new_handle_refreshes_once_and_is_rate_limited(
    mirror, chat_db, addressbook, provider_calls, capsys
):
    _first_sync(chat_db, provider_calls)
    _pass_the_hourly_limit(mirror)
    capsys.readouterr()

    add_handle(chat_db, 2, SECOND_HANDLE)
    sync.sync()
    assert provider_calls == ["apple"] * 2
    assert "New handle since the last contact refresh" in capsys.readouterr().out

    # The providers do not know the handle; it must not cause another refresh.
    sync.sync()
    assert provider_calls == ["apple"] * 2

    # A second unknown sender inside the hour waits for the limit...
    add_handle(chat_db, 3, THIRD_HANDLE)
    sync.sync()
    sync.sync()
    assert provider_calls == ["apple"] * 2

    # ...and is then refreshed once, without waiting for the daily timer.
    _pass_the_hourly_limit(mirror)
    sync.sync()
    assert provider_calls == ["apple"] * 3

    _pass_the_hourly_limit(mirror)
    sync.sync()
    assert provider_calls == ["apple"] * 3
    assert db.get_contact_names(mirror, [HANDLE, SECOND_HANDLE, THIRD_HANDLE]) == {
        HANDLE: "Alice Example",
        SECOND_HANDLE: SECOND_HANDLE,
        THIRD_HANDLE: THIRD_HANDLE,
    }


def test_new_handle_is_named_in_the_run_that_first_sees_it(
    mirror, chat_db, addressbook, monkeypatch
):
    use_providers(monkeypatch, apple={HANDLE: "Alice Example", SECOND_HANDLE: "Bram Example"})
    add_messages(chat_db, [1])
    sync.sync()
    _pass_the_hourly_limit(mirror)

    add_handle(chat_db, 2, SECOND_HANDLE)
    sync.sync()

    assert db.get_contact_names(mirror, [SECOND_HANDLE]) == {SECOND_HANDLE: "Bram Example"}


def test_new_handle_named_after_a_sibling_still_refreshes_to_join_the_person(
    mirror, chat_db, addressbook, provider_calls
):
    _first_sync(chat_db, provider_calls)
    _pass_the_hourly_limit(mirror)

    # The same number as the named harness handle, written nationally: sync
    # copies the name at once, but only a refresh gives it the person's key.
    add_handle(chat_db, 2, "(555) 123-4567")
    sync.sync()

    assert provider_calls == ["apple"] * 2
    assert db.get_contact_names(mirror, ["(555) 123-4567"]) == {"(555) 123-4567": "Alice Example"}
    resolved = contacts.resolve_identity(mirror, "Alice Example")
    assert resolved["status"] == "unique"
    assert resolved["candidates"][0]["addresses"] == ["(555) 123-4567", HANDLE]


def test_nothing_refreshes_when_no_trigger_fires_and_the_timer_has_not_expired(
    mirror, chat_db, addressbook, provider_calls
):
    _first_sync(chat_db, provider_calls)
    _age_last_attempt(mirror, TIMER_SECONDS - 600)

    add_messages(chat_db, [2])
    sync.sync()
    sync.sync()

    assert provider_calls == ["apple"]


def test_unreadable_trigger_record_leaves_new_handles_to_the_timer(mirror):
    db.put_integration_state(mirror, db.CONTACT_REFRESH_ATTEMPT_KEY, {"status": "ok"})
    mirror.execute(
        "INSERT INTO integration_state(key,value,updated_unix) VALUES(?,?,0)",
        (sync._CONTACT_REFRESH_TRIGGER_KEY, "{not json"),
    )
    add_handles(mirror, HANDLE, SECOND_HANDLE)
    named = {HANDLE: "Alice Example"}

    _pass_the_hourly_limit(mirror)
    assert _refresh_reason(mirror, named) is None
    _pass_the_timer(mirror)
    assert _refresh_reason(mirror, named) == "timer"


# ---------------------------------------------------------------------------
# The record stays out of diagnostics
# ---------------------------------------------------------------------------


def test_refresh_trigger_record_is_not_exposed_by_index_status(
    mirror, addressbook, provider_calls, monkeypatch
):
    add_handles(mirror, HANDLE)
    _standalone_refresh(monkeypatch)
    record = db.get_integration_state(mirror, sync._CONTACT_REFRESH_TRIGGER_KEY)
    assert isinstance(record, dict)
    assert record == {
        "addressbook": db.apple_addressbook_fingerprint(),
        "contact_rowid": sync._max_contact_rowid(mirror),
    }

    status = json.dumps(mcp_server.tool_index_status())

    assert sync._CONTACT_REFRESH_TRIGGER_KEY not in mcp_server._INDEX_STATE_FIELDS
    assert sync._CONTACT_REFRESH_TRIGGER_KEY not in status
    assert record["addressbook"] not in status


def test_refresh_stamped_in_the_future_does_not_postpone_the_next_one(
    mirror, chat_db, addressbook, provider_calls
):
    """The clock was ahead during the last refresh and has been corrected since."""
    _first_sync(chat_db, provider_calls)
    _age_last_attempt(mirror, -90 * 86_400)

    assert _refresh_reason(mirror, {HANDLE: "Alice Example"}) == "timer"

    # The attempt recorded now counts, even while the old stamp stays ahead.
    db.put_integration_state(mirror, db.CONTACT_REFRESH_ATTEMPT_KEY, {"status": "ok"})
    mirror.commit()

    assert _refresh_reason(mirror, {HANDLE: "Alice Example"}) is None
