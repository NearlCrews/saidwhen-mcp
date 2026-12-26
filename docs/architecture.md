# Architecture and data boundaries

This is the current architecture contract. Historical notes under
`docs/decisions/` are decision records, not implementation guidance.

## System shape

```text
Messages chat.db (opened read-only)
              │
              ▼
configured IMSG_DATA_DIR
  ├─ SQLite mirror + FTS + contacts + operational/action state
  ├─ JSON watermarks/locks
  └─ optional LanceDB chunks and vectors
       │                    │
       │                    └─ explicit semantic indexing/search
       │                       → embedding API
       ▼
stdio MCP server
  └─ local read tools; semantic/vector/hybrid search is explicit
       ▲
       └─ MCP host (stdio) + optional skills/apple/saidwhen

SQLite mirror → saidwhen-actions → completion provider
                                 ├─ Google Calendar API (dual-gated)
                                 └─ Apple Reminders via AppleScript (dual-gated)
```

The sync LaunchAgent invokes only `saidwhen-sync`; it does not invoke the
MCP server or action scanner. A separate, opt-in LaunchAgent
(`local.saidwhen-actions`) runs `saidwhen-actions --live` hourly and stays
inert unless `IMSG_ACTIONS_ENABLED=1`.

## Components

The code is one Python package, `src/saidwhen/`, and module paths in this
document are relative to it. `setup.sh` installs the package in place, which
puts five commands in `.venv/bin`:

| Command | Module |
| --- | --- |
| `saidwhen-sync` | `sync.py` |
| `saidwhen-search` | `search.py` |
| `saidwhen-mcp` | `mcp_server.py` |
| `saidwhen-actions` | `actions/scanner.py` |
| `saidwhen-google` | `integrations/google_api.py` |

| Component | Responsibility | External boundary |
| --- | --- | --- |
| `config.py` | Environment precedence, paths, privacy defaults, timezone/DST validation, private-file helpers | Reads the project dotenv file after ownership/mode checks |
| `sync.py` | Read Messages, reconcile/upsert the mirror, rebuild chunks, optionally embed | Read-only Messages source; optional embedding API |
| `store/db.py` | Forward-only SQLite schema/migrations, transactional writes, and the contact-name refresh that merges Apple Contacts with authorized Google contacts | Apple Contacts; Google People API during refresh |
| `store/contacts.py` | Resolve a name or address to one identity from the mirror's stored names | None |
| `store/bursts.py` | Deterministic bounded conversation context grouping | None |
| `integrations/bounded_subprocess.py` | Process-group timeouts, combined output ceilings, and a minimal allowlisted environment (no API keys or dotenv values) for the local helpers `osascript` and, when installed, `remindctl` | Local subprocesses only |
| `store/message_types.py` | Shared Apple reaction-row classification and attachment markers | None |
| `store/typedstream.py` | Strict `attributedBody` decoding and archive-metadata scrubbing | None |
| `search.py` | Local FTS, optional semantic/hybrid retrieval, conversation/contact queries | Embedding API only for semantic/vector/hybrid |
| `mcp_server.py` | Bounded MCP 2 stdio tools, prompts, and optional resource | No direct contact/OAuth/Calendar calls; search mode determines embedding use |
| `actions/scanner.py` | Action CLI entry point: scanner state/watermarks, shared run lock, review commands, and the delivery loop that joins the modules below | None directly (delegates to the modules below) |
| `actions/extraction.py` | Trigger selection from the mirror, bounded prompt/request assembly, provider calls, strict model-output validation, one-time upload disclosure | Completion provider (the only path message text leaves the machine for actions) |
| `actions/ledger.py` | Durable candidate identity, persisted payloads, per-trigger extraction snapshots, idempotent status transitions | None |
| `actions/delivery.py` | Calendar/Reminders sinks, deterministic event IDs, private origin properties, sanitized titles and budgeted notes | Calendar; Reminders via AppleScript (`remindctl` only for an optional geofence) |
| `actions/duplicates.py` | Deterministic restatement check: compares a new create candidate with actions already created from the same chat (sink, date/time, title-word overlap) | None |
| `actions/plan_changes.py` | Ledger-backed correlation of reschedule/relocate/cancel follow-ups, gated PATCHes, description backfill | Calendar; one optional bounded tie-break model call |
| `actions/backlog.py` | Read-only count of the messages a live scan has yet to read, for `index_status` | None |
| `actions/text.py` | Pure text bounding: control-character scrubbing, length budgets, origin tags, HTML escaping, leak-free error rendering | None |
| `integrations/google_api.py` | Separate least-privilege Contacts and Calendar OAuth stores | Google OAuth/People/Calendar |
| `integrations/openai_client.py` | Bounded OpenAI SDK 3.x clients and response handling | OpenAI API |
| `version.py` | Single source of the application version: the installed package's version and the one the MCP server reports | None |
| `skills/apple/saidwhen/SKILL.md` (repository root) | Agent skill: when to use the archive, tool selection, untrusted-text handling | None (loaded by the MCP host) |

