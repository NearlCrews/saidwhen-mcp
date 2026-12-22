"""Action scanner dedupe + watermark behavior.

These tests build an in-memory mirror that looks like the real one and
exercise ``action_scanner.fetch_new_messages``.
"""

import json
import sqlite3
import stat

import pytest

from saidwhen import config
from saidwhen.actions import scanner as action_scanner
from saidwhen.store import db
from tests._helpers import action_status, new_messages, reserve_candidate

pytestmark = pytest.mark.usefixtures("no_date_has_passed")


@pytest.fixture
def mirror(mirror, tmp_path, monkeypatch):
    """The shared empty mirror with one chat and a per-test scanner state file."""
    monkeypatch.setattr(action_scanner, "STATE_FILE", tmp_path / "scanner_state.json")
    conn = mirror
    # Insert a chat so the LEFT JOIN in fetch_new_messages finds something.
    conn.execute(
        "INSERT INTO chats (chat_id, guid, display_name, participants) VALUES (?, ?, ?, ?)",
        (1, "chat-1", "Test", "+15551112222"),
    )
    conn.commit()
    return conn


def _insert_msg(
    conn: sqlite3.Connection,
    rowid: int,
    text: str,
    date_unix: float,
    is_from_me: int = 0,
    *,
    date_edited: int | None = None,
    date_retracted: int | None = None,
    associated_message_type: int | None = None,
) -> None:
    db.upsert_messages(
        conn,
        [
            {
                "rowid": rowid,
                "guid": f"g-{rowid}",
                "date_apple": int(date_unix * 1e9),
                "date_unix": date_unix,
                "sender_handle": "+15551112222",
                "is_from_me": is_from_me,
                "text": text,
                "chat_id": 1,
                "service": "iMessage",
                "date_edited": date_edited,
                "date_retracted": date_retracted,
                "associated_message_type": associated_message_type,
            }
        ],
    )


def test_rowid_watermark_dedupes_across_runs(monkeypatch, mirror):
    """Inserting 600 rows and running fetch twice must not re-return rows."""
    monkeypatch.setattr(config, "ACTION_MAX_MESSAGES_PER_RUN", 1_000)
    monkeypatch.setattr(config, "ACTION_MAX_COMPLETION_REQUESTS_PER_RUN", 1_000)
    for rid in range(1, 601):
        _insert_msg(mirror, rid, f"message {rid}", 1_700_000_000.0 + rid)
    mirror.commit()

    first = new_messages(since_unix=0, since_rowid=0)
    assert len(first) == 600
    max_rowid = max(m["rowid"] for m in first)

    # Second run with the watermark advanced to the last seen rowid.
    second = new_messages(
        since_unix=0,
        since_rowid=max_rowid,
    )
    assert second == []


def test_action_scan_caps_message_text_at_sql_read_boundary(mirror):
    _insert_msg(
        mirror,
        1,
        "x" * (config.ACTION_MAX_MESSAGE_BYTES + 100),
        1_700_000_001.0,
    )
    mirror.commit()

    messages = new_messages(0, 0)

    assert len(messages) == 1
    assert messages[0]["text"].endswith("…[truncated]")
    assert len(messages[0]["text"].encode("utf-8")) <= config.ACTION_MAX_MESSAGE_BYTES


def test_scanner_message_cap_counts_utf8_bytes(mirror, monkeypatch):
    monkeypatch.setattr(config, "ACTION_MAX_MESSAGE_BYTES", 256)
    _insert_msg(mirror, 1, "😀" * 1_000, 1_700_000_000.0)
    mirror.commit()

    messages = new_messages(0, 0)

    assert messages[0]["text"].endswith("…[truncated]")
    assert len(messages[0]["text"].encode("utf-8")) <= 256


def test_action_lock_refuses_symlink_without_truncating_target(
    tmp_path,
    monkeypatch,
):
    target = tmp_path / "sentinel.txt"
    target.write_text("do not truncate", encoding="utf-8")
    lock_path = tmp_path / "scanner.lock"
    lock_path.symlink_to(target)
    monkeypatch.setattr(action_scanner, "_LOCK_FILE", lock_path)

    with pytest.raises(RuntimeError, match="safely open private lock"):
        action_scanner._acquire_run_lock()

    assert target.read_text(encoding="utf-8") == "do not truncate"


def test_action_lock_is_owner_only(tmp_path, monkeypatch):
    lock_path = tmp_path / "scanner.lock"
    lock_path.write_text("", encoding="utf-8")
    lock_path.chmod(0o644)
    monkeypatch.setattr(action_scanner, "_LOCK_FILE", lock_path)

    lock = action_scanner._acquire_run_lock()
    try:
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
    finally:
        lock.close()


