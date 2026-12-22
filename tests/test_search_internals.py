"""Focused coverage for search.py internals: stats, locks, Lance guards, dates."""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from freezegun import freeze_time

from saidwhen import search
from saidwhen.store import db
from tests._helpers import insert_chunk, mirror_message

HANDLE = "+15551234567"


# ---------------------------------------------------------------------------
# get_stats / _bounded_tree_size / _print_stats
# ---------------------------------------------------------------------------


def _seed_stats_rows(mirror) -> None:
    db.upsert_contact(mirror, HANDLE, "Alice Example", 1)
    db.upsert_contact(mirror, "+15550000002", "+15550000002", 2)
    db.upsert_chat(mirror, 1, "chat", "", HANDLE)
    db.upsert_messages(mirror, [mirror_message(1, "hello"), mirror_message(2, "orphan", chat_id=1)])
    mirror.execute("UPDATE messages SET chat_id=NULL WHERE rowid=2")
    mirror.execute(
        """
        INSERT INTO chunks(
            chunk_id,chat_id,chunk_index,start_date_unix,end_date_unix,
            participants,document,embedded
        ) VALUES ('c1',1,0,1,2,'','doc one',1), ('c2',1,1,3,4,'','doc two',0)
        """
    )
    mirror.commit()


def test_bounded_tree_size_skips_symlinks_and_stops_at_max_entries(tmp_path):
    root = tmp_path / "lance"
    (root / "nested").mkdir(parents=True)
    (root / "a.bin").write_bytes(b"x" * 10)
    (root / "nested" / "b.bin").write_bytes(b"y" * 20)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"z" * 1_000)
    (root / "link.bin").symlink_to(outside)
    (root / "loop").symlink_to(tmp_path)

    total, truncated = search._bounded_tree_size(root)
    capped_total, capped = search._bounded_tree_size(root, max_entries=1)

    assert (total, truncated) == (30, False)
    assert capped is True
    assert capped_total <= 30


def test_get_stats_reports_counts_sizes_and_rates(mirror, monkeypatch, tmp_path):
    _seed_stats_rows(mirror)
    lance_dir = tmp_path / "lancedb"
    lance_dir.mkdir()
    (lance_dir / "data.lance").write_bytes(b"v" * 2048)
    monkeypatch.setattr(search.config, "LANCEDB_DIR", lance_dir)

    stats = search.get_stats()

    assert stats["messages"] == 2
    assert stats["contacts_total"] == 2
    assert stats["contacts_resolved"] == 1
    assert stats["chats"] == 1
    assert stats["chunks_total"] == 2
    assert stats["chunks_embedded"] == 1
    assert stats["orphaned_messages"] == 1
    assert stats["resolution_rate"] == "1/2 (50.0%)"
    assert stats["embedding_rate"] == "1/2 (50.0%)"
    assert stats["sqlite_size_mb"] >= 0.0
    assert stats["lancedb_size_mb"] == 0.0
    assert stats["lancedb_size_truncated"] is False
    assert "lancedb_size_unavailable" not in stats


def test_get_stats_marks_unreadable_lance_dir_and_skips_symlinked_dir(
    mirror, monkeypatch, tmp_path
):
    _seed_stats_rows(mirror)
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real_dir)
    monkeypatch.setattr(search.config, "LANCEDB_DIR", linked)

    skipped = search.get_stats()

    monkeypatch.setattr(search.config, "LANCEDB_DIR", real_dir)
    monkeypatch.setattr(
        search,
        "_bounded_tree_size",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("permission denied")),
    )

    unavailable = search.get_stats()

    assert "lancedb_size_mb" not in skipped
    assert unavailable["lancedb_size_unavailable"] is True
    assert "lancedb_size_mb" not in unavailable


def test_get_stats_omits_sqlite_size_when_the_file_is_missing(mirror, monkeypatch, tmp_path):
    _seed_stats_rows(mirror)
    # Keep the open mirror; the configured path only drives the size probe.
    monkeypatch.setattr(search.db, "get_conn", lambda: mirror)
    monkeypatch.setattr(search.config, "SQLITE_DB", tmp_path / "absent" / "imessages.db")
    monkeypatch.setattr(search.config, "LANCEDB_DIR", tmp_path / "absent-lance")

    stats = search.get_stats()

    assert "sqlite_size_mb" not in stats
    assert "lancedb_size_mb" not in stats


