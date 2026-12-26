# Changelog

All notable changes are documented here. The project follows
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- **Dependencies.** Updated direct and development pins to their latest stable
  releases (`openai` 3.76.1, `mcp` 2.4.1, `httpx2` 2.18.2, and explicit
  `setuptools` 84.2.1 in `requirements-dev.txt`).
- **Coverage and CI gates.** Raised the branch-coverage gate in
  `pyproject.toml` to 85%, parameterized `mypy --python-version` across the
  Python 3.11–3.15 CI matrix, added CLI/dependency checks to the macOS CI job,
  and scoped workflow permissions and concurrency groups.

### Fixed

- **Mirror, sync, and retention.** Rebuilt the SQLite FTS5 shadow segments
  before `VACUUM` during `--purge-before` so purged terms do not linger in old
  b-tree blobs; scrubbed or updated tapback reaction quotes during source
  reconciliation, cross-chat purges, and parent edits; preserved supplementary
  Unicode planes when scavenging `attributedBody`; bounded `typedstream`
  header scanning; supported `bp:` reaction GUID prefixes and `3006` custom
  emoji reaction removals; recognized macOS `/usr/share/zoneinfo.default`
  symlinks; and pre-validated `.env` entries for embedded NULs and lone
  surrogates.
- **Search and MCP boundary.** Added `with_position=True` to LanceDB FTS
  indexes (with a legacy-index fallback for quoted hybrid phrase queries);
  hardened FTS5 `NOT` query fail-closed checks (`NEAR/...`, `+`, trailing
  `NOT`), relative-date grammar validation, former-member group chat filters,
  and national trunk-zero phone matching in `list_contacts`; prevented
  `_clamp_response` from returning an empty page that skips an oversized row;
  avoided mid-HTML-entity cuts; suppressed `0` sentinel timestamps/reaction
  codes in `get_conversation`; escaped Unicode line separators on
  `contacts://all` and prompt summaries; returned clean `-32602` prompt
  validation errors; and closed mirror SQLite connections across worker
  threads on server shutdown.
- **Actions, integrations, and setup scripts.** Enforced `IMSG_ACTIONS_ENABLED`
  and one-time disclosure on direct plan-change tie-breaks; anchored Reminders
  AppleScript dates at noon to avoid midnight-DST shifts; prevented `23:59`
  and `reschedule` time-slot end-time rejection/duration clobbering; prevented
  post-reap `killpg` races in `bounded_subprocess`; stripped URLs before
  reference-code matching and retained CJK title tokens in duplicate
  detection; allowed scheduled `saidwhen-actions-runner.sh` runs to coalesce
  cleanly on lock contention; and hardened `setup.sh` so an existing `.env` is
  set to `0600` before `config.DATA_DIR` is resolved.

## [0.2.1] - 2026-12-22

To upgrade, run `git pull && ./setup.sh`, then restart the MCP host. The archive
format is the same as in 0.2.0.

### Changed

- **Dependencies.** All pinned packages are on their newest releases, among
  them PyArrow 27, the MCP SDK 2.4, and the OpenAI SDK 3.74. Tool schemas no
  longer carry generated titles, and an argument error no longer repeats the
  caller's input.

## [0.2.0] - 2026-12-22

### Upgrading from 0.1.0

Run `git pull && ./setup.sh`. The first sync then upgrades the archive to
schema v24, and version 0.1.0 can no longer open it. After that sync, restart
the app that runs the MCP server; until then its tools can fail.

### Changed

- **Agent skill layout.** The bundled skill moved from `skills/saidwhen/`
  to `skills/apple/saidwhen/`. Hosts that derive skill categories from the
  folder path (Hermes `skills.external_dirs`) now list it under `apple`
  instead of uncategorized; hosts that scan roots recursively (OpenClaw
  `skills.load.extraDirs`) still find it as `saidwhen` from its frontmatter.
- **Message range with an undated message.** `conversation_stats` and
  `index_status` no longer report a missing first or oldest message when the
  mirror holds a message whose source date is absent; that message is
  reported at the Unix epoch, as it already was in `resolve_contact` and in
  each result row.
