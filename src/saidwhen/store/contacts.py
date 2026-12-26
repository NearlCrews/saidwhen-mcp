"""Canonical contact resolution helpers.

Interactive search/MCP resolution reads only the local mirror. Background sync
may populate that mirror from Apple Contacts, optional Google Contacts, and
message-derived fallbacks. Callers should prefer these entry points over
reaching into ``db`` for individual resolution helpers.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from saidwhen import config
from saidwhen.store import message_types

# Re-export the low-level primitives from db so downstream code has a single
# import surface (`contacts`).
from saidwhen.store.db import (
    ALIAS_SOURCE_RANK_SQL,
    PHONE_MIN_DIGITS,
    address_key,
    chat_participant_count_sql,
    fold_name,
    format_participants,
    iter_bounded_contact_rows,
    named_contact_sql,
    normalize_phone,
    phone_digits,
    sql_in_list,
)

__all__ = [
    "MATCH_TIERS",
    "addresses_for_identity",
    "bounded_limit",
    "build_address_book_from_mirror",
    "format_participants",
    "normalize_phone",
    "phone_query_digits",
    "phone_query_forms",
    "resolve_identity",
]

DEFAULT_RESOLVE_CANDIDATE_LIMIT = 1_000
DEFAULT_RESOLVE_VALUE_LIMIT = 1_000
DEFAULT_OPERATIONAL_ADDRESS_LIMIT = 500

# Match strength, strongest first; the position is the tier number used in SQL.
MATCH_TIERS = ("exact", "word", "prefix", "partial")
# A longer query is not a name; it skips the word tiers (exact and partial
# still apply) so the generated SQL stays small.
_MAX_QUERY_WORDS = 16

# A query made only of digits and common phone punctuation. Fewer than
# ``PHONE_MIN_DIGITS`` digits stays an ordinary text query.
_PHONE_QUERY_RE = re.compile(r"\+?[\d\s().-]+")


def bounded_limit(value: object, *, name: str) -> int:
    """Validate one public result cap without accepting booleans or floats."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return max(1, min(value, 10_000))


_bounded_limit = bounded_limit


# An address belongs to the person named by its preferred CURRENT alias. A
# retired alias never contributes a person key, so a number removed from a
# card is its own identity (``address:<address>``) instead of staying glued
# to the person it used to belong to. Sources other than Apple and Google
# (nicknames, legacy names) rank after them, and a combined label of a shared
# address ranks last, so the address is its own identity only while no single
# name claims it.
_CONTACT_IDENTITIES_CTE = f"""
    ranked_contact_aliases AS (
        SELECT address,person_key,
               ROW_NUMBER() OVER (
                   PARTITION BY address
                   ORDER BY
                       {ALIAS_SOURCE_RANK_SQL},
                       last_seen DESC,
                       source COLLATE NOCASE,
                       alias COLLATE NOCASE,
                       person_key
               ) AS preference_rank
        FROM contact_aliases
        WHERE is_current=1 AND person_key IS NOT NULL AND person_key!=''
    ),
    contact_identities AS (
        SELECT c.address,c.display_name,
               COALESCE(a.person_key,'address:' || c.address) AS identity_key
        FROM contacts c
        LEFT JOIN ranked_contact_aliases a
          ON a.address=c.address AND a.preference_rank=1
    )
"""

# One-on-one chats only, tapbacks excluded: the same messages that
# ``search.conversation_stats`` counts by default. ``cp`` is a
# ``chat_participants`` row of the person; both subqueries stay inside that
# one chat.
_SOLO_CHAT_SQL = f"{chat_participant_count_sql('cp.chat_id')}=1"
_NOT_TAPBACK_SQL = message_types.non_tapback_sql("m")
_TAPBACK_SQL = message_types.tapback_sql("m")
_CHAT_LAST_MESSAGE_SQL = f"""(
    SELECT m.date_unix FROM messages m
    WHERE m.chat_id=cp.chat_id AND {_NOT_TAPBACK_SQL}
    ORDER BY m.date_unix DESC,m.rowid DESC
    LIMIT 1
)"""
# Rows of the chat (an index-only count) minus its tapbacks (the partial
# index): one filtered count would fetch every message row of the chat.
_CHAT_MESSAGE_COUNT_SQL = f"""(
    (SELECT COUNT(*) FROM messages m WHERE m.chat_id=cp.chat_id)
    - (SELECT COUNT(*) FROM messages m
       WHERE m.chat_id=cp.chat_id AND {_TAPBACK_SQL})
)"""