def test_explicit_action_run_reports_busy_lock_as_failure(monkeypatch, capsys):
    monkeypatch.setattr(
        action_scanner,
        "_acquire_run_lock",
        lambda: (_ for _ in ()).throw(action_scanner._RunLockBusyError),
    )
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--dry-run"])

    assert action_scanner.main() == 75
    assert "no work was performed" in capsys.readouterr().err


def test_scheduled_action_run_treats_busy_lock_as_clean_noop(monkeypatch, capsys):
    monkeypatch.setattr(
        action_scanner,
        "_acquire_run_lock",
        lambda: (_ for _ in ()).throw(action_scanner._RunLockBusyError),
    )
    monkeypatch.setattr("sys.argv", ["saidwhen-actions"])

    assert action_scanner.main() == 0
    assert "no work was performed" in capsys.readouterr().err


def test_rowid_watermark_keeps_delayed_older_timestamp(mirror):
    """A newly synced row must not be lost merely because its date is old."""
    _insert_msg(mirror, 1, "first message", 1_700_000_100.0)
    _insert_msg(mirror, 2, "delayed message", 1_600_000_000.0)
    mirror.commit()

    kept = new_messages(
        since_unix=1_700_000_100.0,
        since_rowid=1,
    )

    assert [message["rowid"] for message in kept] == [2]


def test_per_run_cap_leaves_backlog_for_next_watermark(monkeypatch, mirror):
    monkeypatch.setattr(config, "ACTION_MAX_MESSAGES_PER_RUN", 2)
    for rowid in range(1, 6):
        _insert_msg(mirror, rowid, f"message {rowid}", 1_700_000_000.0 + rowid)
    mirror.commit()

    first = new_messages(0, 0)
    second = new_messages(
        since_unix=0,
        since_rowid=max(message["rowid"] for message in first),
    )
    third = new_messages(
        since_unix=0,
        since_rowid=max(message["rowid"] for message in second),
    )

    assert [message["rowid"] for message in first] == [1, 2]
    assert [message["rowid"] for message in second] == [3, 4]
    assert [message["rowid"] for message in third] == [5]


def test_edit_cursor_is_bounded_and_uses_rowid_to_break_epoch_ties(
    monkeypatch,
    mirror,
):
    monkeypatch.setattr(config, "ACTION_MAX_MESSAGES_PER_RUN", 2)
    monkeypatch.setattr(config, "ACTION_MAX_COMPLETION_REQUESTS_PER_RUN", 2)
    _insert_msg(mirror, 1, "edited one", 100.0, date_edited=50)
    _insert_msg(mirror, 2, "edited two", 200.0, date_edited=50)
    _insert_msg(mirror, 3, "edited three", 300.0, date_edited=51)
    mirror.commit()

    first_messages, first_meta = action_scanner.fetch_new_messages(
        0,
        999,
        since_revision_apple=0,
        since_revision_rowid=0,
        use_rowid_watermark=True,
    )
    second_messages, second_meta = action_scanner.fetch_new_messages(
        0,
        999,
        since_revision_apple=first_meta.revisions[-1].revision_apple,
        since_revision_rowid=first_meta.revisions[-1].rowid,
        use_rowid_watermark=True,
    )

    assert [message["rowid"] for message in first_messages] == [1, 2]
    assert [(item.revision_apple, item.rowid) for item in first_meta.revisions] == [
        (50, 1),
        (50, 2),
    ]
    assert [message["rowid"] for message in second_messages] == [3]
    assert [(item.revision_apple, item.rowid) for item in second_meta.revisions] == [(51, 3)]


def test_retraction_is_metadata_only_and_never_a_trigger(mirror):
    _insert_msg(
        mirror,
        1,
        "[unsent]",
        100.0,
        date_retracted=77,
    )
    mirror.commit()

    messages, metadata = action_scanner.fetch_new_messages(
        0,
        999,
        since_revision_apple=0,
        use_rowid_watermark=True,
    )

    assert messages == []
    assert metadata.revisions == (
        action_scanner._MessageRevision(
            rowid=1,
            revision_apple=77,
            retracted=True,
        ),
    )


def test_each_distant_same_chat_burst_gets_its_own_short_outbound_context(
    mirror,
):
    _insert_msg(mirror, 1, "first actionable trigger", 1_000.0)
    _insert_msg(mirror, 2, "ok", 1_990.0, is_from_me=1)
    _insert_msg(mirror, 3, "yes", 1_995.0)
    _insert_msg(mirror, 4, "second actionable trigger", 2_000.0)
    mirror.commit()

    selected = new_messages(0, 0)
    built = action_scanner._build_bursts_with_context(selected)
    later = next(
        burst for burst in built if any(message["rowid"] == 4 for message in burst.messages)
    )

    assert [message["rowid"] for message in later.messages] == [2, 3, 4]
    assert [message["is_context"] for message in later.messages] == [
        True,
        True,
        False,
    ]