- **Action context.** Each extraction request now also includes up to five
  messages after the new one, your own replies included, so a reply that
  declines or moves a plan is seen.
- **Writes that wait.** An item that could not be written waits in the local
  ledger, and later live runs retry it without sending the message to the
  model again. After 7 days, or once its date has passed, it goes to
  `--review-actions` instead of being written.
- **Late scans.** A newly found item whose date has already passed goes to
  `--review-actions` instead of being written. A scanner catching up after a
  break used to add events and reminders for days that were over.
- **Scanner backlog in `index_status`.** `action_scan_pending_messages` and
  `action_scan_lag_seconds` show how far the action scanner is behind, and more
  than a day behind makes `healthy` false. Before, a scanner that was stuck for
  days still looked healthy.
- **Plan changes.** A new day alone keeps the event's current time and
  length. A change that names a different plan than the one on record goes to
  review.
- **`--backfill`.** It uses the exact message an event was made from, group
  chats included, and refuses an event that was deleted in Calendar.
- **`--review-actions`.** It also lists Calendar writes that are not
  confirmed yet.
- **Unsent messages.** An edit that leaves a message with neither body nor
  attachment is how Messages can record an unsend. The archive now shows
  `[unsent]` for it, as it does for other unsent messages, and a reaction no
  longer quotes a message that was unsent or purged.
- **Replaced Messages database.** Every sync first compares the GUIDs of a
  sample of messages it already holds and stops with
  `source_identity_conflict` before it writes anything if they differ. A
  replacement database with fewer messages went unnoticed before.
- **Unknown tool arguments.** An MCP tool refuses an argument it does not
  declare with `invalid_argument` and names the valid ones, instead of
  ignoring it and answering a wider question.
- **Reactions in search.** Local search lists tapback reactions after every
  message and marks them `is_reaction`.
- **Dependencies.** The OpenAI, Google and httpx2 clients moved to their current
  releases.

### Fixed

- **Setup.** `./setup.sh` failed on a fresh checkout because it imported
  `config` instead of `saidwhen.config` when it resolved the data folder. It
  also created an empty `lancedb/` folder, which made later commands treat a
  mirror without a semantic index as one with a store; setup no longer
  creates the folder, and an empty one counts as no store.
- **`get_conversation` size cap.** A page that had to drop messages to fit
  the response cap could exceed the cap once its `next_cursor` was written.
  The cursor is now accounted for before the page is cut.
- **Action context.** Tapbacks and unsent messages no longer reach the model
  as context, appear in a conversation excerpt, or count as backfill
  messages.
- **Unrepresentable timestamps.** A stored date that Python cannot represent
  no longer fails a search, a conversation page, `conversation_stats`, or an
  action excerpt; it renders as `invalid date` and is left out of the
  active-day count.
- **Plan-change bookkeeping.** A failed ledger update while finishing a plan
  change is rolled back before the action is parked for review, an update
  that matches no ledger row is treated as a failure, and a candidate
  recorded under a legacy alias is matched.
- **Dates on a daylight-saving day.** Every date-only spelling that the
  search filters and the action backfill accept now starts at the earliest
  real instant of that local day, including a day whose midnight does not
  exist or occurs twice.
- **`index_status` during an index fault.** The local full-text index is
  reported healthy from the last recorded check only while another process
  holds the write lock; any other failure to verify it reports the index as
  unverified.
- **Long chat lists.** Queries that bind one value per chat or contact
  identity pass a long list as a single JSON parameter, so they no longer
  depend on the SQLite build's bound-variable limit.
- **Google response size.** The Google client refuses a response whose
  declared length exceeds the limit, stops reading one byte past the limit,
  and refuses a compressed body before inflating it, instead of checking the
  size after the whole body was in memory.
- **Local index rebuild.** `saidwhen-sync --rebuild-local-index` rebuilds
  the full-text index inside the same transaction as the chunk rebuild, so a
  failure leaves the previous index in place.
- **Hybrid search.** The vector half of a hybrid search ranks by cosine
  distance, like semantic mode, and a date window is applied before a page
  is cut, so filtered rows no longer shorten or shift pages.
