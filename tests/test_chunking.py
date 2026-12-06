from saidwhen import config, sync
from tests._helpers import build_chunks


def _msg(rowid, date_unix, text="hi", is_from_me=0, sender_handle=None):
    return {
        "rowid": rowid,
        "date_unix": date_unix,
        "text": text,
        "is_from_me": is_from_me,
        "sender_handle": sender_handle,
    }


def test_empty_messages_yields_no_chunks():
    assert build_chunks([], chat_id=1, chat_label="x", participants_str="", contacts={}) == []


def test_single_chunk_for_small_burst():
    msgs = [_msg(i, i * 60) for i in range(1, 6)]
    chunks = build_chunks(msgs, chat_id=1, chat_label="Chat", participants_str="", contacts={})
    assert len(chunks) == 1
    assert chunks[0]["chunk_index"] == 0


def test_gap_splits_into_two_chunks(monkeypatch):
    from saidwhen import config

    monkeypatch.setattr(config, "CHUNK_GAP_MINUTES", 5)
    monkeypatch.setattr(sync.config, "CHUNK_GAP_MINUTES", 5)
    a = _msg(1, 0)
    b = _msg(2, 60 * 60)  # 1 hour later — well past the 5-minute gap
    chunks = build_chunks([a, b], chat_id=1, chat_label="x", participants_str="", contacts={})
    assert len(chunks) == 2


def test_char_cap_forces_split(monkeypatch):
    monkeypatch.setattr(config, "CHUNK_MAX_CHARS", 200)
    big = "x" * 150
    msgs = [_msg(i, i * 60, text=big) for i in range(1, 5)]
    chunks = build_chunks(msgs, chat_id=1, chat_label="x", participants_str="", contacts={})
    assert len(chunks) >= 2
    assert all(len(chunk["document"]) <= 200 for chunk in chunks)


def test_single_oversized_message_is_losslessly_hard_capped(monkeypatch):
    monkeypatch.setattr(config, "CHUNK_MAX_CHARS", 200)
    body = "z" * 1_000

    chunks = build_chunks(
        [_msg(1, 60, text=body)],
        chat_id=1,
        chat_label="chat",
        participants_str="",
        contacts={},
    )

    assert len(chunks) > 1
    assert all(len(chunk["document"]) <= 200 for chunk in chunks)
    assert sum(chunk["document"].count("z") for chunk in chunks) == len(body)
    assert len({chunk["chunk_id"] for chunk in chunks}) == len(chunks)


def test_oversized_chunk_header_is_bounded(monkeypatch):
    monkeypatch.setattr(config, "CHUNK_MAX_CHARS", 200)

    chunks = build_chunks(
        [_msg(1, 60, text="z" * 8)],
        chat_id=1,
        chat_label="h" * 1_000,
        participants_str="",
        contacts={},
    )

    assert all(len(chunk["document"]) <= 200 for chunk in chunks)
    assert sum(chunk["document"].count("z") for chunk in chunks) == 8


def test_streaming_chunk_builder_preserves_boundaries_documents_and_ids():
    messages = [
        _msg(3, 180.0, text="third", is_from_me=1),
        _msg(1, 60.0, text="first", sender_handle="a@example.com"),
        _msg(2, 120.0, text="second", sender_handle="a@example.com"),
        _msg(4, 4_000.0, text="after gap", is_from_me=1),
    ]

    chunks = build_chunks(
        messages,
        chat_id=7,
        chat_label="Sample",
        participants_str="a@example.com",
        contacts={"a@example.com": "Alice"},
    )

    assert chunks == [
        {
            "chunk_id": "7_0_b2288d8471146e26",
            "chat_id": 7,
            "chunk_index": 0,
            "start_date_unix": 60.0,
            "end_date_unix": 180.0,
            "participants": "a@example.com",
            "document": (
                "[Chat: Sample | Participants: Alice]\n"
                "[1970-01-01 00:01] Alice: first\n"
                "[1970-01-01 00:02] Alice: second\n"
                "[1970-01-01 00:03] Me: third"
            ),
        },
        {
            "chunk_id": "7_1_66c284b0d5113d58",
            "chat_id": 7,
            "chunk_index": 1,
            "start_date_unix": 4_000.0,
            "end_date_unix": 4_000.0,
            "participants": "a@example.com",
            "document": ("[Chat: Sample | Participants: Alice]\n[1970-01-01 01:06] Me: after gap"),
        },
    ]