def test_min_chars_configurable(monkeypatch, mirror):
    """Raising ACTION_MIN_CHARS drops short messages; lowering keeps them."""
    _insert_msg(mirror, 1, "pay rent", 1_700_000_000.0)  # 8 chars
    _insert_msg(mirror, 2, "pick up child at 5", 1_700_000_100.0)
    mirror.commit()

    monkeypatch.setattr(config, "ACTION_MIN_CHARS", 4)
    kept = new_messages(0, 0)
    assert len(kept) == 2

    monkeypatch.setattr(config, "ACTION_MIN_CHARS", 12)
    kept = new_messages(0, 0)
    assert [m["text"] for m in kept] == ["pick up child at 5"]


def test_skips_outbound(mirror):
    """Messages with is_from_me=1 are skipped entirely."""
    _insert_msg(mirror, 1, "hi", 1_700_000_000.0, is_from_me=1)
    _insert_msg(mirror, 2, "hello", 1_700_000_100.0, is_from_me=0)
    mirror.commit()
    kept = new_messages(0, 0)
    assert len(kept) == 1
    assert kept[0]["text"] == "hello"


def test_tapbacks_advance_boundary_but_never_become_action_triggers(mirror):
    _insert_msg(
        mirror,
        1,
        'Loved "Dinner Tuesday at 7"',
        1_700_000_000.0,
        associated_message_type=2000,
    )
    _insert_msg(mirror, 2, "Actual dinner Tuesday at 7", 1_700_000_100.0)
    mirror.commit()

    kept, metadata = action_scanner.fetch_new_messages(0)

    assert [message["rowid"] for message in kept] == [2]
    assert metadata.observed_max_rowid == 2


@pytest.mark.parametrize("reaction_type", [3007, 3999])
def test_full_reserved_reaction_range_never_becomes_action_trigger(mirror, reaction_type):
    _insert_msg(
        mirror,
        1,
        "provider reaction metadata",
        1_700_000_000.0,
        associated_message_type=reaction_type,
    )
    mirror.commit()

    kept, metadata = action_scanner.fetch_new_messages(0)

    assert kept == []
    assert metadata.observed_max_rowid == 1


def test_action_log_records_completed_action(mirror):
    action = action_scanner.Action(
        type="calendar_event",
        title="Dentist",
        sender="Alice",
        confidence=0.9,
        date="2026-05-01",
        time="10:00",
        source_rowids=[7],
    )
    fingerprint = action_scanner._action_fingerprint(action)
    reserve_candidate(mirror, action)
    assert action_status(mirror, fingerprint) == "reserved"
    event_id = action_scanner._calendar_event_id(fingerprint)
    action_scanner._mark_action_created(mirror, fingerprint, event_id)
    assert action_status(mirror, fingerprint) == "created"
    assert event_id.startswith("imsg")


def test_retracted_trigger_invalidates_reserved_snapshot_before_delivery(
    monkeypatch,
    mirror,
):
    _insert_msg(mirror, 1, "remind me tomorrow", 100.0)
    mirror.commit()
    action = action_scanner.Action(
        type="reminder",
        title="Tomorrow",
        sender="Contact",
        confidence=0.9,
        source_rowids=[1],
        source_revision=0,
    )

    # The source changes after extraction but before the external boundary.
    _insert_msg(
        mirror,
        1,
        "[unsent]",
        100.0,
        date_retracted=80,
    )
    mirror.commit()
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: pytest.fail(
            "a retracted trigger must never cross the external boundary"
        ),
    )

    assert (
        action_scanner._deliver_actions(
            [action],
            dry_run=False,
            trigger_rowids=[1],
            trigger_revisions={1: 0},
        )
        is True
    )
    row = mirror.execute(
        """
        SELECT status, payload_json
        FROM action_log
        WHERE trigger_rowid = 1
        """
    ).fetchone()
    assert row["status"] == "superseded"
    assert row["payload_json"] is None
    assert (
        mirror.execute(
            "SELECT COUNT(*) FROM action_extraction_batches WHERE trigger_rowid=1"
        ).fetchone()[0]
        == 0
    )


def test_current_edit_snapshot_is_not_invalidated_again(mirror):
    _insert_msg(mirror, 1, "edited reminder", 100.0, date_edited=80)
    mirror.commit()
    action = action_scanner.Action(
        type="reminder",
        title="Edited",
        sender="Contact",
        confidence=0.9,
        source_rowids=[1],
        source_revision=80,
    )
    action_scanner._reserve_action_batches(
        mirror,
        [action],
        [1],
        authoritative_refresh_rowids=[1],
        trigger_revisions={1: 80},
    )
    revision = action_scanner._MessageRevision(
        rowid=1,
        revision_apple=80,
        retracted=False,
    )

    assert action_scanner._prepare_scan_revisions([revision], dry_run=False) is True

    snapshot = mirror.execute(
        """
        SELECT candidate_keys_json
        FROM action_extraction_batches
        WHERE trigger_rowid=1
        """
    ).fetchone()
    assert snapshot is not None
    decoded = action_scanner._decode_action_snapshot(snapshot["candidate_keys_json"])
    assert decoded.source_revision == 80


