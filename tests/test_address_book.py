"""``contacts.build_address_book_from_mirror`` — mixed phone formats."""

import sqlite3

import pytest

from saidwhen import config
from saidwhen.store import contacts, db
from tests._provider_contacts import (
    add_alias,
    create_address_book_source,
    refresh_with,
    use_providers,
    use_real_address_book,
)


def test_10_digit_number_resolves_via_normalized_key(mirror):
    # Display name differs from address so the row is kept by the filter.
    db.upsert_contact(mirror, "5551234567", "Alice Sample")
    mirror.commit()
    ab = contacts.build_address_book_from_mirror(mirror)
    assert ab.get("5551234567") == "Alice Sample"
    assert ab.get("+15551234567") == "Alice Sample"


def test_e164_number_resolves(mirror):
    db.upsert_contact(mirror, "+15551234567", "Bram")
    mirror.commit()
    ab = contacts.build_address_book_from_mirror(mirror)
    assert ab.get("+15551234567") == "Bram"


def test_email_resolves(mirror):
    db.upsert_contact(mirror, "carol@example.com", "Carol")
    mirror.commit()
    ab = contacts.build_address_book_from_mirror(mirror)
    assert ab.get("carol@example.com") == "Carol"


def test_email_stored_with_capitals_resolves_in_any_case(mirror):
    db.upsert_contact(mirror, "Carol@Example.com", "Carol")
    mirror.commit()
    ab = contacts.build_address_book_from_mirror(mirror)
    assert db.lookup_contact_name(ab, "Carol@Example.com") == "Carol"
    assert db.lookup_contact_name(ab, "carol@example.COM") == "Carol"


def test_unresolved_is_skipped(mirror):
    """display_name == address → not a real name → not in address book."""
    # upsert_contact's CASE clause stores address-as-name when that's all we pass.
    mirror.execute(
        "INSERT INTO contacts (handle_id, address, display_name) VALUES (?, ?, ?)",
        (None, "+15559999999", "+15559999999"),
    )
    mirror.commit()
    ab = contacts.build_address_book_from_mirror(mirror)
    assert "+15559999999" not in ab


def test_address_book_fails_closed_above_mirror_row_cap(mirror, monkeypatch):
    db.upsert_contact(mirror, "a@example.com", "A")
    db.upsert_contact(mirror, "b@example.com", "B")
    mirror.commit()
    monkeypatch.setattr(config, "MIRROR_CONTACT_MAX_ROWS", 1)

    with pytest.raises(RuntimeError, match="contact row limit"):
        contacts.build_address_book_from_mirror(mirror)


def test_address_book_fails_closed_on_oversized_mirror_field(mirror, monkeypatch):
    db.upsert_contact(mirror, "a@example.com", "Name is much too long")
    mirror.commit()
    monkeypatch.setattr(config, "MIRROR_CONTACT_MAX_FIELD_CHARS", 16)

    with pytest.raises(RuntimeError, match="invalid display name"):
        contacts.build_address_book_from_mirror(mirror)


def test_contact_refresh_rolls_back_when_snapshot_exceeds_cap(mirror, monkeypatch):
    first = "+15550000001"
    db.upsert_contact(mirror, first, "First")
    db.upsert_contact(mirror, "+15550000002", "Second")
    mirror.commit()
    monkeypatch.setattr(config, "MIRROR_CONTACT_MAX_ROWS", 1)
    use_providers(monkeypatch, apple={first: "Updated"})

    with pytest.raises(RuntimeError, match="contact row limit"):
        db.refresh_contact_names(mirror)

    assert mirror.execute("SELECT COUNT(*) FROM contact_aliases").fetchone()[0] == 0


def test_contact_refresh_rolls_back_oversized_provider_name(mirror, monkeypatch):
    address = "+15550000001"
    db.upsert_contact(mirror, address, "First")
    mirror.commit()
    monkeypatch.setattr(config, "MIRROR_CONTACT_MAX_FIELD_CHARS", 16)
    use_providers(monkeypatch, apple={address: "x" * 17})

    with pytest.raises(RuntimeError, match="oversized field"):
        db.refresh_contact_names(mirror)

    assert mirror.execute("SELECT COUNT(*) FROM contact_aliases").fetchone()[0] == 0
    assert db.get_contact_names(mirror, [address]) == {address: "First"}


def test_successful_empty_apple_snapshot_retires_stale_aliases(mirror, monkeypatch):
    address = "+15550000001"
    db.upsert_contact(mirror, address, "Former Name")
    add_alias(mirror, address, "Former Name", person_key="apple:person-1")
    mirror.commit()

    refresh_with(mirror, monkeypatch, apple=[])

    assert (
        mirror.execute("SELECT is_current FROM contact_aliases WHERE source='apple'").fetchone()[0]
        == 0
    )


