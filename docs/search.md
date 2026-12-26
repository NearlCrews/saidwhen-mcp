# Search reference

What the tools accept and return. The rules an agent must follow when it
uses them (untrusted text, error codes, deliberate paging) are in
[LLM safety](llm-safety.md).

- [Tools](#tools)
- [People](#people)
- [Modes](#modes)
- [Results](#results)
- [Dates](#dates)

## Tools

| Tool | When to use |
| --- | --- |
| `search_messages` | Find messages about a topic, word, or phrase; optional contact and date filters. Default search tool. |
| `get_conversation` | Read the messages with one person, newest first, with a stable cursor; also the context around a search hit (pass the hit's `chat_id` to read a group chat). |
| `resolve_contact` | Identify who a name, nickname, phone number, or email refers to (`unique`/`ambiguous`/`not_found`), how strongly it matched, and when each candidate was last messaged. |
| `list_contacts` | Browse or filter contacts page by page. |
| `conversation_stats` | Message counts and first/last timestamps with one person, without message bodies. |
| `list_conversations` | List recently active chats and last-message direction. |
| `find_unreplied` | Find one-on-one chats awaiting your reply. |
| `index_status` | Report freshness, integrity, pending repairs, and available search modes. |

All eight are read-only. One call returns at most 100 results and about
60 KB of JSON; larger answers are paged.

The server also registers the prompts `catch_up_with` and `find_unreplied`.
The bounded `contacts://all` resource is disabled by default; opt in with
`IMSG_EXPOSE_CONTACT_RESOURCE=1`, or use the filtered, paged contact tools.

## People

A `contact` argument accepts a name, nickname, email, or phone number in any
common format, and must match exactly one person. Names are compared in
folded form: case, Latin accents, apostrophe style, punctuation, and spacing
are ignored.

Matching is tiered, and only the strongest tier that matches anyone counts,
so `Al` finds "Al Example" rather than "Sally Example":

| `match` | Rule |
| --- | --- |
| `exact` | The address matches (a phone number in any format), or the query equals a name, nickname, or other alias |
| `word` | Every query word is a whole word of a name, in any order (`Example, Sam` finds "Sam J. Example"; `Al` does not find "Sally") |
| `prefix` | Every query word begins a word of a name (`Theo` reaches "Theodora" only when nobody has the word "Theo") |
| `partial` | The query is contained in a name or an address, or its phone digits are contained in a phone address |

- **One person or several.** The result is `unique` exactly when the winning
  tier holds one person, otherwise `ambiguous`.
- **Former names.** Aliases a contact no longer carries are searched, by the
  same tiers, only when no address, name, or current alias matches at any
  tier; `former_name` is then true.
- **Addresses without a card.** A phone number or email with no current
  contact card is its own identity, even if it once belonged to a named
  card.
- **Best guesses.** A unique match that is not `exact`, or that has
  `former_name: true`, is a best guess. `search_messages`,
  `get_conversation`, and `conversation_stats` resolve their `contact`
  argument the same way and report who they used (see [Results](#results)).
- **Settling an ambiguous name.** Each `resolve_contact` candidate reports
  `last_message` (local time, or null) and `message_count`: the newest
  message and the number of messages in the one-on-one chat with that
  person, tapbacks excluded (retracted rows remain counted, matching
  `conversation_stats`). Candidates are ordered by `last_message`, newest
  first, then people never messaged, then by name and identity key, so the
  order and the candidate cap are deterministic. `total_available` reports
  the full number of matching people when `candidates` is capped.
- **Browsing.** `list_contacts` filters by a folded substring of a name or
  alias, or by a substring of an address.

Names come from the last contact refresh, which runs only during sync or
`saidwhen-sync --refresh-names`; a tool call never contacts Apple or Google.
How cards are linked into one person, and how nicknames and shared numbers
are handled, is in
[Contact names and identities](architecture.md#contact-names-and-identities).

## Modes

| `mode` | What runs | Network |
| --- | --- | --- |
| `local` (alias `fts`) | Keyword search in the SQLite full-text index | None |
| `semantic` (alias `vector`) | Meaning-based search over embedded conversation chunks | The query text goes to the embedding provider |
| `hybrid` | Semantic and keyword results fused | The query text goes to the embedding provider |
| `auto` (default) | The owner's default mode | That of the mode it runs |

**Local.** Pass 1 to 4 distinctive keywords. The query uses FTS5 syntax
(quoted phrases, `OR`, `NOT`, `prefix*`). The result's `query_strategy` says
how it was read:

| `query_strategy` | What matched |
| --- | --- |
| `exact` | The query as written; every keyword is required. |
| `all_terms` | The punctuation in the query is not valid FTS5 syntax (`Luigi's`, `wi-fi`, `3:30`), so each word was quoted. Every keyword is still required, and quoted phrases, `AND`, `OR`, `NOT`, parentheses, and a trailing `*` keep their meaning. |
| `any_terms` | No message has every keyword, so any keyword that is not a filler word counts (words of 4 or more characters also match prefixes). |

What a query excludes with `NOT` stays excluded in every retry. A query with
`NOT` is not retried at all when it is unclear what `NOT` covers: an
unbalanced parenthesis or quote, a `NEAR` group, or a word followed by a
colon (a column filter in FTS5). `-word` does not exclude; use `NOT`. The
strategy depends only on the query and its filters, never on the page, so
every page of one query is stable.

Messages come before tapback reactions (`is_reaction`), which quote the
message they answer. A reaction is still listed because it can hold the only
copy of a message that is no longer archived.

Two kinds of text cannot be matched as you might expect, because the index
stores runs of letters and digits:

- An emoji is not indexed, so a query of only emoji finds nothing. Search for
  a word near it.
- Chinese, Japanese, and Korean text is indexed as whole runs between spaces
  and punctuation. `東京` does not find `東京タワー`; `東京*` finds a run that
  starts with it, and nothing finds the middle of a run.

**Semantic and hybrid.** These need semantic indexing
([README](../README.md#semantic-search-opt-in)) and a complete, healthy
index. A caller that names one of these modes gets that mode or the
`semantic_unavailable` error, never another mode. Paging stops at `offset`
1,000 (see `max_offset` under [Results](#results)); hybrid fuses a
fixed-size candidate window so its pages are stable too.

**Auto.** A search that names no mode runs in the owner's default mode:
`local`, unless `IMSG_DEFAULT_SEARCH_MODE` is `semantic` or `hybrid`, which
counts only with `IMSG_ENABLE_SEMANTIC_INDEX=1` and `OPENAI_API_KEY` set.
When that default is semantic or hybrid and semantic search cannot answer
(the index is busy, incomplete, or stale, or the provider call fails), the
first page (`offset` 0) falls back to local search: the result has
`effective_mode: "local"` and a `fallback` note telling the caller to pass
`mode="local"` to continue paging. A later page never falls back; when
semantic search cannot answer it, the call returns `semantic_unavailable`.

## Results

Every successful result is a JSON object. The fields a caller should read:

| Field | Meaning |
| --- | --- |
| `results`, `count` | The rows of this page and how many there are. |
| `has_more` | True when more rows exist beyond this page. |
| `next_offset` | The `offset` for the next page; null when there is none or when it would pass the largest offset (see `pagination_truncated`). Offset-paged tools also echo the request's `offset`. `get_conversation` pages with `next_cursor` instead, passed back as `cursor`. |
| `effective_mode` | The mode that produced a `search_messages` result: `local`, `semantic`, or `hybrid`. |
| `external_api_used` | True when this call sent the query text for embedding, including when the result then came from local search. False for every other tool and for `local` searches. An error result has it, as true, only when the query was sent before the search failed. |
| `contact` | The person a `contact` argument resolved to: `name`, `match` (the tier above), and `former_name`. Present on `search_messages` only when a `contact` was given. |
| `fallback` | Present only when a search that named no mode answered its first page from local search because semantic search was unavailable. To page further, pass `mode="local"` with `offset=next_offset`. |
| `query_strategy` | On local hits, how the query was read: `exact`, `all_terms`, or `any_terms` (see [Modes](#modes)). |
| `is_reaction` | On local hits, true for a tapback reaction. Reactions are listed after every message. |
| `hint` | On an empty first search page, how to retry. |
| `pagination_truncated` | More rows exist, but the next page would pass the largest offset: 100,000, or `max_offset` in semantic and hybrid mode. `next_offset` is null. Narrow the query, dates, or contact; a semantic or hybrid search can also use `mode="local"`. |
| `max_offset` | Semantic and hybrid only: the largest offset that mode can page to. |
| `chat_id`, `message_id` | On each search hit: the chat it belongs to (omitted only on a rare orphaned message with no chat join) and, for local hits, the message. `get_conversation` accepts the `chat_id` to read exactly that chat, group chats included, with `contact` naming someone in it. |
| `body_truncated` | A message body was shortened. If the whole page would exceed the response size cap, a smaller `limit` returns more of it. No call returns more than 16,000 UTF-8 bytes of one body: 16,000 plain English characters, fewer in other scripts. |
| `*_truncated` | A nested list (candidates, addresses, aliases, attachment types) was cut at its cap. |

A failed call returns an error object with a stable `code`; the codes and
their recovery steps are in
[LLM safety](llm-safety.md#result-contract).

## Dates

`after` and `before` accept an ISO date, `YYYY-MM-DD`, with an optional time
and `Z` or a UTC offset, or one of these relative forms: `today`,
`yesterday`, `this|last week`, `this|last month`, `this|last year`,
`past N days|weeks|months|years`, `last N days|weeks|months|years`.

- Dates are read in the local timezone, and weeks start on Monday.
- "Past N" and "last N" mean the same, and the number is optional for a
  single unit (`past week` is `past 1 week`).
- "last week" is the previous calendar week. "past N months" subtracts
  calendar months, so the day of the month is kept (or clamped to the end of
  a shorter month), not 30·N days.
- `after` is inclusive and `before` is exclusive. To include a whole
  calendar day, use the following date as `before`.
- A date without a time starts at the earliest real instant of that local
  day.
- A time without `Z` or an offset that falls in a daylight-saving gap or in
  the repeated hour is rejected; add `Z` or an offset for those instants.
- Local mode applies the bounds to individual messages. Semantic and hybrid
  modes score whole chunks, so they leave out chunks that straddle either
  bound; use local mode when exact boundary coverage matters.