def test_actionable_edit_after_created_write_is_queued_for_review(
    monkeypatch,
    mirror,
):
    _insert_msg(mirror, 1, "original reminder", 100.0)
    mirror.commit()
    original = action_scanner.Action(
        type="reminder",
        title="Original",
        sender="Contact",
        confidence=0.9,
        source_rowids=[1],
        source_revision=0,
    )
    action_scanner._reserve_action_batches(
        mirror,
        [original],
        [1],
        trigger_revisions={1: 0},
    )
    original_key = action_scanner._action_fingerprint(original)
    action_scanner._mark_action_created(mirror, original_key, None)

    _insert_msg(mirror, 1, "edited actionable reminder", 100.0, date_edited=80)
    mirror.commit()
    revision = action_scanner._MessageRevision(
        rowid=1,
        revision_apple=80,
        retracted=False,
    )
    assert action_scanner._prepare_scan_revisions([revision], dry_run=False) is True
    edited = action_scanner.Action(
        type="reminder",
        title="Edited",
        sender="Contact",
        confidence=0.9,
        source_rowids=[1],
        source_revision=80,
    )
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: pytest.fail(
            "an edit after a finalized write requires manual review"
        ),
    )

    assert (
        action_scanner._deliver_actions(
            [edited],
            dry_run=False,
            trigger_rowids=[1],
            authoritative_refresh_rowids=[1],
            trigger_revisions={1: 80},
        )
        is False
    )

    assert action_scanner._action_fingerprint(edited) != original_key
    assert (
        mirror.execute(
            "SELECT COUNT(*) FROM action_log WHERE trigger_rowid=1 AND status='created'"
        ).fetchone()[0]
        == 1
    )
    assert (
        mirror.execute(
            "SELECT COUNT(*) FROM action_log WHERE trigger_rowid=1 AND status='needs_review'"
        ).fetchone()[0]
        == 1
    )


def test_pending_reminder_is_marked_for_review_not_retried(monkeypatch, mirror):
    action = action_scanner.Action(
        type="reminder",
        title="Check something",
        sender="Contact",
        confidence=0.9,
        source_rowids=[9],
    )
    fingerprint = action_scanner._action_fingerprint(action)
    reserve_candidate(mirror, action)
    action_scanner._mark_action_attempting(mirror, fingerprint)
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: pytest.fail("uncertain reminder must not retry"),
    )

    failed = action_scanner._deliver_actions([action], dry_run=False)

    assert failed is False
    assert action_status(mirror, fingerprint) == "needs_review"


def test_retry_uses_first_persisted_calendar_payload_and_event_id(
    monkeypatch,
    mirror,
):
    original = action_scanner.Action(
        type="calendar_event",
        title="Original title",
        sender="Contact",
        confidence=0.9,
        date="2026-05-01",
        time="10:00",
        source_rowids=[21],
    )
    changed = action_scanner.Action(
        type="calendar_event",
        title="Changed model wording",
        sender="Contact",
        confidence=0.95,
        date="2026-06-02",
        time="14:30",
        source_rowids=[21],
    )
    calls: list[tuple[str, str | None, str | None]] = []

    def _process(action, *, dry_run=False, event_id=None):
        calls.append((action.title, action.date, event_id))
        return len(calls) > 1

    monkeypatch.setattr(action_scanner, "process_action", _process)

    assert action_scanner._deliver_actions([original], dry_run=False) is True
    assert action_scanner._deliver_actions([changed], dry_run=False) is False

    assert [call[:2] for call in calls] == [
        ("Original title", "2026-05-01"),
        ("Original title", "2026-05-01"),
    ]
    assert calls[0][2] == calls[1][2]
    assert calls[0][2] == action_scanner._calendar_event_id(
        action_scanner._action_fingerprint(original)
    )


def test_pending_calendar_replays_when_model_omits_candidate(monkeypatch, mirror):
    action = action_scanner.Action(
        type="calendar_event",
        title="Persisted event",
        sender="Contact",
        confidence=0.9,
        date="2026-05-01",
        source_rowids=[22],
    )
    fingerprint = action_scanner._action_fingerprint(action)
    reserve_candidate(mirror, action)
    calls: list[str] = []
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda persisted, *, dry_run=False, event_id=None: (
            calls.append(f"{persisted.title}:{event_id}") or True
        ),
    )

    failed = action_scanner._deliver_actions(
        [],
        dry_run=False,
        trigger_rowids=[22],
    )

    assert failed is False
    assert calls == [f"Persisted event:{action_scanner._calendar_event_id(fingerprint)}"]
    assert action_status(mirror, fingerprint) == "created"