## Source and mirror

Sync opens `chat.db` read-only and has no other message source. The read
preserves supported native edits, retractions, reactions, attachments, chat
membership, and GUID identity. A routine run reads appended rows by ROWID range and rechecks
edit/unsend stamps only from the oldest mirrored message inside
`IMSG_REVISION_OVERLAP_HOURS` upward, so neither query scans the whole
`message` table; the periodic `IMSG_REVISION_SWEEP_HOURS` sweep rechecks
every synced row. A message joined to several chats is mirrored under its
lowest chat ROWID. Fetched rows that render no searchable text (reactions
outside the known tapback set, blank bodies) or whose date Python cannot
represent are not mirrored, but they do advance the ROWID watermark. A later
edit or unsend reaches the mirror through the revision stamps. The sweep also
rereads rows from the overlap window that the mirror lacks or holds without a
chat, because Messages can fill those in without a stamp; older ones need
`--full`. An edit that leaves an ordinary message with neither body nor
attachment is mirrored as an unsend; a body that is present but cannot be
decoded leaves the mirrored text alone. Bytes in a message body that are not
valid UTF-8 become replacement characters, so one malformed message cannot
stop sync.

A reaction's text quotes the message it reacts to. The quote is removed when
that message is unsent or purged, and kept when it only disappeared from
`chat.db`.

The SQLite mirror is an archive by default. Incremental sync never deletes
source or mirror rows merely because they disappeared from Messages.
`--reconcile-source` is report-only unless the explicit deletion gate is
present, and mass deletion has a second threshold override. `--purge-before`
is a separate forward-only local retention policy.

A source ROWID/GUID identity conflict is a generation boundary, not a normal
edit. Sync stops before mutation and emits the stable
`source_identity_conflict` error instead of guessing how to combine a restored
Messages database with existing retention and action state. Every run first
compares the message GUIDs of a bounded sample of the newest rows it has
already read, because a replacement with lower ROWIDs has no new rows to
compare. If the mirror holds none of the sampled rows, it warns and continues.
A changed chat GUID is not a conflict: Messages can rewrite those in place.

## Contact names and identities

Contact providers are read only by the background name refresh in
`store/db.py` (`refresh_contact_names`), never by search or MCP requests.
Apple Contacts is read from the local AddressBook databases, read-only and
with row, field, and database-count limits; if that fails, a bounded
AppleScript query supplies phone numbers and names only. Google Contacts is
read through the People API when authorized, with page, item, field, and
runtime limits. Each provider returns one snapshot: its cards (record key,
name, addresses, nicknames) and whether the read succeeded. A read that fails
or exceeds a limit yields no partial data.

Names are stored per address in `contact_aliases` with their source:
`apple` and `google` (the card name), `apple-nickname` and `google-nickname`
(nicknames), and `legacy` (names recorded before sources were tracked). Each
row carries a `person_key`; addresses with the same key are one person.

- **Display name.** The current Apple name, else the current Google name,
  else a current legacy alias, else the raw address. A nickname is searchable
  but is never the display name.
