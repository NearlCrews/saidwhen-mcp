"""Host-facing identity, local search, and raw pagination invariants."""

from saidwhen import mcp_server, search
from saidwhen.store import contacts, db
from tests._helpers import mirror_message


def _message(
    rowid: int,
    *,
    chat_id: int = 1,
    text: str = "hello",
    date_unix: float = 1_700_000_000.0,
    is_from_me: int = 0,
) -> dict:
    return mirror_message(rowid, text, chat_id=chat_id, date_unix=date_unix, is_from_me=is_from_me)


def test_former_contact_alias_resolves_after_rename(mirror):
    db.upsert_contact(mirror, "+15551234567", "Old Name", 1)
    mirror.execute(
        "INSERT INTO contact_aliases(address,alias,source,is_current,last_seen) VALUES(?,?,?,?,?)",
        ("+15551234567", "Old Name", "apple", 0, 1.0),
    )
    mirror.execute(
        "INSERT INTO contact_aliases(address,alias,source,is_current,last_seen) VALUES(?,?,?,?,?)",
        ("+15551234567", "New Name", "apple", 1, 2.0),
    )
    mirror.execute("UPDATE contacts SET display_name='New Name' WHERE address='+15551234567'")
    mirror.commit()

    old = contacts.resolve_identity(mirror, "Old Name")
    new = contacts.resolve_identity(mirror, "New Name")
    assert old["status"] == new["status"] == "unique"
    assert old["candidates"][0]["name"] == "New Name"


def test_ambiguous_contact_does_not_union_threads(mirror):
    db.upsert_contact(mirror, "+15550000001", "Arlo One", 1)
    db.upsert_contact(mirror, "+15550000002", "Arlo Two", 2)
    mirror.commit()
    result = contacts.resolve_identity(mirror, "Arlo")
    assert result["status"] == "ambiguous"


def test_distinct_people_with_same_exact_name_are_ambiguous(mirror):
    db.upsert_contact(mirror, "+15550000001", "Jane Sample", 1)
    db.upsert_contact(mirror, "+15550000002", "Jane Sample", 2)
    mirror.execute(
        "INSERT INTO contact_aliases"
        "(address,alias,source,is_current,last_seen,person_key) "
        "VALUES(?,?,?,?,?,?)",
        ("+15550000001", "Jane Sample", "apple", 1, 1.0, "apple:person-1"),
    )
    mirror.execute(
        "INSERT INTO contact_aliases"
        "(address,alias,source,is_current,last_seen,person_key) "
        "VALUES(?,?,?,?,?,?)",
        ("+15550000002", "Jane Sample", "apple", 1, 1.0, "apple:person-2"),
    )
    mirror.commit()
    result = contacts.resolve_identity(mirror, "Jane Sample")
    assert result["status"] == "ambiguous"
    assert len(result["candidates"]) == 2


def test_unicode_casefold_and_former_alias_return_all_person_addresses(mirror):
    for handle_id, address in enumerate(("+15550000001", "person@example.com"), start=1):
        db.upsert_contact(mirror, address, "Élodie", handle_id)
        mirror.execute(
            "INSERT INTO contact_aliases"
            "(address,alias,source,is_current,last_seen,person_key) "
            "VALUES(?,?,?,?,?,?)",
            (address, "Élodie", "apple", 1, 2.0, "apple:person-1"),
        )
    mirror.execute(
        "INSERT INTO contact_aliases"
        "(address,alias,source,is_current,last_seen,person_key) "
        "VALUES(?,?,?,?,?,?)",
        ("+15550000001", "Ancien Nom", "apple", 0, 1.0, "apple:person-1"),
    )
    mirror.commit()

    by_case = contacts.resolve_identity(mirror, "éLODIE")
    by_former_name = contacts.resolve_identity(mirror, "ancien nom")
    assert by_case["status"] == by_former_name["status"] == "unique"
    assert set(by_former_name["candidates"][0]["addresses"]) == {
        "+15550000001",
        "person@example.com",
    }
    page = search.list_contacts_page(query="éLOD")
    assert {row["address"] for row in page["results"]} == {
        "+15550000001",
        "person@example.com",
    }