def test_retry_ignores_inserted_or_reordered_model_candidates(monkeypatch, mirror):
    original = action_scanner.Action(
        type="calendar_event",
        title="Original B",
        sender="Contact",
        confidence=0.9,
        date="2026-05-02",
        source_rowids=[222],
        candidate_ordinal=0,
    )
    inserted = action_scanner.Action(
        type="calendar_event",
        title="Inserted A",
        sender="Contact",
        confidence=0.9,
        date="2026-05-01",
        source_rowids=[222],
        candidate_ordinal=0,
    )
    shifted_original = action_scanner.Action(
        type="calendar_event",
        title="Original B, changed wording",
        sender="Contact",
        confidence=0.95,
        date="2026-06-02",
        source_rowids=[222],
        candidate_ordinal=1,
    )
    delivered: list[str] = []

    def process(action, *, dry_run=False, event_id=None):
        delivered.append(f"{action.title}:{event_id}")
        return len(delivered) > 1

    monkeypatch.setattr(action_scanner, "process_action", process)

    assert (
        action_scanner._deliver_actions(
            [original],
            dry_run=False,
            trigger_rowids=[222],
        )
        is True
    )
    assert (
        action_scanner._deliver_actions(
            [inserted, shifted_original],
            dry_run=False,
            trigger_rowids=[222],
        )
        is False
    )

    assert [item.split(":", 1)[0] for item in delivered] == [
        "Original B",
        "Original B",
    ]
    assert delivered[0].split(":", 1)[1] == delivered[1].split(":", 1)[1]
    assert (
        mirror.execute("SELECT COUNT(*) FROM action_log WHERE trigger_rowid=222").fetchone()[0] == 1
    )


def test_empty_action_snapshot_is_authoritative(monkeypatch, mirror):
    later = action_scanner.Action(
        type="reminder",
        title="Model added this later",
        sender="Contact",
        confidence=0.9,
        source_rowids=[223],
    )
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: pytest.fail("later candidate must be ignored"),
    )

    assert (
        action_scanner._deliver_actions(
            [],
            dry_run=False,
            trigger_rowids=[223],
        )
        is False
    )
    assert (
        action_scanner._deliver_actions(
            [later],
            dry_run=False,
            trigger_rowids=[223],
        )
        is False
    )
    snapshot = mirror.execute(
        """
        SELECT candidate_keys_json
        FROM action_extraction_batches
        WHERE trigger_rowid=223
        """
    ).fetchone()
    assert snapshot["candidate_keys_json"] == "[]"
    assert (
        mirror.execute("SELECT COUNT(*) FROM action_log WHERE trigger_rowid=223").fetchone()[0] == 0
    )


def test_uncertain_action_has_supported_redacted_review_flow(
    monkeypatch,
    mirror,
    capsys,
):
    action = action_scanner.Action(
        type="reminder",
        title="Private reminder title",
        sender="Contact",
        confidence=0.9,
        source_rowids=[224],
    )
    key = action_scanner._action_fingerprint(action)
    reserve_candidate(mirror, action)
    action_scanner._mark_action_needs_review(mirror, key)

    assert action_scanner._list_action_reviews(limit=25, offset=0) == 0
    review_output = capsys.readouterr().out
    assert key in review_output
    assert "Private reminder title" not in review_output
    assert "[redacted:" in review_output

    assert action_scanner._resolve_action_review(key, "dismissed") == 0
    assert action_status(mirror, key) == "dismissed"
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: pytest.fail("dismissed action must not retry"),
    )
    assert (
        action_scanner._deliver_actions(
            [action],
            dry_run=False,
            trigger_rowids=[224],
        )
        is False
    )


def test_crash_after_first_reminder_attempt_preserves_unattempted_candidates(
    monkeypatch,
    mirror,
):
    first = action_scanner.Action(
        type="reminder",
        title="First reminder",
        sender="Contact",
        confidence=0.9,
        source_rowids=[225],
        candidate_ordinal=0,
    )
    second = action_scanner.Action(
        type="reminder",
        title="Second reminder",
        sender="Contact",
        confidence=0.9,
        source_rowids=[225],
        candidate_ordinal=1,
    )
    calls: list[str] = []

    def crash_on_first(action, *, dry_run=False, event_id=None):
        calls.append(action.title)
        raise KeyboardInterrupt

    monkeypatch.setattr(action_scanner, "process_action", crash_on_first)
    with pytest.raises(KeyboardInterrupt):
        action_scanner._deliver_actions(
            [first, second],
            dry_run=False,
            trigger_rowids=[225],
        )

    assert (
        action_status(
            mirror,
            action_scanner._action_fingerprint(first),
        )
        == "attempting"
    )
    assert (
        action_status(
            mirror,
            action_scanner._action_fingerprint(second),
        )
        == "reserved"
    )

    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda action, *, dry_run=False, event_id=None: calls.append(action.title) or True,
    )
    assert (
        action_scanner._deliver_actions(
            [first, second],
            dry_run=False,
            trigger_rowids=[225],
        )
        is False
    )

    assert calls == ["First reminder", "Second reminder"]
    assert (
        action_status(
            mirror,
            action_scanner._action_fingerprint(first),
        )
        == "needs_review"
    )
    assert (
        action_status(
            mirror,
            action_scanner._action_fingerprint(second),
        )
        == "created"
    )