def resolve_unique_addresses(
    conn: sqlite3.Connection,
    query: str,
    *,
    max_candidates: int,
    max_values: int,
) -> tuple[dict[str, Any], list[str] | None]:
    """Resolve ``query``; addresses are ``None`` unless exactly one person matched.

    The addresses are the person's complete operational set, not the capped
    list in the returned identity.
    """
    identity = resolve_identity(
        conn,
        query,
        max_candidates=max_candidates,
        max_values_per_candidate=max_values,
    )
    if identity["status"] != "unique":
        return identity, None
    candidate = identity["candidates"][0]
    addresses = candidate["addresses"]
    # The identity already lists every address unless its list was cut short.
    # Only then, or when the set is too large to operate on (which the full
    # read refuses), is the person's address set read again.
    if (
        candidate.get("addresses_truncated", True)
        or len(addresses) > DEFAULT_OPERATIONAL_ADDRESS_LIMIT
    ):
        return identity, addresses_for_identity(conn, candidate["identity_key"])
    return identity, list(addresses)


def addresses_for_identity(
    conn: sqlite3.Connection,
    identity_key: str,
    *,
    max_values: int = DEFAULT_OPERATIONAL_ADDRESS_LIMIT,
) -> list[str]:
    """Load a unique identity's complete operational address set.

    Public identity metadata is intentionally capped to keep MCP responses
    small. Conversation queries must not use that presentation cap or they can
    silently miss a chat belonging to a later address. Refuse an implausibly
    large/corrupt identity instead of operating on a partial set.
    """
    limit = _bounded_limit(max_values, name="max_values")
    rows = conn.execute(
        f"""
        WITH {_CONTACT_IDENTITIES_CTE}
        SELECT address
        FROM contact_identities
        WHERE identity_key=?
        ORDER BY address
        LIMIT ?
        """,
        (identity_key, limit + 1),
    ).fetchall()
    if len(rows) > limit:
        raise RuntimeError("contact identity exceeds the operational address limit")
    return [str(row["address"]) for row in rows]


def phone_query_digits(needle: str) -> str | None:
    """Return the digits of ``needle`` when it is written as a phone number.

    They match a phone address by substring. This does not run the phone
    parser; ``phone_query_forms`` adds the normalized form.
    """
    if not _PHONE_QUERY_RE.fullmatch(needle):
        return None
    digits = phone_digits(needle)
    return digits if len(digits) >= PHONE_MIN_DIGITS else None


def phone_query_forms(needle: str) -> tuple[str, str] | None:
    """Return ``(normalized, digits)`` when ``needle`` is written as a phone number.

    Handles are stored as Messages reports them (E.164 such as
    ``+15551234567``), so ``(555) 123-4567`` must be normalized for an exact
    address match and reduced to digits for a substring match.
    """
    digits = phone_query_digits(needle)
    return None if digits is None else (normalize_phone(needle), digits)


def _name_tier_sql(key: str) -> tuple[str, dict[str, Any]]:
    """Return the ``CASE`` scoring a space-padded ``name_key`` against a folded query.

    A folded name is words of letters, marks, and digits joined by single
    spaces, so ``instr`` against a space-padded word is a whole-word test and
    against a space-prefixed word is a word-prefix test.
    """
    params: dict[str, Any] = {"name_exact": f" {key} ", "name_part": key}
    whens = ["WHEN name_key=:name_exact THEN 0"]
    words = sorted(set(key.split()))
    if 0 < len(words) <= _MAX_QUERY_WORDS:
        for index, word in enumerate(words):
            params[f"word{index}"] = f" {word} "
            params[f"prefix{index}"] = f" {word}"
        whole = " AND ".join(f"instr(name_key,:word{index})>0" for index in range(len(words)))
        prefix = " AND ".join(f"instr(name_key,:prefix{index})>0" for index in range(len(words)))
        whens += [f"WHEN {whole} THEN 1", f"WHEN {prefix} THEN 2"]
    whens.append("WHEN instr(name_key,:name_part)>0 THEN 3")
    return f"CASE {' '.join(whens)} END", params