def test_contact_resolution_bounds_candidates_in_database(mirror):
    for index in range(10):
        db.upsert_contact(
            mirror,
            f"user{index}@example.com",
            f"Person {index}",
            index + 1,
        )
    mirror.commit()

    result = contacts.resolve_identity(
        mirror,
        "Person",
        max_candidates=3,
        max_values_per_candidate=2,
    )

    assert result["status"] == "ambiguous"
    assert result["total_candidates"] == 10
    assert result["candidates_truncated"] is True
    assert len(result["candidates"]) == 3


def test_contact_resolution_bounds_values_with_explicit_truncation(mirror):
    for index in range(5):
        address = f"user{index}@example.com"
        db.upsert_contact(mirror, address, "Bounded Person", index + 1)
        mirror.execute(
            "INSERT INTO contact_aliases"
            "(address,alias,source,is_current,last_seen,person_key) "
            "VALUES(?,?,?,?,?,?)",
            (
                address,
                "Bounded Person",
                "google",
                1,
                2.0,
                "google:person-1",
            ),
        )
        mirror.execute(
            "INSERT INTO contact_aliases"
            "(address,alias,source,is_current,last_seen,person_key) "
            "VALUES(?,?,?,?,?,?)",
            (
                address,
                f"Former Name {index}",
                "google",
                0,
                1.0,
                "google:person-1",
            ),
        )
    mirror.execute("UPDATE contacts SET display_name=address WHERE address='user0@example.com'")
    mirror.commit()

    result = contacts.resolve_identity(
        mirror,
        "Bounded Person",
        max_candidates=2,
        max_values_per_candidate=2,
    )

    assert result["status"] == "unique"
    candidate = result["candidates"][0]
    assert candidate["name"] == "Bounded Person"
    assert len(candidate["addresses"]) == 2
    assert candidate["addresses_truncated"] is True
    assert len(candidate["aliases"]) == 2
    assert candidate["aliases_truncated"] is True


def test_conversation_uses_all_identity_addresses_beyond_response_cap(mirror):
    for index in range(9):
        address = f"user{index:02d}@example.com"
        db.upsert_contact(mirror, address, "Many Addresses", index + 1)
        mirror.execute(
            "INSERT INTO contact_aliases"
            "(address,alias,source,is_current,last_seen,person_key) "
            "VALUES(?,?,?,?,?,?)",
            (
                address,
                "Many Addresses",
                "google",
                1,
                1.0,
                "google:many-addresses",
            ),
        )
    db.upsert_chat(mirror, 9, "chat-9", "", "user08@example.com")
    db.upsert_messages(mirror, [_message(9, chat_id=9, text="ninth address")])
    mirror.commit()

    page = search.get_conversation_page(
        "Many Addresses",
        max_identity_values=8,
    )
    stats = search.conversation_stats(
        "Many Addresses",
        max_identity_values=8,
    )
    hits = search.search_messages(
        "ninth",
        contact="Many Addresses",
        mode="local",
    )

    assert page["contact"]["addresses_truncated"] is True
    assert [row["text"] for row in page["results"]] == ["ninth address"]
    assert stats["total"] == 1
    assert len(hits) == 1


def test_raw_conversation_bounds_text_and_metadata_before_return(mirror):
    address = "+15551234567"
    db.upsert_contact(mirror, address, "Alice", 1)
    db.upsert_chat(mirror, 1, "chat", "", address)
    message = _message(1, text="x" * 20_000)
    message.update(
        guid="g" * 2_000,
        service="s" * 1_000,
        associated_message_guid="a" * 2_000,
        associated_message_type=4000,
        expressive_send_style_id="e" * 2_000,
        attachment_types='["' + "m" * 5_000 + '"]',
    )
    db.upsert_messages(mirror, [message])
    mirror.commit()

    result = search.get_conversation_page("Alice")["results"][0]

    assert len(result["text"]) == 16_000
    assert result["text_truncated"] is True
    assert len(result["guid"]) == 512
    assert len(result["service"]) == 128
    assert len(result["reaction_target_guid"]) == 512
    assert len(result["effect"]) == 512
    assert result["attachment_types"] == []
    assert result["attachment_types_truncated"] is True