def test_address_book_path_with_uri_metacharacters_is_supported(tmp_path):
    source_dir = tmp_path / "source?copy"
    source = source_dir / "AddressBook-v22.abcddb"
    create_address_book_source(source, phones=[(1, "555-123-4567")])

    cards, rows_read = db._read_abcddb_snapshot(source, max_rows=10)

    assert cards == [
        db.ContactCard(
            key="apple:source?copy:1",
            name="Person1 Example",
            addresses=("+15551234567",),
        )
    ]
    assert rows_read == 1


def test_address_book_snapshot_closes_its_connection(tmp_path, monkeypatch):
    source = tmp_path / "AddressBook-v22.abcddb"
    create_address_book_source(source, phones=[(1, "555-123-4567")])
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(db.sqlite3, "connect", tracking_connect)
    db._read_abcddb_snapshot(source, max_rows=10)

    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")


def _load_only_address_book(monkeypatch, root) -> None:
    """Exercise the direct AddressBook path with a failing AppleScript fallback."""
    use_real_address_book(monkeypatch, root)
    monkeypatch.setattr(db, "_run_osascript_bounded", lambda *_args, **_kwargs: (1, ""))


def test_address_book_row_limit_discards_partial_snapshot(tmp_path, monkeypatch):
    root = tmp_path / "Sources"
    create_address_book_source(
        root / "one" / "AddressBook-v22.abcddb",
        phones=[
            (1, "555-123-4567"),
            (2, "555-234-5678"),
        ],
    )
    _load_only_address_book(monkeypatch, root)
    monkeypatch.setattr(db, "_PROVIDER_CONTACT_MAX_ITEMS", 1)

    assert db._load_apple_contacts() == db.ProviderSnapshot()


def test_address_book_field_limit_discards_partial_snapshot(tmp_path, monkeypatch):
    root = tmp_path / "Sources"
    create_address_book_source(
        root / "one" / "AddressBook-v22.abcddb",
        phones=[(1, "555-123-4567")],
    )
    _load_only_address_book(monkeypatch, root)
    monkeypatch.setattr(db, "_PROVIDER_CONTACT_FIELD_MAX_BYTES", 8)

    assert db._load_apple_contacts() == db.ProviderSnapshot()


def test_address_book_discovery_lists_the_root_and_its_source_directories_only(
    tmp_path, monkeypatch
):
    root = tmp_path / "Sources"
    expected = [root / "AddressBook-v22.abcddb", root / "one" / "AddressBook-v23.abcddb"]
    # A source directory also holds image directories, which are not searched.
    for database in (*expected, root / "one" / "Images" / "AddressBook-v22.abcddb"):
        database.parent.mkdir(parents=True, exist_ok=True)
        database.write_bytes(b"synthetic")
    (root / "one" / "AddressBook-v23.abcddb-wal").write_bytes(b"synthetic")
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", root)

    assert db._addressbook_databases() == expected


def test_address_book_database_limit_uses_bounded_fallback(tmp_path, monkeypatch):
    root = tmp_path / "Sources"
    create_address_book_source(
        root / "one" / "AddressBook-v22.abcddb",
        phones=[(1, "555-123-4567")],
    )
    create_address_book_source(
        root / "two" / "AddressBook-v22.abcddb",
        phones=[(2, "555-234-5678")],
    )
    use_real_address_book(monkeypatch, root)
    monkeypatch.setattr(db, "_APPLE_CONTACT_DB_MAX_FILES", 1)
    monkeypatch.setattr(
        db,
        "_run_osascript_bounded",
        lambda *_args, **_kwargs: (0, ""),
    )

    # The fallback answered with an empty address book: a successful read
    # that covers phones only, so it retires nothing.
    assert db._load_apple_contacts() == db.ProviderSnapshot(ok=True, complete=False)


def test_applescript_contact_parser_rejects_item_cardinality(monkeypatch):
    monkeypatch.setattr(db, "_PROVIDER_CONTACT_MAX_ITEMS", 2)

    with pytest.raises(RuntimeError, match="item limit"):
        db._parse_applescript_contact_list("+15550000001|One, +15550000002|Two, +15550000003|Three")


def test_osascript_helper_bounds_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        db.bounded_subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            db.bounded_subprocess.ProcessOutputLimitError("bounded")
        ),
    )

    with pytest.raises(RuntimeError, match="safety limit"):
        db._run_osascript_bounded([], max_output_bytes=32)


def test_osascript_helper_runs_the_fixed_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    observed = {}

    def fake_run(args, **kwargs):
        observed.update({"args": args, **kwargs})
        return db.bounded_subprocess.ProcessResult(
            tuple(args),
            0,
            b"+15551234567\n",
            b"",
        )

    monkeypatch.setattr(db.bounded_subprocess, "run", fake_run)

    returncode, output = db._run_osascript_bounded(["-e", "return 1"], max_output_bytes=1024)

    assert returncode == 0
    assert output == "+15551234567\n"
    assert observed["args"] == [db._OSASCRIPT, "-e", "return 1"]
    assert observed["max_output_bytes"] == 1024