def _match_identities(
    conn: sqlite3.Connection,
    needle: str,
    *,
    current: bool,
    candidate_limit: int,
) -> list[sqlite3.Row]:
    """Return the identities in the strongest matching tier, most recent first.

    One statement scores every searchable value once, keeps the identities at
    the best tier found, and orders them before applying the candidate cap.
    The current pass searches addresses, display names, and current aliases;
    the former pass searches retired aliases only.
    """
    name_tier, params = _name_tier_sql(fold_name(needle))
    address_exact = "CASEFOLD(address)=:address_query"
    address_part = "instr(CASEFOLD(address),:address_query)>0"
    phone = phone_query_forms(needle)
    if phone is not None:
        address_exact += " OR address=:phone_exact"
        address_part += " OR instr(address,:phone_digits)>0"
        params.update(phone_exact=phone[0], phone_digits=phone[1])
    params.update(
        address_query=needle.casefold(),
        current=int(current),
        field_chars=config.MIRROR_CONTACT_MAX_FIELD_CHARS,
        candidate_limit=candidate_limit,
    )
    # ``name_rows`` is materialized so the Python folding callback runs once
    # per stored name, not once per tier test. A current alias equal to its
    # address's display name is already covered by the display-name row.
    return conn.execute(
        f"""
        WITH {_CONTACT_IDENTITIES_CTE},
        name_rows AS MATERIALIZED (
            SELECT ci.identity_key,ci.address,
                   ' ' || FOLD_NAME(substr(ci.display_name,1,:field_chars)) || ' '
                       AS name_key
            FROM contact_identities ci
            WHERE :current=1 AND ci.display_name!='' AND ci.display_name!=ci.address
            UNION ALL
            SELECT ci.identity_key,ci.address,
                   ' ' || FOLD_NAME(substr(a.alias,1,:field_chars)) || ' '
            FROM contact_identities ci
            JOIN contact_aliases a ON a.address=ci.address
            WHERE a.is_current=:current AND a.alias!=a.address
              AND (:current=0 OR a.alias!=COALESCE(ci.display_name,''))
        ),
        scored AS (
            SELECT identity_key,address,{name_tier} AS tier
            FROM name_rows
            UNION ALL
            SELECT identity_key,address,
                   CASE WHEN {address_exact} THEN 0 WHEN {address_part} THEN 3 END
            FROM contact_identities
            WHERE :current=1
        ),
        ranked AS (
            SELECT identity_key,address,tier,MIN(tier) OVER () AS best_tier
            FROM scored
            WHERE tier IS NOT NULL
        ),
        winners AS (
            SELECT r.identity_key,r.best_tier AS tier,
                   COALESCE(
                       MIN(CASE
                           WHEN {named_contact_sql("c")}
                           THEN substr(c.display_name,1,:field_chars)
                       END),
                       MIN(substr(c.address,1,:field_chars))
                   ) AS candidate_name
            FROM (
                SELECT DISTINCT identity_key,best_tier
                FROM ranked
                WHERE tier=best_tier
            ) r
            JOIN contact_identities ci ON ci.identity_key=r.identity_key
            JOIN contacts c ON c.address=ci.address
            GROUP BY r.identity_key,r.best_tier
        )
        SELECT w.identity_key,w.candidate_name,w.tier,
               MAX({_CHAT_LAST_MESSAGE_SQL}) AS last_unix,
               COUNT(*) OVER () AS total_candidates
        FROM winners w
        LEFT JOIN contact_identities ci ON ci.identity_key=w.identity_key
        LEFT JOIN chat_participants cp ON cp.handle=ci.address AND {_SOLO_CHAT_SQL}
        GROUP BY w.identity_key,w.candidate_name,w.tier
        ORDER BY last_unix IS NULL,last_unix DESC,
                 w.candidate_name COLLATE NOCASE,w.identity_key
        LIMIT :candidate_limit
        """,
        params,
    ).fetchall()