def test_print_stats_renders_every_available_line(monkeypatch, capsys):
    monkeypatch.setattr(
        search,
        "get_stats",
        lambda: {
            "messages": 1234,
            "resolution_rate": "1/2 (50.0%)",
            "chats": 3,
            "embedding_rate": "1/2 (50.0%)",
            "orphaned_messages": 0,
            "sqlite_size_mb": 1.5,
            "lancedb_size_mb": 2.5,
        },
    )

    search._print_stats()
    out = capsys.readouterr().out

    assert "Messages:          1,234" in out
    assert "Contacts:          1/2 (50.0%)" in out
    assert "SQLite DB:         1.5 MB" in out
    assert "LanceDB:           2.5 MB" in out


def test_print_stats_omits_missing_sizes(monkeypatch, capsys):
    monkeypatch.setattr(
        search,
        "get_stats",
        lambda: {
            "messages": 1,
            "resolution_rate": "0/0 (0.0%)",
            "chats": 0,
            "embedding_rate": "0/0 (0.0%)",
            "orphaned_messages": 0,
        },
    )

    search._print_stats()
    out = capsys.readouterr().out

    assert "SQLite DB" not in out
    assert "LanceDB" not in out


def test_stats_cli_flag_prints_and_exits_zero(monkeypatch, capsys):
    monkeypatch.setattr(search.sys, "argv", ["saidwhen-search", "--stats"])
    monkeypatch.setattr(
        search,
        "get_stats",
        lambda: {
            "messages": 0,
            "resolution_rate": "0/0 (0.0%)",
            "chats": 0,
            "embedding_rate": "0/0 (0.0%)",
            "orphaned_messages": 0,
        },
    )

    assert search.main() == 0
    assert "SaidWhen statistics" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# _dedupe_results / _resolve_participants / _mention_rows
# ---------------------------------------------------------------------------


def test_dedupe_results_keeps_first_hit_and_every_unidentified_row():
    rows = [
        {"chunk_id": "a", "text": "first a"},
        {"chunk_id": "b"},
        {"chunk_id": "a", "text": "second a"},
        {"chunk_id": ""},
        {"text": "no id"},
        {"chunk_id": None},
        {"chunk_id": "b"},
    ]

    deduped = search._dedupe_results(rows)

    assert deduped == [
        {"chunk_id": "a", "text": "first a"},
        {"chunk_id": "b"},
        {"chunk_id": ""},
        {"text": "no id"},
        {"chunk_id": None},
    ]
    assert search._dedupe_results([]) == []


def test_resolve_participants_summarizes_more_than_three(mirror):
    db.upsert_contact(mirror, "+15550000001", "Ann", 1)
    db.upsert_contact(mirror, "+15550000002", "Bea", 2)
    db.upsert_contact(mirror, "+15550000003", "Cat", 3)
    mirror.commit()
    five_handles = "+15550000001, +15550000002 ,+15550000003,+15550000004,+15550000005"
    names = search._build_name_cache(mirror, [five_handles])

    five = search._resolve_participants(five_handles, names)
    four = search._resolve_participants(
        "+15550000001,+15550000002,+15550000003,+15550000004", names
    )
    three = search._resolve_participants("+15550000001,+15550000002,+15550000003", names)

    assert five == "Ann, Bea, Cat, and 2 others"
    assert four == "Ann, Bea, Cat, and 1 other"
    assert three == "Ann, Bea, Cat"
    assert search._resolve_participants("", names) == "Unknown"
    assert search._resolve_participants(" , ,", names) == "Unknown"
    assert search._resolve_participants("+15550000009", {}) == "+15550000009"