- **Removal.** Each successful read replaces that provider's aliases. An
  address the provider no longer lists keeps its former alias as a
  non-current, still searchable row, and its display name falls back along
  the order above. A provider name also retires the legacy alias and any
  combined label of that address.
- **Failure.** A provider that could not be read keeps its last known-good
  aliases, and aliases of the other provider keep their links to its people.
- **One person, several cards.** Cards are linked into one person when they
  share an address and have the same name, or when they are in different
  accounts (different AddressBook source directories, or Apple and Google)
  under the same name and no account holds two people with that name. Two
  same-named cards in one account that share no address are treated as two
  people, and that name is then not linked across accounts. Names are
  compared ignoring case, Latin accents, apostrophe style, punctuation, and
  spacing. Every address of a linked person stores one key: an Apple record
  key when there is one, then the lowest.
- **Shared address.** An address on two or three differently named cards of
  one provider can be named with a combined label such as
  `Alice Example or Bram Example`, stored under its own `shared:<address>`
  key so it belongs to neither person. The label is a last resort: a single
  name for the address from either provider, or a legacy alias, is used
  instead, and the address then belongs to that person. With four or more
  names and nothing else, the address stays unnamed.
- **Mass-clear guard.** A refresh that would reset a large share of the
  named contacts to their raw address is rolled back, unless it was requested
  with `--refresh-names`. See
  [operations](operations.md#mass-clear-guard).
- **Partial read.** The AppleScript fallback has no record IDs, emails, or
  nicknames: each of its phone numbers is its own card, and because it does
  not see the whole address book, a refresh from it adds and renames but
  retires nothing.

## Local storage

The configured `IMSG_DATA_DIR` is one coherent recovery unit and is hardened to
owner-only access. It contains:

- the SQLite mirror, local FTS, schema migrations, contacts, message/chat
  relations, action ledger, integration health, the chunk-rebuild queue, and
  the pending vector-deletion queue;
- JSON sync/scanner watermarks and owner-only lock files;
- local chunk metadata and, when enabled, LanceDB vectors/index state.

SQLite writes are transactional. Migrations are forward-only and idempotent.
Chunk changes are queued durably so a crash cannot leave the local and semantic
representations silently inconsistent. Chunk IDs are content-addressed:
rebuilds rewrite only chunks whose text changed, unchanged chunks keep their
embeddings, and chunks whose messages are no longer mirrored are kept as
history because nothing can regenerate them. Messages may keep only recent
history in `chat.db`, so the mirror can be the only long-term copy. When a
message is deleted, moved to another chat, or redated, exactly the chunks whose
time span holds its old place are removed in the same transaction. Replaced
vector IDs are queued and deleted before semantic reads reopen, even when
indexing is currently disabled. Semantic health/fingerprint state
blocks retrieval when the configured embedding model or dimensions do not
match the stored index.

OAuth credentials, the dotenv file, LaunchAgent registration, and scheduler
logs are outside `IMSG_DATA_DIR`; they require separate deployment recovery.

## Search and MCP contract

Local FTS is the default and requires no API key. It first runs the query as
written (implicit AND), or with its words quoted when FTS5 refuses the
punctuation, and, only when that matches nothing, an OR of its non-filler
keywords; responses report `query_strategy`. Semantic indexing stays off until
`IMSG_ENABLE_SEMANTIC_INDEX=1`; possession of a key alone is insufficient.
`semantic`, `vector`, and `hybrid` search upload the query and
may use stored externally generated vectors. `local` and `fts` remain local.
The default mode, `auto`, is the mode the owner configured, `local` unless
they chose otherwise; see [Modes](search.md#modes).

MCP is stdio-only and has no per-caller authentication. Application-level
errors use one stable envelope, defined with its codes in
[LLM safety](llm-safety.md#result-contract). Error envelopes are also flagged
`isError` on the wire, and results are sent as compact JSON matching
`structuredContent`. Protocol/schema rejection can occur before a tool
function runs. Successful tool envelopes include `external_api_used`, as do
errors that follow an upload of the query; every result count, offset,
cursor, nested identity list, and UTF-8 response is bounded. Message bodies
and previews are fenced and must be treated as untrusted archive data.

## Action extraction and side effects

The action scanner is operationally separate from semantic indexing and from
the sync scheduler. [Action scanner](actions.md) describes what it sends and
writes; this section covers the pipeline and why it is safe to retry. The
scanner:

1. selects a bounded new inbound trigger and bounded same-chat context;
2. fences all archive values as untrusted data;
3. calls one OpenAI Responses API request per authoritative trigger;
4. validates schema, provenance, date/time, confidence, and source revision;
5. durably reserves an idempotent candidate before any external write;
6. enriches ordinary create actions deterministically from mirror rows
   (contact names, slot-mapped times, locations, opt-in verbatim excerpts),
   with only the bounded plan-change tie-break as an exception;
7. before any write, compares each create candidate with actions already
   created from the same chat: a clear restatement is finalized as
   `dismissed` (`duplicate of …`) and a partial match parks in
   `--review-actions`;
8. writes only when both `IMSG_ACTIONS_ENABLED=1` and `--live` are present.

The watermark passes a trigger once step 5 has stored its answer. A write that
fails after that is retried from the ledger at the start of a later live run,
without another model call; see
[Writes that wait](actions.md#writes-that-wait).

None of these steps run without `IMSG_ACTIONS_ENABLED=1`; possession of a key
alone sends nothing.

Why a retry cannot duplicate or misdirect a write:

- **One candidate per trigger.** The ledger key identifies a trigger
  message, so a retry of the same message reuses the stored payload and
  cannot create a differently worded item.
- **Calendar.** Event IDs are deterministic, making a duplicate-ID conflict a
  successful retry signal.
- **Reminders.** A reminder write cannot give the same atomic guarantee, so
  it is never repeated blindly. The scanner first checks that Reminders
  answers, so a missing permission leaves the reminder queued. When a write
  reports failure, or an earlier run stopped mid-write, it asks Reminders
  whether the reminder exists (same title, same details and conversation
  time, and not recorded for another action): found is recorded as written
  with the reminder's ID, confirmed absent is written (once more, for a
  reported failure), and no answer, an answer that may mean another reminder
  from the same message, a second failure, or an actionable source edit stops
  in `needs_review`.
- **One item per plan.** Because the key names a message and not a plan,
  retries alone would let every message that repeats a plan create its own
  item. `actions/duplicates.py` closes that gap locally, with no provider call
  and no Calendar or Reminders lookup, before a candidate is marked
  `attempting`, so a failed check leaves it retryable. The matching rules are
  in [Repeated messages](actions.md#repeated-messages).
- **Plan changes.** Candidates come from the local action ledger only:
  scanner-created `imsg…` events in the same chat within a bounded date
  window, with live payload and trigger rows. The event is verified again
  before a PATCH; see [Plan changes](actions.md#plan-changes).
- **Origin metadata.** Calendar's
  [private extended properties][calendar-properties] store a versioned
  scanner marker and the trigger message's handle (`imessage_sender`, a
  phone number or email address copied from the mirror row, never from model
  output). They keep backfill and plan-change correlation independent of
  visible titles and of contact names that can be renamed, and they
  supplement the local ledger and deterministic ID; they never authorize a
  write themselves. Extracted actions carry both the display name (`sender`)
  and that handle (`sender_handle`) in their persisted ledger payload; older
  payloads without a handle are still readable.

[calendar-properties]: https://developers.google.com/workspace/calendar/api/guides/extended-properties

## Configuration and permissions

Recognized settings resolve in this order:

1. process environment;
2. project `.env`;
3. code defaults.

The dotenv file must be regular, current-user-owned, non-symlinked, and
owner-only. It is read from the checkout root, and relative project paths
are anchored there too, so interactive and scheduled runs agree.
`IMSG_ALLOW_INSECURE_FS=1` only downgrades chmod failures; it weakens privacy
and never permits symlinks or foreign ownership.

See [operations.md](operations.md) for maintenance/recovery and
[llm-safety.md](llm-safety.md) for the complete LLM trust contract.