def resolve_identity(
    conn: sqlite3.Connection,
    query: str,
    *,
    max_candidates: int = DEFAULT_RESOLVE_CANDIDATE_LIMIT,
    max_values_per_candidate: int = DEFAULT_RESOLVE_VALUE_LIMIT,
    include_activity: bool = False,
) -> dict[str, Any]:
    """Return ``unique``, ``ambiguous``, or ``not_found`` contact candidates.

    Names are compared in folded form (``db.fold_name``) through four
    tiers, and only the strongest tier that matches anyone counts:

    0. ``exact``: the address matches (case-insensitively, or as a normalized
       phone number), or the query equals a name.
    1. ``word``: every query word is a whole word of a name, in any order.
    2. ``prefix``: every query word starts a word of a name.
    3. ``partial``: the query is contained in a name or an address, or its
       phone digits are contained in a phone address.

    The tiers run over addresses, display names, and current aliases. Former
    aliases are searched, by the same tiers, only when nothing current
    matches at any tier; ``former_name`` is then true. ``status`` is
    ``unique`` exactly when the winning tier holds one identity.

    Candidates are ordered by their newest one-on-one message (people never
    messaged last), then name, then identity key. ``include_activity`` adds
    ``last_message`` and ``message_count`` to each candidate: the newest
    message and the number of messages in the person's one-on-one chats,
    tapbacks excluded, as ``search.conversation_stats`` reports them.

    No AppleScript, network, or provider API call is ever made from this
    function, keeping MCP latency deterministic. Candidate, address, alias,
    and source rows are bounded in SQL; truncation metadata is explicit so
    callers never mistake a partial identity for a complete one.
    """
    needle = (query or "").strip()
    not_found: dict[str, Any] = {
        "status": "not_found",
        "query": needle,
        "match": None,
        "former_name": False,
        "total_candidates": 0,
        "candidates_truncated": False,
        "candidates": [],
    }
    if not needle:
        return not_found
    candidate_limit = _bounded_limit(max_candidates, name="max_candidates")
    value_limit = _bounded_limit(
        max_values_per_candidate,
        name="max_values_per_candidate",
    )
    selected = _match_identities(conn, needle, current=True, candidate_limit=candidate_limit)
    former_name = not selected
    if former_name:
        selected = _match_identities(conn, needle, current=False, candidate_limit=candidate_limit)
    if not selected:
        return not_found

    total_candidates = int(selected[0]["total_candidates"])
    candidates = [
        {
            "name": row["candidate_name"],
            "addresses": [],
            "aliases": [],
            "sources": [],
            "identity_key": row["identity_key"],
            "addresses_truncated": False,
            "aliases_truncated": False,
            "sources_truncated": False,
        }
        for row in selected
    ]
    grouped = {candidate["identity_key"]: candidate for candidate in candidates}
    identities_sql, identity_params = sql_in_list(list(grouped))
    # The identities' addresses, selected once; every detail below joins from
    # them through an index instead of evaluating the identity query again.
    selected_cte = f"""
        WITH {_CONTACT_IDENTITIES_CTE},
        selected AS MATERIALIZED (
            SELECT identity_key,address
            FROM contact_identities
            WHERE identity_key IN {identities_sql}
        )
    """
    field_chars = config.MIRROR_CONTACT_MAX_FIELD_CHARS
    totals: dict[tuple[str, str], int] = {}
    for row in conn.execute(
        f"""
        {selected_cte},
        values_to_rank AS (
            SELECT 'addresses' AS field,identity_key,substr(address,1,?) AS value
            FROM selected
            UNION ALL
            SELECT DISTINCT 'aliases',s.identity_key,substr(a.alias,1,?)
            FROM selected s JOIN contact_aliases a ON a.address=s.address
            WHERE a.alias IS NOT NULL AND a.alias!=''
            UNION ALL
            SELECT DISTINCT 'sources',s.identity_key,substr(a.source,1,?)
            FROM selected s JOIN contact_aliases a ON a.address=s.address
            WHERE a.source IS NOT NULL AND a.source!=''
        ),
        ranked AS (
            SELECT field,identity_key,value,
                   ROW_NUMBER() OVER (
                       PARTITION BY field,identity_key ORDER BY value COLLATE NOCASE
                   ) AS value_rank,
                   COUNT(*) OVER (PARTITION BY field,identity_key) AS total_values
            FROM values_to_rank
        )
        SELECT field,identity_key,value,total_values
        FROM ranked
        WHERE value_rank <= ?
        ORDER BY field,identity_key,value_rank
        """,
        (*identity_params, field_chars, field_chars, field_chars, value_limit),
    ):
        grouped[row["identity_key"]][row["field"]].append(row["value"])
        totals[row["field"], row["identity_key"]] = int(row["total_values"])
    for field in ("addresses", "aliases", "sources"):
        for key, candidate in grouped.items():
            candidate[f"{field}_truncated"] = totals.get((field, key), 0) > len(candidate[field])
    if include_activity:
        counts = {
            row["identity_key"]: int(row["message_count"] or 0)
            for row in conn.execute(
                f"""
                {selected_cte}
                SELECT s.identity_key,SUM({_CHAT_MESSAGE_COUNT_SQL}) AS message_count
                FROM selected s
                JOIN chat_participants cp ON cp.handle=s.address AND {_SOLO_CHAT_SQL}
                GROUP BY s.identity_key
                """,
                identity_params,
            )
        }
        for row in selected:
            candidate = grouped[row["identity_key"]]
            last_unix = row["last_unix"]
            candidate["last_message"] = (
                config.format_ts(last_unix) if last_unix is not None else None
            )
            candidate["message_count"] = counts.get(row["identity_key"], 0)

    return {
        "status": "unique" if total_candidates == 1 else "ambiguous",
        "query": needle,
        "match": MATCH_TIERS[int(selected[0]["tier"])],
        "former_name": former_name,
        "total_candidates": total_candidates,
        "candidates_truncated": total_candidates > len(candidates),
        "candidates": candidates,
    }


def build_address_book_from_mirror(conn: sqlite3.Connection) -> dict[str, str]:
    """Build an address book dict from the mirror's contacts table.

    Only includes contacts with a resolved display_name (not the raw address).
    Each is keyed by its address as stored and by ``address_key``, the two
    forms ``db.lookup_contact_name`` tries.
    """
    contacts: dict[str, str] = {}
    for addr, name in iter_bounded_contact_rows(conn, resolved_only=True):
        if name is None:
            continue
        contacts[addr] = name
        contacts[address_key(addr)] = name
    return contacts
