# SaidWhen

[![CI](https://github.com/NearlCrews/saidwhen-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/NearlCrews/saidwhen-mcp/actions/workflows/ci.yml)
[![CodeQL](https://github.com/NearlCrews/saidwhen-mcp/actions/workflows/codeql.yml/badge.svg)](https://github.com/NearlCrews/saidwhen-mcp/actions/workflows/codeql.yml)

SaidWhen answers "who said what, and when?" from your own iMessage history.
It keeps a private, searchable copy of your Messages archive on your Mac and
hands it to the AI agent you already use, through the
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP).

It is meant to run unattended on an always-on Mac that is signed in to
Messages, typically a dedicated Mac mini. [Host setup](docs/host-setup.md)
covers the permissions, power, and restart settings that keep it reliable.

## Why not just search on the iPhone?

Search in the Messages app shows you where a word or a photo appears, and on
recent iPhones it understands plain-language queries. That is often enough.
SaidWhen is for the questions around it:

- **An answer, not a list of hits.** Your agent searches, reads the
  surrounding conversation, and replies with who said it and when. It can then
  use the answer with its other tools, for example to put the date on your
  calendar.
- **Exact filters.** One person, with all of their numbers and email addresses
  treated as one; a date range, exact or relative ("last month"); one-on-one
  or group chats.
- **Meaning, not only words** (opt-in). Ask about "dinner plans" and find
  "want to grab food Thursday?".
- **Questions search cannot answer.** How many messages you exchanged with
  someone and when you last talked, which chats are waiting on your reply,
  what has been active lately.
- **An archive that outlives Messages.** Messages can be set to delete after
  30 days or a year, and a deleted conversation is gone from its search.
  SaidWhen keeps what it has mirrored until you remove it.
- **Yours to inspect.** A plain SQLite database on your own Mac.

The trade-offs: it needs a Mac that stays on and signed in to Messages, it
knows only what that Mac has received, and it searches text, not what is in a
photo.

## Example questions

Three kinds of question it handles, from simple to involved. Every name and
detail here is invented.

**1. A fact you half remember.**

> **You:** What time is the dentist appointment?
>
> **Agent:** Alice texted on Monday: "Dentist is Thursday at 2:30, bring the
> forms."

One keyword search (`search_messages`), no network.

**2. One person, one stretch of time.**

> **You:** Did Bram say when his flight gets in? It was sometime last month.
>
> **Agent:** Yes. On the 14th Bram wrote: "Just booked. I land Friday around
> 6." Nothing later changes it.

The agent confirms who "Bram" is (`resolve_contact`), then searches only his
messages from last month (`search_messages` with `contact`, `after`, and
`before`).

**3. Something you can only describe.**

> **You:** I told someone to try a show a couple of months back. Who was it,
> which show, and did they ever watch it?
>
> **Agent:** In March you told Sam: "Start the lighthouse one tonight. Trust
> me." A week later Sam replied: "Four episodes in. Fine, you win." You have
> exchanged 212 messages with Sam this year; the last was yesterday.

Nobody wrote "recommend", so this needs meaning-based search (opt-in). The
agent finds the message, reads the conversation after it
(`get_conversation`), and adds the totals (`conversation_stats`).

## What leaves your Mac

The archive lives under `IMSG_DATA_DIR` (default
`~/Library/Application Support/saidwhen`, mode 0700), outside the checkout,
so deleting the checkout never removes it. Nothing is uploaded unless you
turn on one of the opt-in features.

| Feature | Default | What leaves the Mac |
| --- | --- | --- |
| Sync, local full-text search, MCP tools | On | Nothing. Your MCP host's own model still sees the tool results it requests. |
| Contact-name refresh | On at sync | Nothing from the archive. Apple Contacts is read locally; Google Contacts is downloaded only after you authorize it. |
| Semantic indexing and search | Off | Message chunks and search queries go to the configured embedding API. |
| Action scanner | Off | Message text goes to OpenAI, even in a dry run. With `--live`, event and reminder details go to Google Calendar and Apple Reminders. |

## Install

You need:

- a Mac signed in to Messages, ideally one that stays on;
- Git and Python 3.11–3.15 (`brew install python@3.15` if needed).

Nothing else needs installing: `setup.sh` downloads the Python packages, and
the rest is part of macOS. The project runs from its checkout: it is
installed in place, not published to a package index.

1. **Clone and set up.** This creates `.venv`, installs the dependencies and
   the `saidwhen-*` commands into `.venv/bin`, and copies `.env.example` to
   `.env` (mode 0600).

   ```bash
   git clone https://github.com/NearlCrews/saidwhen-mcp.git
   cd saidwhen-mcp
   ./setup.sh
   ```

2. **Allow access to Messages.** macOS protects the Messages database. Open
   System Settings → Privacy & Security → Full Disk Access, enable your
   terminal app, then quit and reopen it. Do not disable System Integrity
   Protection or change permissions on Apple's files.

3. **Build the archive.** The first run also loads names from the Mac's
   Contacts app.

   ```bash
   .venv/bin/saidwhen-sync
   ```

4. **Try a search.** No API key is needed.

   ```bash
   .venv/bin/saidwhen-search "dinner"
   ```

   Terminal output hides message bodies unless you set
   `IMSG_SHOW_MESSAGE_CONTENT=1` in `.env`.

Settings live in `.env`. Outside the US and Canada, set
`IMSG_DEFAULT_REGION` there (for example `GB`) so numbers saved without a
country code match their contact.

## Connect your agent

The server speaks MCP over stdio. Most hosts accept an entry like this, and
`./setup.sh` prints it with your paths filled in:

```json
{
  "mcpServers": {
    "saidwhen": {
      "command": "/ABSOLUTE/PATH/TO/saidwhen-mcp/.venv/bin/saidwhen-mcp",
      "env": {"IMSG_ENABLE_SEMANTIC_INDEX": "0"}
    }
  }
}
```

The server only reads the archive, so it needs no Messages access and no
particular working directory. Pinning `IMSG_ENABLE_SEMANTIC_INDEX=0` keeps a
value in the host's environment from turning on provider-using search; set
it to `1` only if you enabled semantic indexing for sync as well.

Some hosts do not show a server's instructions to the model, or prefix tool
names with the server name (`saidwhen__<tool>`). For those, load the bundled
skill, [`skills/apple/saidwhen/SKILL.md`](skills/apple/saidwhen/SKILL.md),
which tells the agent which tool fits which question. The `apple/` folder is
a category: hosts that derive categories from the path (Hermes
`skills.external_dirs`) list the skill under `apple`, while hosts that scan
roots recursively (OpenClaw) still find it by its frontmatter name.

[OpenClaw](https://openclaw.ai/) is one host that needs both steps:

```bash
openclaw mcp add saidwhen \
  --command /ABSOLUTE/PATH/TO/saidwhen-mcp/.venv/bin/saidwhen-mcp \
  --env IMSG_ENABLE_SEMANTIC_INDEX=0 \
  --env PYTHONUNBUFFERED=1 \
  --include 'search_messages,get_conversation,list_contacts,resolve_contact,conversation_stats,index_status,list_conversations,find_unreplied'
openclaw mcp doctor saidwhen --probe

openclaw config set skills.load.extraDirs \
  '["/ABSOLUTE/PATH/TO/saidwhen-mcp/skills"]' --strict-json
openclaw skills info saidwhen
```

`config set` replaces the whole array, so include any skill directories you
already use. If an agent has a skill allowlist, add `saidwhen` to it.

## Keep it up to date

Install the scheduler so the archive syncs every 15 minutes:

```bash
./setup.sh --install-scheduler
./setup.sh --scheduler-status
./setup.sh --uninstall-scheduler   # moves the plist to Trash
```

Check `~/Library/Logs/saidwhen/saidwhen-sync.log` after the first run: a
successful run ends with `Sync complete.` If it does not, see
[Troubleshooting](#troubleshooting).

Each run also picks up new contact names when your address book changes.
[Operations](docs/operations.md) covers the scheduler, name refresh,
retention, backups, and recovery.

## Tools

| Tool | When to use |
| --- | --- |
| `search_messages` | Find messages about a topic, word, or phrase; optional contact and date filters. |
| `get_conversation` | Read the messages with one person, newest first; also the context around a search hit. |
| `resolve_contact` | Identify who a name, nickname, phone number, or email refers to. |
| `list_contacts` | Browse or filter contacts page by page. |
| `conversation_stats` | Message counts and first/last timestamps with one person, without message bodies. |
| `list_conversations` | List recently active chats. |
| `find_unreplied` | Find one-on-one chats awaiting your reply. |
| `index_status` | Report whether the archive is current and which search modes work. |

Dates can be exact (`2026-03-01`) or relative (`last week`, `past 3 months`).
[Search reference](docs/search.md) has the details: how names are matched,
the date grammar, search modes, and result fields.

## Optional features

### Semantic search (opt-in)

Meaning-based search needs an embedding of every conversation chunk, which
means sending message text to OpenAI. To turn it on, set `OPENAI_API_KEY` and
`IMSG_ENABLE_SEMANTIC_INDEX=1` in `.env`, then run `.venv/bin/saidwhen-sync`
in a terminal for the first upload. Each run embeds a bounded batch, so a
large archive takes several runs and costs money. If your MCP host entry sets
`IMSG_ENABLE_SEMANTIC_INDEX=0`, as the one `./setup.sh` prints does, change it
to `1` there too: the host's value wins over `.env`.

Searches stay local unless the caller asks for `semantic` or `hybrid`. To
make one of those the default, also set `IMSG_DEFAULT_SEARCH_MODE=hybrid`:
every search that names no mode then sends its query text to the embedding
API, and its first page falls back to local search when semantic search
cannot answer. A key alone never enables any of this.
[Search modes](docs/search.md#modes) has the details.

On an Intel Mac the pinned LanceDB has no prebuilt package, so only local
search is available unless you build LanceDB yourself.

### Google Contacts

If your contacts live in Google rather than in the Mac's Contacts app, sync
can read names from there after a one-time authorization. See
[Google Contacts and Calendar](docs/google.md).

### Calendar events and reminders

The action scanner turns plans and tasks in new messages into Google
Calendar events and Apple Reminders (`./setup.sh --install-action-scheduler`,
`--action-scheduler-status`, and `--uninstall-action-scheduler` manage its
hourly LaunchAgent). It is off by default; read
[Action scanner](docs/actions.md) before enabling it.

## Updating and uninstalling

To update, run `git pull && ./setup.sh`. An installed scheduler runs the
checkout itself, so the update, including any schema change, takes effect at
the next sync. If your MCP host keeps the server running, restart it too.

To remove everything:

```bash
./setup.sh --uninstall-scheduler
./setup.sh --uninstall-action-scheduler
.venv/bin/saidwhen-google logout --service all
```

Then remove the `saidwhen` server and skill from your MCP host, revoke the
app under your Google Account's third-party connections if you authorized it,
and delete the archive directory (`IMSG_DATA_DIR`), `~/.config/saidwhen`,
`~/Library/Logs/saidwhen`, and the checkout. Finally remove the Full Disk
Access entries you granted.

## Troubleshooting

- **`ERROR [source_unavailable]` on sync.** The Messages database could not be
  read. Run `./setup.sh` to repeat the checks, then grant Full Disk Access to
  the terminal, or to the scheduled Python for background runs.
- **Scheduled sync fails but the terminal works.** A scheduled job has its
  own macOS privacy permissions, so it needs its own Full Disk Access entry;
  see
  [Host setup](docs/host-setup.md#full-disk-access-for-the-scheduled-sync).
- **Names show as phone numbers.** Run
  `.venv/bin/saidwhen-sync --refresh-names` in a terminal and approve
  Contacts access. If only numbers saved without a country code stay
  unnamed, see [Operations](docs/operations.md#troubleshooting).
- **The agent cannot see the server.** Check the host's MCP log. The usual
  cause is a wrong absolute path to `.venv/bin/saidwhen-mcp`.
- **Semantic search is unavailable.** Ask the agent to call `index_status`, or
  run `.venv/bin/saidwhen-search --stats`, then run a normal sync.
- **`ERROR [source_identity_conflict]` on sync.** The Messages database was
  restored or replaced, and sync stopped before writing anything. Do not run
  `--full` or move files by hand. Stop the scheduler and your MCP host, back
  up the whole `IMSG_DATA_DIR`, then follow
  [Operations](docs/operations.md#stable-failures).
- **`ERROR [chunk_history_loss]` on `--rebuild-local-index`.** The rebuild
  stopped because it would discard history that exists nowhere else; see
  [Operations](docs/operations.md#stable-failures).

[Operations](docs/operations.md#troubleshooting) has more cases, and
[Verification](docs/verification.md) has checks that report status without
showing message text.

## Security

- **stdio only.** Never expose this server on a network. There is no
  per-caller authentication, and tool results include message text.
- **Bounded results.** One call returns at most 100 results and about 60 KB,
  so a single call cannot drain the archive.
- **Host log level.** Keep your MCP host's logging at INFO or above. DEBUG
  request logging in any agent framework captures the message text these
  tools return.

[Host setup](docs/host-setup.md#6-file-permissions) lists the file modes the
project sets, and [LLM safety](docs/llm-safety.md) covers how an agent must
treat message text. To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Documentation

- [Host setup](docs/host-setup.md): permissions, power, and restarts on a dedicated Mac
- [Search reference](docs/search.md): tools, name matching, dates, modes
- [Operations](docs/operations.md): scheduler, maintenance, backups, recovery
- [Google Contacts and Calendar](docs/google.md): one-time authorization
- [Action scanner](docs/actions.md): calendar events and reminders from messages
- [Architecture](docs/architecture.md): components and data boundaries
- [LLM safety](docs/llm-safety.md): the contract for agents, and prompt-injection handling
- [Verification](docs/verification.md): how to check an installation
- [Contributor and agent invariants](AGENTS.md)

Files under `docs/decisions/` are historical decision records, not current
instructions.

## Development

```bash
./setup.sh --dev --no-postinstall-snippet
.venv/bin/python -m pytest
```

Tests use temporary databases and mocked Apple, Google, and OpenAI
boundaries; never point them at a real Messages database. The checks to run
before a change is finished are listed in [AGENTS.md](AGENTS.md#development).
See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), and
[SUPPORT.md](SUPPORT.md) before opening a pull request or report.

## Disclaimer

This is an independent personal project. It is not affiliated with, endorsed
by, or supported by Apple, Google, or OpenAI. iMessage, Messages,
macOS, and Reminders are trademarks of Apple Inc. The project reads Apple's
Messages database through an undocumented schema that can change in any macOS
release.

Use it only with your own account on your own Mac. Your archive contains
other people's messages: the optional semantic-indexing and action-extraction
features send that text to a third-party provider, and you are responsible
for whether that is lawful and appropriate where you live.

## License

This project is licensed under the [MIT License](LICENSE) and is provided
"as is", without warranty.
