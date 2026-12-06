"""Exact-handle matching via the chat_participants junction table."""

from saidwhen.store import db


def test_junction_populated_by_upsert_chat(mirror):
    db.upsert_chat(mirror, 1, "g1", "Group", "+15551112222,+15553334444")
    mirror.commit()
    rows = mirror.execute(
        "SELECT chat_id, handle FROM chat_participants ORDER BY handle"
    ).fetchall()
    assert [(r[0], r[1]) for r in rows] == [
        (1, "+15551112222"),
        (1, "+15553334444"),
    ]


def test_exact_handle_match_no_prefix_false_positives(mirror):
    """+15551212 must NOT match +15551212345 — the old LIKE bug."""
    db.upsert_chat(mirror, 1, "g1", "A", "+15551212")
    db.upsert_chat(mirror, 2, "g2", "B", "+15551212345")
    mirror.commit()
    assert db.chats_with_handles(mirror, ["+15551212"]) == [1]
    assert db.chats_with_handles(mirror, ["+15551212345"]) == [2]


def test_multiple_handles_union(mirror):
    db.upsert_chat(mirror, 1, "g1", "A", "+15551212")
    db.upsert_chat(mirror, 2, "g2", "B", "alice@example.com,+15559999")
    mirror.commit()
    got = db.chats_with_handles(mirror, ["alice@example.com", "+15551212"])
    assert sorted(got) == [1, 2]


def test_upsert_chat_updates_guid_and_replaces_participants(mirror):
    db.upsert_chat(mirror, 1, "old-guid", "Old", "+15551111111")
    db.upsert_chat(mirror, 1, "new-guid", "New", "+15552222222")
    chat = mirror.execute("SELECT * FROM chats WHERE chat_id=1").fetchone()
    assert dict(chat) == {
        "chat_id": 1,
        "guid": "new-guid",
        "display_name": "New",
        "participants": "+15552222222",
    }
    handles = mirror.execute("SELECT handle FROM chat_participants WHERE chat_id=1").fetchall()
    assert [row["handle"] for row in handles] == ["+15552222222"]
