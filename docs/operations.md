# Operations and recovery

Use this runbook for the current implementation. `./setup.sh` installs the
`saidwhen-*` commands into the repository's virtual environment. The examples
give their path from the repository root, so run them there.

## Initial setup

Install by following the [README](../README.md#install), then work through
the [host checklist](host-setup.md) for permissions, power, and restarts.
Settings go in `.env`, started from `.env.example`;
[architecture](architecture.md#configuration-and-permissions) gives the order
in which settings are resolved.

To confirm an installation without printing message text:

```bash
.venv/bin/saidwhen-search --stats
```

## Google authorization

Google Contacts and Google Calendar each use their own least-privilege
token, created once with `saidwhen-google login`.
[Google Contacts and Calendar](google.md) has the setup, the login and
logout commands, and how to revoke access.

## Routine sync and maintenance

| Command | Effect |
| --- | --- |
| `.venv/bin/saidwhen-sync` | Incremental Messages sync, due contact refresh, local chunk repair, and optional embedding |
| `.venv/bin/saidwhen-sync --full` | Re-read the full eligible source; the retained purge cutoff still applies |
| `.venv/bin/saidwhen-sync --refresh-names` | Refresh Apple/authorized Google names and rebuild affected chunks |
| `.venv/bin/saidwhen-sync --rebuild-local-index` | Rebuild local chunks and reset semantic data without an API call; refuses with `ERROR [chunk_history_loss]` when chunks exist that no mirrored message can regenerate |
| `.venv/bin/saidwhen-sync --rebuild-fts` | Rebuild the LanceDB full-text index; may be combined with `--full`. A no-op when semantic indexing is off and no vector store exists |
| `.venv/bin/saidwhen-sync --reconcile-source` | Report mirror ROWIDs absent from the current `chat.db` |

Each sync also compares the local full-text index with the message text once a
day, and at once after the SQLite library changes (a Python upgrade): another
SQLite version can split a newly assigned character differently from the one
that indexed it, which fails the comparison without any data being lost.
Sync then rebuilds the index and logs `Local full-text index did not match
the messages; rebuilding it...`. Until that runs, `index_status` reports
`local_search_available: false`.

`index_status` makes the same comparison itself each time it is called, but
it does not wait for a running sync: while sync holds the write lock, it
reports the result of sync's own last comparison.

When semantic indexing is enabled, an ordinary sync or a name refresh that
changes chunks can call the embedding provider. `--rebuild-local-index` itself
does not call a provider, but a later sync will re-embed pending chunks.
Indexing is bounded by `IMSG_EMBED_MAX_REQUESTS_PER_RUN` and
`IMSG_EMBED_MAX_RUNTIME_SECONDS`; reaching either cap leaves the unprocessed
backlog pending for the next sync.

Each sync that embeds adds a small file to the vector table. Once 20 have
accumulated, sync merges them (`Compacting the semantic index` in the log),
which also brings the table's full-text index up to date. Searches are not
interrupted, and a failed merge only logs a warning and is tried again by a
later sync.

Only one sync/action process may hold the shared private lock. A scheduled
no-op caused by the lock exits cleanly; an explicitly requested maintenance
operation reports failure so automation does not mistake skipped work for
completion.

## Contact name refresh

MCP requests never contact Apple or Google. Names come from Apple Contacts
and, when authorized, Google Contacts. `saidwhen-sync --refresh-names` reads
them on request; an ordinary `saidwhen-sync` run reads them when any of these
holds:

| Trigger | Detail |
| --- | --- |
| Explicit | `--full` |
| No names yet | The mirror has no named contact at all; tried at most once an hour |
| Timer | `IMSG_CONTACT_REFRESH_HOURS` (default 24) since the last attempt |
| Apple address book changed | The files under `~/Library/Application Support/AddressBook/Sources` differ from the last refresh attempt. Sync compares the name, size, and modification time of each `AddressBook-v*.abcddb` and its non-empty `-wal` file; it does not open them for this check |
| New handle | A handle was first seen since the last refresh attempt |

The last two also start at most one refresh an hour; a change or a handle
that arrives inside the hour is picked up by the first run after it. With the
15-minute scheduler, a contact added in Apple Contacts, or the first message
from someone already in the address book, is therefore named within about an
hour. The log line `Refreshing contact names from Apple/Google providers...`
marks each refresh; `Apple address book changed since the last contact
refresh` or `New handle since the last contact refresh` precedes it when one
of those two triggers caused it.

What the address book looked like is recorded for every refresh attempt, not
only a successful one. An attempt that the providers could not serve, or one
the guard below rolled back, is therefore retried on the timer or at the next
address-book change, not on every run. The same holds while no contact has a
name yet: sync then tries at most once an hour. A refresh that fails with an
error records nothing and is retried by the next run.

A refresh sync starts on its own writes nothing when the providers, their
cards, and the mirror's handles all equal those of the last applied refresh
(the attempt is recorded as `unchanged`), so an address book that macOS only
touched costs a read. The timer's refresh, `--full`, and `--refresh-names`
always store their result, and so does any refresh once
`IMSG_CONTACT_REFRESH_HOURS` have passed since names were last stored.

Limits: a change made only in Google Contacts is not detected and waits for the
timer or `--refresh-names`. If the address-book files cannot be listed (no
Contacts or Full Disk Access for the scheduled Python, or names come from
Google only), sync silently keeps to the other triggers.

A number or email removed from a card loses its name at the next successful
refresh; a provider that cannot be read keeps the names it supplied last. The
rules for precedence, linked cards, nicknames, and shared numbers are in
[architecture](architecture.md#contact-names-and-identities).

### Mass-clear guard

Every changed name queues chunk rebuilds for its chats and, with semantic
indexing enabled, re-embedding. A scheduled refresh therefore refuses to
apply a result that would remove the name from more than 25 named contacts
and more than 10% of all named contacts, which is what a temporarily empty or
half-loaded address book looks like. It changes nothing, logs one line with
counts only

```text
Warning: contact refresh not applied: it would remove the name from N of M named contacts (limit L). Run .venv/bin/saidwhen-sync --refresh-names to apply it.
```

and records `{"status": "mass_clear_blocked", ...}` as the latest attempt,
which `index_status` reports as `contacts_refresh_attempt`. Later scheduled
refreshes are refused the same way while the cause remains. If the removal is
intended (for example after deleting an account from Contacts), check that
Contacts shows the expected cards, then run:

```bash
.venv/bin/saidwhen-sync --refresh-names
```

## Scheduler

```bash
./setup.sh --install-scheduler
./setup.sh --scheduler-status
./setup.sh --uninstall-scheduler

./setup.sh --install-action-scheduler
./setup.sh --action-scheduler-status
./setup.sh --uninstall-action-scheduler
```

The generated sync LaunchAgent has exactly one executable argument, runs at
load and every 900 seconds, and invokes only `saidwhen-sync`. It never
invokes `saidwhen-actions`. The optional action agent
(`./setup.sh --install-action-scheduler`) runs `saidwhen-actions --live`
hourly, never at load, logs to
`~/Library/Logs/saidwhen/saidwhen-actions.log`, and exits before scanning or
any provider call unless `IMSG_ACTIONS_ENABLED=1`. Only a disabled flag is a
clean skip (exit 0); a runner that cannot load the configuration logs "Could
not load the action configuration (exit N); not scanning." and exits 1 so
launchd records the failure.

`--scheduler-status` proves only that launchd loaded the job. Operational
success requires both a zero last-exit status and a recent successful sync
marker (`Sync complete.`) in `~/Library/Logs/saidwhen/saidwhen-sync.log`.
Each run also logs `Chunks: N written, M removed`, counting only rows that
actually changed, so a routine run with a few new messages writes a few
chunks. With semantic indexing off but an earlier vector store still on disk,
`Semantic index maintenance deferred until semantic indexing is enabled` is
expected: replaced chunk IDs are queued and their vectors are deleted before
semantic search reopens. Inspect only status/error metadata unless
private-content logging was deliberately enabled. The log and its rotation
are owner-only; setup refuses unsafe symlink, type, and ownership conditions.

A LaunchAgent does not inherit the terminal's privacy permissions, so a
successful terminal sync does not prove that the scheduled one works. See
[Host setup](host-setup.md#full-disk-access-for-the-scheduled-sync).

## Source reconciliation

The mirror remains archival unless deletion is explicitly requested:

```bash
.venv/bin/saidwhen-sync --reconcile-source
.venv/bin/saidwhen-sync --reconcile-source --apply-source-deletions
```

If either `IMSG_MAX_SOURCE_DELETE_COUNT` (default 500) or
`IMSG_MAX_SOURCE_DELETE_FRACTION` (default 0.10) is exceeded, the second command
refuses to delete until `--allow-mass-delete` is also supplied. These commands
never delete from `chat.db`. Applied deletions rebuild only the affected chats'
chunks: unchanged chunks keep their embeddings, and only rewritten chunks are
re-embedded (uploaded) on the next sync when semantic indexing is enabled.

Normal incremental sync does not immediately restore deleted mirror rows whose
source ROWIDs are behind the watermark. A later `--full` can restore any row
that still exists or reappears in Messages because reconciliation does not
create permanent per-row tombstones.

## Retention purge

```bash
.venv/bin/saidwhen-sync --purge-before YYYY-MM-DD
```

The cutoff is the earliest real local instant on that date. A date skipped
entirely by a timezone transition is rejected. Purge:

- removes older mirror messages/chunks, the quotes of those messages in later
  reactions, and private action payload text;
- compacts SQLite and LanceDB as available;
- records a forward-only cutoff that survives `--full`;
- retains hashes, extraction snapshots, statuses, and external IDs required
  for idempotency/review;
- converts unresolved affected external outcomes into manual-review state;
- never changes the Messages source.

If a purge fails after its deletions are committed, semantic search stays
blocked. Rerun the same command: it deletes the remaining vectors and compacts
both stores.

This is application retention, not forensic secure erasure. Backups, APFS
snapshots, synced Calendar/Reminders content, and device remnants are outside
its scope.

## Backup and restore

Before destructive maintenance:

1. stop the scheduler and other project processes;
2. copy the entire configured `IMSG_DATA_DIR` into an owner-only encrypted backup;
3. restore it only as a whole, never by mixing SQLite, JSON state, and LanceDB
   generations.

`IMSG_DATA_DIR` does not contain the entire deployment. Back up `.env`,
`IMSG_GOOGLE_AUTH_DIR`, LaunchAgent configuration, and any required logs
separately with appropriate encryption, or plan to reauthorize and reinstall.
Do not put OAuth credentials or dotenv secrets inside the mirror backup.

Setup asks macOS backup tooling to exclude the configured `IMSG_DATA_DIR`
(default `~/Library/Application Support/saidwhen`), so it needs its own
backup policy.

## Action scanner operations

[Action scanner](actions.md) explains what these commands send and write.
Extraction runs only with `IMSG_ACTIONS_ENABLED=1` in `.env`; without it the
scanner exits with status 2 before reading messages or calling the provider.
Keep that setting in `.env`: it is meant as a standing decision, and `--live`
is the per-run switch.

**Scan.** A first scan considers the last 24 hours. Dry runs and `--lookback`
scans do not advance watermarks. Repeating a dry run resends every message
that no live run has stored an answer for, and may cost money. Each live run
first retries items that an earlier one could not write
([details](actions.md#writes-that-wait)).

```bash
.venv/bin/saidwhen-actions --lookback 2 --dry-run   # preview the last 2 hours
.venv/bin/saidwhen-actions --live                   # write to Calendar and Reminders
```

**Catch up.** `index_status` reports the scanner's backlog as
`action_scan_pending_messages` and `action_scan_lag_seconds`. An hourly run
reads up to `IMSG_ACTION_MAX_COMPLETION_REQUESTS_PER_RUN` messages (default
20), so a backlog clears by itself. To clear it sooner, start the installed
job again each time it finishes:

```bash
launchctl kickstart "gui/$(id -u)/local.saidwhen-actions"
```

The scanner does not run while nobody is logged in, so log in soon after a
restart ([details](host-setup.md#5-restarts-filevault-and-automatic-login)).

**Backfill one event description.** A dry run still reads the event and
calls the model; a live run replaces the whole description
([details](actions.md#backfilling-event-descriptions)).

```bash
.venv/bin/saidwhen-actions --backfill EVENT_ID --dry-run
.venv/bin/saidwhen-actions --backfill EVENT_ID --live
```

**Review.** Lists what the scanner would not decide by itself: uncertain
Reminder outcomes, writes that waited too long or are not confirmed yet,
edited source messages, parked plan changes, possible duplicates, and messages
the model gave no usable answer for
([details](actions.md#reviewing-uncertain-items)). Each row shows its
reason, for example "plan changes disabled", "ambiguous cancellation",
"target event was edited by the user", or "possible duplicate of KEY: …",
where KEY starts the candidate key of the earlier action it resembles.

```bash
.venv/bin/saidwhen-actions --review-actions
.venv/bin/saidwhen-actions --review-actions --review-limit 25 --review-offset 25
.venv/bin/saidwhen-actions \
  --resolve-action CANDIDATE_KEY --resolution created
.venv/bin/saidwhen-actions \
  --resolve-action CANDIDATE_KEY --resolution dismissed
```

Check the target app yourself before resolving. Archive content is untrusted
and cannot authorize a resolution.

- **Uncertain write or edited source.** Resolve `created` once the item
  exists in Calendar or Reminders (add it by hand if it should exist and
  does not), or `dismissed` if no item should be kept. A reminder listed
  with the reason `the write failed and Reminders has no such reminder` was
  checked and is not there.
- **Waited too long, or its date passed.** The reason ends with `it was never
  written` or `an earlier attempt may have written it`. Add the item by hand
  if it still matters, then resolve it.
- **Possible duplicate.** It was not written. If it is the same plan as the
  earlier action, resolve it `dismissed`. If it is a separate item, add it to
  Calendar or Reminders yourself, then resolve it `created`. Clear
  restatements never reach this list: they are stored as `dismissed` with
  the reason `duplicate of KEY`.
- **`unextracted`.** Nothing was written. Read the message, create the item
  by hand if it matters, then resolve the row.

## Stable failures

`ERROR [source_unavailable]`
: The Messages database (`chat.db`) could not be read. Run `./setup.sh`, then
  grant Full Disk Access to the terminal, or to the scheduled Python as
  described under [Scheduler](#scheduler). If `IMSG_CHAT_DB` is set, check
  that it names the database.

`ERROR [source_identity_conflict]`
: An existing source ROWID has a different GUID, or a GUID reappeared under a
  new ROWID (Messages re-downloaded or restored). Stop scheduler/MCP/action
  processes, copy the whole `IMSG_DATA_DIR` to an owner-only encrypted backup,
  and review whether Messages was restored or replaced. Do not run `--full` on
  top of the existing mirror or move only one mirror file. If `IMSG_CHAT_DB`
  pointed at the wrong file, restore the right path and rerun sync. If Apple
  Messages genuinely rebuilt `chat.db` from iCloud and you want a clean mirror
  of the new database while keeping the old archive backup offline, move the
  entire `IMSG_DATA_DIR` directory aside as a unit (for example to an encrypted
  archive folder outside `IMSG_DATA_DIR`), run `./setup.sh` to recreate an
  empty owner-only `IMSG_DATA_DIR`, and run `.venv/bin/saidwhen-sync`, then
  restart the scheduler and MCP host.

`ERROR [chunk_history_loss]`
: `--rebuild-local-index` found indexed chunks with no mirrored messages left
  in their time span. They cannot be regenerated (Messages may keep only
  recent history in `chat.db`), so nothing was changed. Find out why that
  history is no longer mirrored and back up `IMSG_DATA_DIR` first; rerun with
  `--allow-chunk-history-loss` only if that history should be discarded.
  Other rebuild paths (sync, `--full`, `--refresh-names`, source
  reconciliation, purge) keep such chunks automatically.

`semantic index maintenance is in progress`
: Retry shortly or use local search. Persistent health errors require
  `--rebuild-local-index` followed by an explicitly consented sync if
  re-embedding is enabled.

`semantic/vector/hybrid search failed`
: A search mode the caller named never falls back to another one. Retry with
  local mode, then verify the embedding key, semantic fingerprint/health, and
  LanceDB index before using that mode again. Only a search that names no
  mode falls back to local search, and only on its first page; see
  [Modes](search.md#modes).

`needs_review`
: An external write may have happened or an already-delivered trigger changed.
  Verify Calendar/Reminders, then use the
  [review commands](#action-scanner-operations). A row with action type
  `unextracted` is different: the model gave no usable answer for that
  message three times in a row on live runs without `--lookback`, nothing was
  written, and the scanner moved on. A reason that ends with `it was never
  written` is also certain: no write was attempted.

See [verification.md](verification.md) for non-mutating diagnostics and
explicitly authorized reversible integration checks.

## Troubleshooting

- **Contact names are missing for numbers saved without a country code.** An
  address-book number is matched to its iMessage handle (such as
  `+447700900123`) by reading it the way it is dialled in
  `IMSG_DEFAULT_REGION`, which defaults to `US`. Outside the US and Canada,
  set your country's two-letter code in `.env` (`IMSG_DEFAULT_REGION=GB`
  reads `07700 900123` as `+447700900123`; the United Kingdom is `GB`, not
  `UK`), then run `.venv/bin/saidwhen-sync --refresh-names`. A number saved
  with its country code (`+44 7700 900123`, `0044 7700 900123`,
  `011 44 7700 900123`) matches in every region, and a trunk zero
  (`+44 (0)7700 900123`) or an extension (`x89`) is ignored. A contact in a
  third country still needs the country code. The same setting reads a phone
  number typed as a `contact` argument. Numbers are read offline from data
  bundled with the `phonenumbers` package.

- **`No contacts found` after sync.** Sync produced rows, but `list_contacts`
  returned empty. First check
  `.venv/bin/saidwhen-search --contacts --limit 100`. If handles exist but
  names are unresolved, run `.venv/bin/saidwhen-sync --refresh-names`
  interactively and approve Contacts access; for Google, authorize Contacts
  and inspect the sanitized refresh warning. If no handles exist, verify
  Messages access and source sync first.

- **Semantic, vector, or hybrid search is unavailable.** Check
  `.venv/bin/saidwhen-search --stats` and run a normal sync. If only the
  LanceDB text index is missing, recreate it; later syncs keep it in place
  and recreate it if it is absent.

  ```bash
  .venv/bin/saidwhen-sync --rebuild-fts
  ```

- **The MCP host cannot see the server.** Check the host's MCP status or
  logs. The most common errors are a command that cannot be found (a wrong
  absolute path to `.venv/bin/saidwhen-mcp`) and import errors (run the check
  below). The commands record the checkout's absolute path, so rerun
  `./setup.sh` after moving or renaming the checkout, or when
  `.venv/bin/saidwhen-mcp` is missing.

- **Checking that the server imports and registers its tools.** No MCP host
  is needed:

  ```bash
  .venv/bin/python -c "
  import asyncio
  from saidwhen.mcp_server import mcp
  tools = asyncio.run(mcp.list_tools())
  print('Tools:', sorted(t.name for t in tools))
  "
  ```

  Expect the eight tools listed in the [search reference](search.md#tools).

  That import check does not prove the mirror or the scheduler works. These
  privacy-safe runtime checks report metadata, not message bodies:

  ```bash
  .venv/bin/saidwhen-search --stats
  ./setup.sh --scheduler-status
  ```