def test_mention_rows_apply_both_date_bounds(mirror):
    db.upsert_contact(mirror, HANDLE, "Sam Example", 1)
    db.upsert_chat(mirror, 1, "chat", "", HANDLE)
    db.upsert_messages(
        mirror,
        [
            mirror_message(1, "Sam early", date_unix=100.0),
            mirror_message(2, "Sam inside", date_unix=200.0),
            mirror_message(3, "Sam at the edge", date_unix=300.0),
            mirror_message(4, "no name here", date_unix=250.0),
        ],
    )
    mirror.commit()

    inside = search._mention_rows(mirror, "Sam", 200.0, 300.0, 10)
    after_only = search._mention_rows(mirror, "Sam", 200.0, None, 10)
    before_only = search._mention_rows(mirror, "Sam", None, 200.0, 10)
    unbounded = search._mention_rows(mirror, "Sam", None, None, 2)

    assert [row["rowid"] for row in inside] == [2]
    assert [row["rowid"] for row in after_only] == [3, 2]
    assert [row["rowid"] for row in before_only] == [1]
    assert [row["rowid"] for row in unbounded] == [3, 2]


# ---------------------------------------------------------------------------
# _acquire_semantic_read_lock
# ---------------------------------------------------------------------------


def _record_lock(monkeypatch, tmp_path) -> list:
    opened: list = []

    def fake_open(path):
        handle = (tmp_path / "sync.lock").open("w+", encoding="utf-8")
        opened.append((path, handle))
        return handle

    monkeypatch.setattr(search.config, "open_private_lock", fake_open)
    return opened


def test_read_lock_returns_none_and_closes_when_maintenance_holds_it(monkeypatch, tmp_path):
    opened = _record_lock(monkeypatch, tmp_path)
    monkeypatch.setattr(search.fcntl, "flock", lambda *_: (_ for _ in ()).throw(BlockingIOError()))

    assert search._acquire_semantic_read_lock() is None
    [(path, handle)] = opened
    assert path == search.config.DATA_DIR / "sync.lock"
    assert handle.closed


def test_read_lock_propagates_other_errors_after_closing(monkeypatch, tmp_path):
    opened = _record_lock(monkeypatch, tmp_path)
    monkeypatch.setattr(
        search.fcntl, "flock", lambda *_: (_ for _ in ()).throw(OSError("flock failed"))
    )

    with pytest.raises(OSError, match="flock failed"):
        search._acquire_semantic_read_lock()
    assert opened[0][1].closed


def test_read_lock_is_returned_open_on_success(monkeypatch, tmp_path):
    opened = _record_lock(monkeypatch, tmp_path)
    calls: list = []
    monkeypatch.setattr(search.fcntl, "flock", lambda fd, flags: calls.append((fd, flags)))

    lock = search._acquire_semantic_read_lock()

    assert lock is opened[0][1]
    assert not lock.closed
    assert calls == [(lock.fileno(), search.fcntl.LOCK_SH | search.fcntl.LOCK_NB)]
    lock.close()


def test_open_lock_failure_surfaces_as_semantic_unavailable(mirror, monkeypatch):
    monkeypatch.setattr(search.config, "ENABLE_SEMANTIC_INDEX", True)
    monkeypatch.setattr(search, "_resolve_contact_filter", lambda *_: (None, None, None))
    monkeypatch.setattr(
        search,
        "_acquire_semantic_read_lock",
        lambda: (_ for _ in ()).throw(RuntimeError("private lock is not a regular file")),
    )

    result = search.search_messages("hello", mode="semantic")

    assert result[0]["code"] == "semantic_unavailable"
    assert "maintenance lock" in result[0]["error"]
    assert "regular file" not in json.dumps(result)


# ---------------------------------------------------------------------------
# _get_lance_table branches
# ---------------------------------------------------------------------------


class _CountingTable:
    def __init__(self, rows: int) -> None:
        self.rows = rows
        self.count_calls = 0

    def count_rows(self) -> int:
        self.count_calls += 1
        return self.rows


