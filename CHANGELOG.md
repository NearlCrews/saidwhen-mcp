# Changelog

All notable changes are documented here. The project follows
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- **Agent skill layout.** The bundled skill moved from `skills/saidwhen/`
  to `skills/apple/saidwhen/`. Hosts that derive skill categories from the
  folder path (Hermes `skills.external_dirs`) now list it under `apple`
  instead of uncategorized; hosts that scan roots recursively (OpenClaw
  `skills.load.extraDirs`) still find it as `saidwhen` from its frontmatter.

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

[Unreleased]: https://github.com/NearlCrews/saidwhen-mcp/compare/v0.1.0...main
[0.1.0]: https://github.com/NearlCrews/saidwhen-mcp/releases/tag/v0.1.0