- **`saidwhen-search`.** `--limit` is clamped to the documented 1-100 range
  instead of passing a larger value through. An unexpected error ends the
  command with a fixed message and no traceback, and its database and client
  connections are closed on every exit.
- **Empty conversation page.** `get_conversation` for a contact with no
  chats returns the same `order` and `scope` fields as any other page.
- **Interrupted writes.** The action-ledger and contact-refresh transactions
  roll back on every exit, including an interrupt, not only on a database
  error.
- **Archived history.** Deleting, moving, or redating one old message could
  drop later chunks of the same chat that nothing can regenerate. Only the
  chunks that hold the message are now removed, in the same transaction. A
  partial rebuild can no longer drop older messages when the chunks of a chat
  are not numbered in time order.
- **Interrupted sync.** An error during a sync phase no longer commits half of
  that phase together with the recorded error.
- **Purge.** Rerunning a purge that failed part way now finishes it, including
  the vectors of purged text and the block on semantic search.
- **Late messages.** A recent message whose text or chat Messages fills in
  after sync has read past it is now picked up by the periodic sweep.
- **Clock set wrong.** A time recorded in the future no longer holds back
  edits, the periodic sweep, or contact refreshes until that time has passed.
- **Message text.** A body that mentions a class name such as
  `NSMutableString` is decoded in full, attachment placeholder characters no
  longer appear in message text, and one body with invalid UTF-8 no longer
  stops every sync.
- **Reaction names.** Your own reactions in a direct chat name you instead of
  the other person. Migration v24 repairs the ones already stored and removes
  their quotes of unsent messages. After the first sync with this version,
  restart any running MCP host: older code cannot open the migrated archive.
- **Renamed contacts.** A new name also reaches the chats of a group that the
  person has left.
- **Contact refresh.** A cut-off or garbled Google reply no longer stops a
  sync before it builds search chunks; Google contacts are skipped for that
  run.
- **One bad message in the action scanner.** A message the model cannot answer
  (cut off, refused, empty, or malformed), or an item that cannot be written
  or read, no longer blocks the ones after it.