def test_lance_table_reuses_the_cached_handle(mirror, monkeypatch):
    monkeypatch.setattr(
        search,
        "_open_existing_lance_table",
        lambda: (_ for _ in ()).throw(AssertionError("storage reopened")),
    )
    cached = _CountingTable(rows=0)
    search._lance_table_cache = cached

    assert search._get_lance_table() is cached
    assert cached.count_calls == 1


def test_lance_table_rejects_a_fingerprint_that_goes_stale_mid_check(mirror, monkeypatch, capsys):
    insert_chunk(mirror, "embedded", embedded=True)
    db.put_integration_state(
        mirror,
        search.config.SEMANTIC_INDEX_HEALTH_KEY,
        {"status": "ready", "operation": "sync"},
        updated_unix=1.0,
    )
    mirror.commit()
    states = iter([(True, 1.0), (False, 2.0)])
    monkeypatch.setattr(search, "_embedding_fingerprint_state", lambda _mirror: next(states))
    monkeypatch.setattr(search, "_open_existing_lance_table", lambda: _CountingTable(rows=1))
    search._lance_table_cache = None

    assert search._get_lance_table() is None
    assert search._lance_table_cache is None
    assert "missing or stale" in capsys.readouterr().err


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError("semantic index directory does not exist"), ImportError("no lancedb")],
)
def test_lance_table_reports_only_the_error_type_when_storage_fails(
    mirror, monkeypatch, capsys, error
):
    monkeypatch.setattr(search, "_open_existing_lance_table", lambda: (_ for _ in ()).throw(error))
    search._lance_table_cache = None

    assert search._get_lance_table() is None
    err = capsys.readouterr().err
    assert f"LanceDB unavailable ({type(error).__name__})" in err
    assert str(error) not in err


def test_lance_table_cache_is_discarded_when_health_generation_changes():
    search._lance_table_cache = object()
    search._refresh_lance_cache_health(1.0)
    assert search._lance_table_cache is not None

    search._refresh_lance_cache_health(1.0)
    assert search._lance_table_cache is not None

    search._refresh_lance_cache_health(2.0)
    assert search._lance_table_cache is None


# ---------------------------------------------------------------------------
# _retrieve_lance_results
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_retrieve_without_a_key_names_the_missing_key(monkeypatch, mode):
    monkeypatch.setattr(search.openai_client, "get_openai_client", lambda: None)

    with pytest.raises(search._SearchBackendError, match="requires OPENAI_API_KEY") as info:
        search._retrieve_lance_results(object(), "q", mode, None, 10)

    assert info.value.query_sent is False


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_retrieve_with_a_failed_embedding_request_does_not_blame_the_key(monkeypatch, mode):
    monkeypatch.setattr(search.openai_client, "get_openai_client", object)
    monkeypatch.setattr(search, "_get_query_embedding", lambda _q: None)

    with pytest.raises(search._SearchBackendError, match="embedding request failed") as info:
        search._retrieve_lance_results(object(), "q", mode, None, 10)

    assert "OPENAI_API_KEY" not in str(info.value)
    assert info.value.query_sent is True


@pytest.mark.parametrize("failure", [OSError, TypeError, KeyError, ImportError, OverflowError])
def test_retrieve_vector_failure_hides_the_cause(monkeypatch, capsys, failure):
    monkeypatch.setattr(search, "_get_query_embedding", lambda _q: [0.1])
    monkeypatch.setattr(
        search,
        "_search_vector",
        lambda *_: (_ for _ in ()).throw(failure("/Users/private/lancedb unreadable")),
    )

    with pytest.raises(search._SearchBackendError, match="Vector search failed") as info:
        search._retrieve_lance_results(object(), "q", "vector", None, 10)

    assert info.value.query_sent is True
    assert "/Users/private" not in str(info.value)
    err = capsys.readouterr().err
    assert f"vector search failed ({failure.__name__})" in err
    assert "/Users/private" not in err