def test_reply_associations_remain_visible_while_tapbacks_are_filtered(mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "chat", "", "+15551234567")
    initial = _message(
        1,
        text="initial",
        date_unix=1_700_000_000.0,
        is_from_me=1,
    )
    reply = _message(
        2,
        text="reply remains visible",
        date_unix=1_700_000_100.0,
    )
    reply.update(
        associated_message_guid="guid-1",
        associated_message_type=4000,
    )
    tapback = _message(
        3,
        text="tapback",
        date_unix=1_700_000_200.0,
        is_from_me=1,
    )
    tapback.update(
        associated_message_guid="guid-2",
        associated_message_type=2000,
    )
    db.upsert_messages(mirror, [initial, reply, tapback])
    mirror.commit()

    page = search.get_conversation_page("Alice", limit=10)
    stats = search.conversation_stats("Alice")
    conversations = search.list_conversations()
    unreplied = search.find_unreplied(days=0)
    raw = search.get_conversation("Alice")

    assert [row["message_id"] for row in page["results"]] == [2, 1]
    assert page["results"][0]["is_reaction"] is False
    assert page["results"][0]["reaction_type"] == 4000
    assert stats["total"] == 2
    assert conversations[0]["message_count"] == 2
    assert conversations[0]["last_message_preview"] == "reply remains visible"
    assert unreplied[0]["last_message_preview"] == "reply remains visible"
    assert [row["text"] for row in raw] == [
        "reply remains visible",
        "initial",
    ]


def test_raw_conversation_cursor_pages_beyond_100(mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "chat", "", "+15551234567")
    for rowid in range(1, 151):
        db.upsert_messages(
            mirror,
            [
                _message(
                    rowid,
                    date_unix=1_700_000_000.0 + rowid,
                    is_from_me=rowid % 2,
                )
            ],
        )
    mirror.commit()

    p1 = search.get_conversation_page("Alice", limit=100)
    p2 = search.get_conversation_page("Alice", limit=100, cursor=p1["next_cursor"])
    ids = [r["message_id"] for r in p1["results"] + p2["results"]]
    assert len(ids) == len(set(ids)) == 150
    assert p1["has_more"] is True
    assert p2["has_more"] is False


def test_local_search_never_touches_lance_or_embeddings(mirror, monkeypatch):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "chat", "", "+15551234567")
    db.upsert_messages(mirror, [_message(1, text="special pineapple plan")])
    mirror.commit()
    monkeypatch.setattr(
        search, "_get_lance_table", lambda: (_ for _ in ()).throw(AssertionError("Lance used"))
    )
    monkeypatch.setattr(
        search, "_get_query_embedding", lambda _: (_ for _ in ()).throw(AssertionError("API used"))
    )
    result = search.search_messages("pineapple", contact="Alice", mode="local")
    assert result
    assert result[0]["external_api_used"] is False


def test_empty_date_window_does_not_fall_back_to_mentions(mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "chat", "", "+15551234567")
    db.upsert_messages(mirror, [_message(1)])
    mirror.commit()
    page = search.get_conversation_page("Alice", after="2030-01-01")
    assert page["count"] == 0
    assert page["results"] == []


def test_direct_conversation_excludes_group_messages(mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "direct", "", "+15551234567")
    db.upsert_chat(mirror, 2, "group", "Friends", "+15551234567,+15557654321")
    db.upsert_messages(mirror, [_message(1, chat_id=1, text="direct")])
    db.upsert_messages(mirror, [_message(2, chat_id=2, text="group")])
    mirror.commit()
    direct = search.get_conversation_page("Alice", limit=10)
    all_threads = search.get_conversation_page("Alice", limit=10, scope="all")
    assert [row["text"] for row in direct["results"]] == ["direct"]
    assert {row["text"] for row in all_threads["results"]} == {"direct", "group"}
    assert search.conversation_stats("Alice")["total"] == 1
    assert search.conversation_stats("Alice", scope="all")["total"] == 2


def test_contact_pages_reach_beyond_one_thousand(mirror):
    for i in range(1_550):
        db.upsert_contact(mirror, f"user{i:04d}@example.com", f"User {i:04d}", i + 1)
    mirror.commit()
    page = search.list_contacts_page(limit=100, offset=1_500)
    assert page["total_available"] == 1_550
    assert page["count"] == 50
    assert page["has_more"] is False