def test_changed_reminder_wording_never_retries_uncertain_write(
    monkeypatch,
    mirror,
):
    original = action_scanner.Action(
        type="reminder",
        title="Original reminder",
        sender="Contact",
        confidence=0.9,
        source_rowids=[23],
    )
    changed = action_scanner.Action(
        type="reminder",
        title="Changed reminder",
        sender="Contact",
        confidence=0.9,
        date="2027-01-01",
        source_rowids=[23],
    )
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: False,
    )
    assert action_scanner._deliver_actions([original], dry_run=False) is True
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: pytest.fail("uncertain reminder must never be retried"),
    )

    assert action_scanner._deliver_actions([changed], dry_run=False) is False
    assert (
        action_status(
            mirror,
            action_scanner._action_fingerprint(original),
        )
        == "needs_review"
    )


def test_multiple_same_type_actions_per_trigger_remain_distinct(
    monkeypatch,
    mirror,
):
    first = action_scanner.Action(
        type="calendar_event",
        title="First",
        sender="Contact",
        confidence=0.9,
        date="2026-05-01",
        source_rowids=[24],
        candidate_ordinal=0,
    )
    second = action_scanner.Action(
        type="calendar_event",
        title="Second",
        sender="Contact",
        confidence=0.9,
        date="2026-05-02",
        source_rowids=[24],
        candidate_ordinal=1,
    )
    event_ids: list[str | None] = []
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda _action, *, dry_run=False, event_id=None: event_ids.append(event_id) or True,
    )

    assert (
        action_scanner._deliver_actions(
            [first, second],
            dry_run=False,
        )
        is False
    )

    assert len(event_ids) == 2
    assert len(set(event_ids)) == 2
    assert (
        mirror.execute("SELECT COUNT(*) FROM action_log WHERE status='created'").fetchone()[0] == 2
    )


def test_external_success_with_status_write_failure_keeps_retry_window(
    monkeypatch,
    mirror,
    capsys,
):
    action = action_scanner.Action(
        type="calendar_event",
        title="Status failure",
        sender="Contact",
        confidence=0.9,
        date="2026-05-01",
        source_rowids=[25],
    )
    monkeypatch.setattr(
        action_scanner,
        "process_action",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        action_scanner,
        "_mark_action_created",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("SECRET DB DETAIL")
        ),
    )

    assert action_scanner._deliver_actions([action], dry_run=False) is True
    assert "SECRET DB DETAIL" not in capsys.readouterr().err


def test_v9_migration_preserves_legacy_completed_deduplication():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE action_log (
            fingerprint TEXT PRIMARY KEY,
            source_rowids TEXT NOT NULL,
            action_type TEXT NOT NULL,
            status TEXT NOT NULL,
            external_id TEXT,
            updated_unix REAL NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO action_log VALUES (?, ?, ?, ?, ?, ?)",
        ("old-model-dependent-key", "[31]", "calendar_event", "created", "id", 1.0),
    )
    conn.execute(
        "INSERT INTO action_log VALUES (?, ?, ?, ?, ?, ?)",
        ("old-batch-key", "[41, 42]", "reminder", "created", None, 2.0),
    )
    conn.execute(
        "INSERT INTO action_log VALUES (?, ?, ?, ?, ?, ?)",
        ("old-pending-key", "[51]", "reminder", "pending", None, 3.0),
    )

    db._migrate_v9_durable_action_candidates(conn)
    changed = action_scanner.Action(
        type="calendar_event",
        title="Completely different wording",
        sender="Contact",
        confidence=0.9,
        date="2030-12-31",
        source_rowids=[31],
    )
    stable_key = action_scanner._action_fingerprint(changed)

    assert action_status(conn, stable_key) == "created"
    row = conn.execute(
        """
        SELECT candidate_key, payload_json
        FROM action_log
        WHERE fingerprint = 'old-model-dependent-key'
        """
    ).fetchone()
    assert row["candidate_key"] == stable_key
    assert row["payload_json"] is None

    legacy_batch_candidate = action_scanner.Action(
        type="reminder",
        title="Changed batch wording",
        sender="Contact",
        confidence=0.9,
        source_rowids=[42],
        source_revision=0,
    )
    current_key = action_scanner._action_fingerprint(legacy_batch_candidate)
    record, inserted = reserve_candidate(
        conn,
        legacy_batch_candidate,
    )
    assert inserted is False
    assert record.fingerprint == "old-batch-key"
    assert conn.execute("SELECT COUNT(*) FROM action_log").fetchone()[0] == 3
    assert (
        action_status(
            conn,
            current_key,
        )
        == "created"
    )
    pending_candidate = action_scanner.Action(
        type="reminder",
        title="Changed pending wording",
        sender="Contact",
        confidence=0.9,
        source_rowids=[51],
    )
    assert (
        action_status(
            conn,
            action_scanner._action_fingerprint(pending_candidate),
        )
        == "needs_review"
    )


