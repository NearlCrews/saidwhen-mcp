"""Timestamp ties never straddle an incremental rebuild boundary.

An incremental rebuild restarts at the chunk holding the changed time and
re-reads messages with ``date_unix >= start``. When the last message of the
previous (kept) chunk shares that timestamp, it used to be rendered again in
the regenerated chunk, so the same text lived in two chunks.
"""

from __future__ import annotations

from saidwhen import config, sync
from saidwhen.store import db
from tests._helpers import mirror_message


def _message(rowid: int, date_unix: float) -> dict:
    return mirror_message(rowid, f"message {rowid}", date_unix=date_unix)


def _chunks(mirror) -> list[tuple[int, str]]:
    return [
        (row["chunk_index"], row["document"])
        for row in mirror.execute("SELECT chunk_index,document FROM chunks ORDER BY chunk_index")
    ]


def test_incremental_rebuild_matches_full_rebuild_when_a_tie_closed_the_kept_chunk(
    mirror, monkeypatch
):
    monkeypatch.setattr(config, "CHUNK_MAX_MESSAGES", 3)
    db.upsert_chat(mirror, 1, "chat", "Example", "+15551234567")
    history = [_message(1, 100.0), _message(2, 160.0), _message(3, 220.0), _message(4, 220.0)]
    db.upsert_messages(mirror, history)
    sync._rebuild_synced_chunks(mirror, [], {}, full=True)
    mirror.commit()
    assert [index for index, _ in _chunks(mirror)] == [0, 1]

    appended = _message(5, 280.0)
    db.upsert_messages(mirror, [appended])
    sync._attach_prior_message_locations(mirror, [appended])
    sync._rebuild_synced_chunks(mirror, [appended], {}, full=False)
    mirror.commit()
    incremental = _chunks(mirror)

    mirror.execute("DELETE FROM chunks")
    sync._rebuild_synced_chunks(mirror, [], {}, full=True)
    mirror.commit()

    assert incremental == _chunks(mirror)
    assert sum(document.count("message 3") for _, document in incremental) == 1


def test_plan_walks_back_over_every_chunk_ending_at_the_restart_time(mirror):
    db.upsert_messages(mirror, [_message(1, 100.0), _message(2, 220.0), _message(3, 220.0)])
    db.upsert_chunks(
        mirror,
        [
            {
                "chunk_id": f"1_{index}_x",
                "chat_id": 1,
                "chunk_index": index,
                "start_date_unix": start,
                "end_date_unix": end,
                "participants": "",
                "document": "d",
            }
            for index, start, end in [(0, 100.0, 220.0), (1, 220.0, 220.0), (2, 220.0, 220.0)]
        ],
    )

    since, start_index, replaced = sync._plan_chat_rebuild(mirror, 1, changed_at=280.0)

    assert (since, start_index) == (100.0, 0)
    assert replaced == {"1_0_x", "1_1_x", "1_2_x"}