def test_retrieve_hybrid_success_and_failure(monkeypatch, capsys):
    monkeypatch.setattr(search, "_get_query_embedding", lambda _q: [0.1])
    seen = {}

    def fake_hybrid(table, query, vec, lance_filter, fetch_limit):
        seen.update(query=query, vec=vec, lance_filter=lance_filter, fetch_limit=fetch_limit)
        return [{"chunk_id": "h"}]

    monkeypatch.setattr(search, "_search_hybrid", fake_hybrid)

    assert search._retrieve_lance_results(object(), "q", "hybrid", "chat_id IN ('1')", 7) == [
        {"chunk_id": "h"}
    ]
    assert seen == {
        "query": "q",
        "vec": [0.1],
        "lance_filter": "chat_id IN ('1')",
        "fetch_limit": 7,
    }

    monkeypatch.setattr(
        search, "_search_hybrid", lambda *_: (_ for _ in ()).throw(RuntimeError("secret"))
    )
    with pytest.raises(search._SearchBackendError, match="Hybrid search failed"):
        search._retrieve_lance_results(object(), "q", "hybrid", None, 7)
    err = capsys.readouterr().err
    assert "hybrid search failed (RuntimeError)" in err
    assert "secret" not in err


# ---------------------------------------------------------------------------
# Relative dates: range errors and DST boundaries
# ---------------------------------------------------------------------------


def test_months_ago_rejects_negative_and_out_of_range_results():
    now = datetime(2026, 4, 15, tzinfo=search.config.TZ)

    with pytest.raises(ValueError, match="non-negative"):
        search._months_ago(now, -1)
    with pytest.raises(ValueError, match="supported range"):
        search._months_ago(datetime(1, 3, 1, tzinfo=search.config.TZ), 3)
    assert search._months_ago(datetime(2026, 3, 31, tzinfo=search.config.TZ), 1).day == 28


def test_counted_relative_date_wraps_range_errors_without_detail():
    with pytest.raises(ValueError, match=r"^Cannot parse date$"):
        search._counted_relative_date("past 3 months", datetime(1, 1, 15, tzinfo=search.config.TZ))
    with pytest.raises(ValueError, match=r"^Cannot parse date$"):
        search._counted_relative_date(
            "past 99999999 days", datetime(2026, 1, 1, tzinfo=search.config.TZ)
        )
    assert search._counted_relative_date("not relative", datetime.now(tz=search.config.TZ)) is None
    assert search._named_relative_date("not relative", datetime.now(tz=search.config.TZ)) is None


def _local(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=search.config.TZ).isoformat()


@freeze_time("2026-03-09 15:00:00")  # Monday after the US spring-forward Sunday.
def test_relative_dates_across_the_spring_forward_gap():
    assert str(search.config.TZ) == "America/New_York"
    yesterday = search._parse_date("yesterday")
    past_day = search._parse_date("past 1 day")
    this_week = search._parse_date("this week")
    last_week = search._parse_date("last week")

    assert _local(yesterday) == "2026-03-08T00:00:00-05:00"
    assert past_day == yesterday
    assert _local(this_week) == "2026-03-09T00:00:00-04:00"
    # The DST day has 23 hours; a wall-clock day is not 86,400 seconds.
    assert this_week - yesterday == 23 * 3600
    assert _local(last_week) == "2026-03-02T00:00:00-05:00"


@freeze_time("2026-11-02 15:00:00")  # Monday after the US fall-back Sunday.
def test_relative_dates_across_the_fall_back_fold():
    yesterday = search._parse_date("yesterday")
    this_week = search._parse_date("this week")
    past_two = search._parse_date("past 2 days")
    this_month = search._parse_date("this month")

    assert _local(yesterday) == "2026-11-01T00:00:00-04:00"
    assert _local(this_week) == "2026-11-02T00:00:00-05:00"
    assert this_week - yesterday == 25 * 3600
    assert _local(past_two) == "2026-10-31T00:00:00-04:00"
    assert _local(this_month) == "2026-11-01T00:00:00-04:00"


@freeze_time("2026-03-08 06:30:00")  # 01:30 EST, thirty minutes before the gap.
def test_today_on_the_transition_day_starts_before_the_gap():
    assert _local(search._parse_date("today")) == "2026-03-08T00:00:00-05:00"
    with pytest.raises(ValueError, match="not a real local time"):
        search._parse_date("2026-03-08 02:30")