def test_live_writes_require_both_gates():
    assert (
        action_scanner._resolve_dry_run(
            live_requested=False,
            actions_enabled=True,
        )
        is True
    )
    assert (
        action_scanner._resolve_dry_run(
            live_requested=True,
            actions_enabled=True,
        )
        is False
    )
    with pytest.raises(ValueError, match="requires"):
        action_scanner._resolve_dry_run(
            live_requested=True,
            actions_enabled=False,
        )


def test_corrupt_state_fails_closed(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    state_file.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(action_scanner, "STATE_FILE", state_file)

    with pytest.raises(RuntimeError, match="unreadable"):
        action_scanner.load_state()


def test_state_round_trips_composite_revision_cursor(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(action_scanner, "STATE_FILE", state_file)
    action_scanner.save_state(
        {
            "last_scan_unix": 10.0,
            "last_rowid": 20,
            "rowid_watermark_initialized": True,
            "last_revision_apple": 30,
            "last_revision_rowid": 40,
        }
    )

    state = action_scanner.load_state()

    assert state["last_revision_apple"] == 30
    assert state["last_revision_rowid"] == 40
    assert state["revision_watermark_initialized"] is True


def test_entrypoint_sanitizes_operational_exception(monkeypatch, capsys):
    monkeypatch.setattr(
        action_scanner,
        "main",
        lambda: (_ for _ in ()).throw(RuntimeError("/private/path: secret provider payload")),
    )

    assert action_scanner._entrypoint() == 1
    stderr = capsys.readouterr().err
    assert "RuntimeError" in stderr
    assert "/private/path" not in stderr
    assert "secret provider payload" not in stderr


def test_broken_state_symlink_fails_closed(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    state_file.symlink_to(tmp_path / "missing-target.json")
    monkeypatch.setattr(action_scanner, "STATE_FILE", state_file)

    with pytest.raises(RuntimeError, match="unreadable"):
        action_scanner.load_state()


def test_scan_is_refused_without_the_actions_opt_in(monkeypatch, capsys):
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    for name in ("load_state", "fetch_new_messages", "extract_actions"):
        monkeypatch.setattr(
            action_scanner,
            name,
            lambda *_args, _name=name, **_kwargs: pytest.fail(f"{_name} ran while disabled"),
        )
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--dry-run"])

    assert action_scanner.main() == 2
    assert "IMSG_ACTIONS_ENABLED=1" in capsys.readouterr().err


def test_dry_run_with_no_messages_never_advances_state(monkeypatch):
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(
        action_scanner,
        "load_state",
        lambda: {
            "last_scan_unix": 0,
            "last_rowid": 0,
        },
    )
    monkeypatch.setattr(
        action_scanner,
        "fetch_new_messages",
        lambda *_args, **_kwargs: ([], action_scanner._ActionScanMetadata(observed_max_rowid=0)),
    )
    monkeypatch.setattr(
        action_scanner,
        "save_state",
        lambda *_: pytest.fail("dry-run must not advance watermarks"),
    )
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--dry-run"])

    assert action_scanner.main() == 0


def test_empty_first_live_scan_establishes_safe_rowid_boundary(
    monkeypatch,
    mirror,
    tmp_path,
):
    """A later high-rowid/old-date sync must be selected by ROWID."""
    old_timestamp = 1_600_000_000.0
    _insert_msg(mirror, 99, "outside initial lookback", old_timestamp)
    mirror.commit()
    state_file = tmp_path / "scanner-state.json"
    monkeypatch.setattr(action_scanner, "STATE_FILE", state_file)
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live"])

    assert action_scanner.main() == 0
    state = action_scanner.load_state()
    assert state["last_rowid"] == 99
    assert state["rowid_watermark_initialized"] is True

    _insert_msg(mirror, 100, "delayed old message", old_timestamp)
    mirror.commit()
    messages = new_messages(
        state["last_scan_unix"],
        state["last_rowid"],
        use_rowid_watermark=state["rowid_watermark_initialized"],
    )

    assert [message["rowid"] for message in messages] == [100]


def test_first_live_scan_seeds_revision_boundary_without_replaying_old_edit(
    monkeypatch,
    mirror,
    tmp_path,
):
    now = 2_000_000_000.0
    _insert_msg(
        mirror,
        1,
        "historical edited request",
        1_600_000_000.0,
        date_edited=50,
    )
    _insert_msg(mirror, 2, "recent normal request", now - 60)
    mirror.commit()
    state_file = tmp_path / "scanner-state.json"
    monkeypatch.setattr(action_scanner, "STATE_FILE", state_file)
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(action_scanner.time, "time", lambda: now)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    selected_runs: list[list[int]] = []

    def capture_bursts(messages):
        selected_runs.append([message["rowid"] for message in messages])
        return []

    monkeypatch.setattr(
        action_scanner,
        "_build_bursts_with_context",
        capture_bursts,
    )
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live"])

    assert action_scanner.main() == 0
    first_state = action_scanner.load_state()
    assert first_state["last_rowid"] == 2
    assert first_state["last_revision_apple"] == 50
    assert first_state["last_revision_rowid"] == 1
    assert first_state["revision_watermark_initialized"] is True

    assert action_scanner.main() == 0
    assert selected_runs == [[2]]
    assert (
        mirror.execute(
            "SELECT COUNT(*) FROM action_extraction_batches WHERE trigger_rowid=1"
        ).fetchone()[0]
        == 0
    )


def test_legacy_state_seeds_revision_boundary_without_replaying_old_edit(
    monkeypatch,
    mirror,
    tmp_path,
):
    now = 2_000_000_000.0
    _insert_msg(
        mirror,
        1,
        "historical edited request",
        1_600_000_000.0,
        date_edited=50,
    )
    _insert_msg(mirror, 101, "new request after legacy watermark", now - 60)
    mirror.commit()
    state_file = tmp_path / "scanner-state.json"
    config.atomic_write_json(
        state_file,
        {
            "last_scan_unix": now - 120,
            "last_rowid": 100,
            "rowid_watermark_initialized": True,
        },
    )
    monkeypatch.setattr(action_scanner, "STATE_FILE", state_file)
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(action_scanner.time, "time", lambda: now)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    selected_runs: list[list[int]] = []

    def capture_bursts(messages):
        selected_runs.append([message["rowid"] for message in messages])
        return []

    monkeypatch.setattr(
        action_scanner,
        "_build_bursts_with_context",
        capture_bursts,
    )
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live"])

    assert action_scanner.main() == 0
    migrated = action_scanner.load_state()
    assert selected_runs == [[101]]
    assert migrated["last_revision_apple"] == 50
    assert migrated["last_revision_rowid"] == 1
    assert migrated["revision_watermark_initialized"] is True


def test_initialized_zero_rowid_uses_rowid_not_timestamp(mirror):
    _insert_msg(mirror, 1, "delayed old message", 1_600_000_000.0)
    mirror.commit()

    messages = new_messages(
        since_unix=2_000_000_000.0,
        since_rowid=0,
        use_rowid_watermark=True,
    )

    assert [message["rowid"] for message in messages] == [1]


def test_context_read_failure_does_not_advance_watermark(
    monkeypatch,
    capsys,
):
    monkeypatch.setattr(action_scanner, "_acquire_run_lock", object)
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(
        action_scanner,
        "load_state",
        lambda: {
            "last_scan_unix": 1.0,
            "last_rowid": 0,
            "rowid_watermark_initialized": True,
        },
    )
    message = {
        "rowid": 41,
        "date_unix": 2.0,
        "date_str": "redacted",
        "sender": "redacted",
        "text": "redacted",
        "chat_id": 1,
        "chat": "redacted",
    }
    monkeypatch.setattr(
        action_scanner,
        "fetch_new_messages",
        lambda *_args, **_kwargs: (
            [message],
            action_scanner._ActionScanMetadata(observed_max_rowid=41),
        ),
    )
    monkeypatch.setattr(
        action_scanner,
        "_build_bursts_with_context",
        lambda *_: (_ for _ in ()).throw(RuntimeError("SECRET DATABASE DETAIL")),
    )
    monkeypatch.setattr(
        action_scanner,
        "save_state",
        lambda *_: pytest.fail("failed context must not advance state"),
    )
    monkeypatch.setattr("sys.argv", ["saidwhen-actions", "--live"])

    assert action_scanner.main() == 1
    assert "SECRET DATABASE DETAIL" not in capsys.readouterr().err


@pytest.mark.parametrize("bad_rowid", ["5", None, [5]])
def test_state_with_non_integer_rowid_fails_closed_with_runtime_error(
    tmp_path, monkeypatch, bad_rowid
):
    """A corrupted cursor must surface the documented RuntimeError, not TypeError."""
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"last_rowid": bad_rowid}), encoding="utf-8")
    state_file.chmod(0o600)
    monkeypatch.setattr(action_scanner, "STATE_FILE", state_file)

    with pytest.raises(RuntimeError, match="invalid last_rowid"):
        action_scanner.load_state()