- **Similar actions.** Different items with similar titles ("Call Al", "Call
  Bo") are no longer dropped as repeats, and two reminders from one message
  are no longer mistaken for each other after a failed write.
- **Action times.** Reminder due times are right when `IMSG_TIMEZONE` differs
  from the Mac's timezone, relative dates count from the day the message was
  sent, and an end time next to a coarse time such as "evening" no longer
  invalidates the answer.
- **Action commands.** An empty `--backfill` or `--resolve-action` value is an
  error and no longer starts a scan, and a plan change that is replayed on a
  later day no longer adds a second note.
- **Cut-off provider replies.** A cut-off or non-JSON reply from OpenAI or
  Google Calendar no longer ends a scan or a backfill with a crash.
- **Search fallback.** With `semantic` or `hybrid` as the default mode, a
  malformed API key or an unreadable certificate file falls back to local
  search instead of returning `search_failed`.
- **Scheduler reinstall.** Installing over a running job waits for it to stop
  and retries, instead of leaving the job unloaded.
- **Helper processes.** A timeout or output limit stops every process a helper
  started, not only the helper.
- **`saidwhen-google`.** An unusable auth directory gives a short error instead
  of a traceback with a local path.
- **Configuration.** A relative `IMSG_CHAT_DB` is resolved from the project
  directory. An unknown `~user` path stops with a one-line error, and an
  invalid name in `.env` is skipped with a warning.
- **Shell scripts.** Setup and the scheduler scripts work when `CDPATH` is
  exported.
- **Documentation.** The host guide says that an unsafe `.env` is ignored with
  a warning, and `.env.example` marks the values that are examples.
- **Punctuation in a local search.** A query such as `Luigi's dinner` still
  requires every word before it widens to any of them, and no retry returns
  what `NOT` excluded. `query_strategy` has the new value `all_terms`.
- **Semantic search after a smaller chunk size.** Lowering
  `IMSG_CHUNK_MAX_CHARS` no longer makes stored chunks invalid.
- **Paging.** A page with one shortened result no longer promises a next page
  that does not exist, and no tool offers an offset it would refuse.
- **Disclosure after a failure.** A search that fails after the query text was
  sent for embedding says so with `external_api_used: true`.
- **Server older than the archive.** The tools return `mirror_schema_too_new`
  and ask for a restart of the MCP host, instead of a generic failure.
- **Untrusted labels.** Group names and attachment types can no longer imitate
  the `<MESSAGE>` fence, and the tool descriptions say that names are
  untrusted and that text arrives escaped.
- **`saidwhen-search` output.** `--conversation` names who sent each message,
  and a note says when local results replace the configured mode.

## [0.1.0] - 2026-12-06

Initial public release.

### Added

- **Commands.** The code is one Python package, `src/saidwhen/`, that
  `setup.sh` installs in place. It puts the `saidwhen-sync`,
  `saidwhen-search`, `saidwhen-mcp`, `saidwhen-actions`, and
  `saidwhen-google` commands in `.venv/bin`.
- **Sync.** `saidwhen-sync` mirrors the macOS Messages database into a local
  SQLite archive, reading `chat.db` read-only. The mirror is an archive by
  default: source deletions are applied only with
  `--apply-source-deletions`, and a mass deletion additionally requires
  `--allow-mass-delete`.
- **Search.** `saidwhen-search` provides local full-text search with no API
  key and no network calls, plus opt-in semantic and hybrid search over
  LanceDB embeddings (`IMSG_ENABLE_SEMANTIC_INDEX=1`). Searches are local
  unless the caller asks otherwise or the owner sets
  `IMSG_DEFAULT_SEARCH_MODE`. Sync rebuilds the local index by itself when a
  SQLite upgrade leaves it out of step with the messages, and merges the
  vector table's small files as they accumulate.
- **MCP server.** `saidwhen-mcp` is a stdio server with eight tools:
  `search_messages`, `get_conversation`, `list_conversations`,
  `list_contacts`, `resolve_contact`, `conversation_stats`, `find_unreplied`,
  and `index_status`. Message bodies are fenced as untrusted data, results
  page with stable cursors, and both result counts and response size are
  capped.
- **Agent skill.** `skills/saidwhen/SKILL.md` tells an agent when
  to use the archive and which tool fits which question.
- **Contact names.** Handles resolve to names from Apple Contacts and,
  after an explicit login, Google Contacts, refreshed daily and within about
  an hour of an address-book change or a new handle. One person's cards are
  linked across accounts, nicknames are searchable, a number that only two or
  three differently named cards share is labelled with their names, and a
  number removed from its card returns to the raw number. Numbers saved
  without a country code are read in `IMSG_DEFAULT_REGION` (default `US`).
  Names are matched ignoring case, accents, apostrophe style, and
  punctuation, strongest kind of match first, and `resolve_contact` lists
  ambiguous candidates most recently messaged first.
- **Action scanner (opt-in).** `saidwhen-actions` extracts calendar events
  and reminders from conversations with an OpenAI model and writes them to
  Google Calendar and Apple Reminders. It is dry-run by default; writes
  require both `IMSG_ACTIONS_ENABLED=1` and `--live`. Model output is
  validated locally, repeated mentions of one plan are recognized as
  duplicates, Reminder titles carry the order or ticket code their message
  names, an uncertain Reminder write is checked against Reminders before it
  is retried or left for review, reschedules and cancellations update the original event, and
  anything ambiguous is parked for `--review-actions`.
- **Scheduling.** `setup.sh` installs optional LaunchAgents for a 15-minute
  sync and an hourly action scan, with private rotating logs in a
  configurable directory (`IMSG_LOG_DIR`).
- **Privacy defaults.** Nothing is uploaded unless an opt-in feature is
  enabled; the data directory, databases, tokens, and logs are owner-only;
  every helper executable runs with a timeout, an output ceiling, and a
  minimal environment.

[Unreleased]: https://github.com/NearlCrews/saidwhen-mcp/compare/v0.2.1...main
[0.2.1]: https://github.com/NearlCrews/saidwhen-mcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/NearlCrews/saidwhen-mcp/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/NearlCrews/saidwhen-mcp/releases/tag/v0.1.0