def test_contact_page_caps_aliases_in_sql(mirror):
    db.upsert_contact(mirror, "person@example.com", "Person", 1)
    for index in range(20):
        mirror.execute(
            "INSERT INTO contact_aliases"
            "(address,alias,source,is_current,last_seen,person_key) "
            "VALUES(?,?,?,?,?,?)",
            (
                "person@example.com",
                f"Alias {index:02d}",
                "google",
                index == 0,
                float(index),
                "google:person-1",
            ),
        )
    mirror.commit()

    page = search.list_contacts_page(limit=1)

    contact = page["results"][0]
    assert len(contact["aliases"]) == search.MAX_CONTACT_ALIASES
    assert contact["total_aliases"] == 20
    assert contact["aliases_truncated"] is True


def test_response_clamping_recomputes_keyset_cursor(mirror, monkeypatch):
    db.upsert_contact(mirror, "+15551234567", "Alice", 1)
    db.upsert_chat(mirror, 1, "chat", "", "+15551234567")
    for rowid in range(1, 31):
        db.upsert_messages(
            mirror,
            [
                _message(
                    rowid,
                    text="x" * 1_000,
                    date_unix=1_700_000_000.0 + rowid,
                )
            ],
        )
    mirror.commit()
    monkeypatch.setattr(mcp_server, "MAX_RESPONSE_CHARS", 4_000)
    cursor = None
    seen = []
    for _ in range(30):
        page = mcp_server.tool_get_conversation("Alice", limit=30, cursor=cursor)
        seen.extend(row["message_id"] for row in page["results"])
        cursor = page.get("next_cursor")
        if not page.get("has_more"):
            break
    assert len(seen) == len(set(seen)) == 30


def test_conversation_list_tool_has_lossless_offset_pagination(mirror):
    for chat_id in range(1, 5):
        handle = f"+1555000000{chat_id}"
        db.upsert_chat(mirror, chat_id, f"chat-{chat_id}", "", handle)
        db.upsert_messages(
            mirror,
            [
                _message(
                    chat_id,
                    chat_id=chat_id,
                    text=f"message {chat_id}",
                    date_unix=1_700_000_000.0,
                )
            ],
        )
    mirror.commit()

    first = mcp_server.tool_list_conversations(limit=2)
    second = mcp_server.tool_list_conversations(limit=2, offset=first["next_offset"])

    assert first["has_more"] is True
    assert first["next_offset"] == 2
    assert second["has_more"] is False
    assert second["next_offset"] is None
    chat_ids = [row["chat_id"] for page in (first, second) for row in page["results"]]
    assert chat_ids == [4, 3, 2, 1]


def test_find_unreplied_tool_has_lossless_offset_pagination(mirror):
    for chat_id in range(1, 4):
        handle = f"+1555000010{chat_id}"
        db.upsert_chat(mirror, chat_id, f"chat-{chat_id}", "", handle)
        db.upsert_messages(
            mirror,
            [
                _message(
                    chat_id,
                    chat_id=chat_id,
                    text=f"waiting {chat_id}",
                    date_unix=1_700_000_000.0,
                    is_from_me=0,
                )
            ],
        )
    mirror.commit()

    first = mcp_server.tool_find_unreplied(days=0, limit=2)
    second = mcp_server.tool_find_unreplied(
        days=0,
        limit=2,
        offset=first["next_offset"],
    )

    assert first["has_more"] is True
    assert second["has_more"] is False
    chat_ids = [row["chat_id"] for page in (first, second) for row in page["results"]]
    assert chat_ids == [3, 2, 1]


def test_contact_listing_matches_phone_numbers_in_any_format(mirror):
    db.upsert_contact(mirror, "+15551234567", "Phone Person", 1)
    db.upsert_contact(mirror, "other@example.com", "Other Person", 2)
    mirror.commit()

    for query in ("(555) 123-4567", "555.123.4567", "+1 555 123 4567", "123-4567"):
        page = search.list_contacts_page(query=query)
        assert [row["address"] for row in page["results"]] == ["+15551234567"], query
    assert mcp_server.tool_list_contacts(query="(555) 000-0000")["error"]["code"] == "no_match"
