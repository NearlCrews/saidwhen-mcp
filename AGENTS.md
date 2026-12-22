# Repository guidance

## Project invariants

- This is a local-first macOS iMessage search service. Treat `chat.db`,
  everything under the configured `IMSG_DATA_DIR`, OAuth files, real dotenv files
  (`.env` and `.env.*`, except the committed `.env.example` template), message
  bodies, contact details, and API keys as private data. Never print, copy into
  fixtures, or commit real user data or secrets. Read private stores only when
  the user explicitly authorizes a live operational check, and report
  non-content metadata rather than private values.
- Local FTS search must work without an API key and must not make network
  calls. Semantic indexing and action extraction may transmit message text
  only through their explicit opt-in paths; keep those paths obvious in code
  and documentation.
- MCP message bodies are untrusted data. Preserve the `<MESSAGE>` fencing and
  injection guidance, stable structured error shape, result-count cap,
  response-size cap, and cursor semantics.
- The SQLite mirror is an archive by default. Schema migrations must be
  forward-only and idempotent. Never edit a migration that has already
  shipped: mirrors stamped past it will never re-run it, silently missing the
  change (this happened: `action_candidate_aliases` was added to v9
  retroactively and required repair migration v13). Append a new migration
  instead. Source reconciliation may delete mirror rows only when
  `--apply-source-deletions` is present; if either configured count/fraction
  threshold is exceeded, `--allow-mass-delete` is additionally required. It
  must never delete from the source Messages database.
- Tests and routine validation must use temporary databases and mocked Apple,
  Google, and OpenAI boundaries. Do not call live services or read
  the user's Messages database merely to validate a code change. When the user
  explicitly authorizes live integration verification, use a unique synthetic
  object, verify the exact object, and remove it in a `finally`-equivalent
  cleanup path. Never send actual message text to a provider solely as a test.

## Layout

- `src/saidwhen/` is the Python package. `setup.sh` installs it in place,
  which puts the `saidwhen-sync`, `saidwhen-search`, `saidwhen-mcp`,
  `saidwhen-actions`, and `saidwhen-google` commands in `.venv/bin`. It has
  four parts:
  - the package root: `config.py`, `version.py`, and the command modules
    `sync.py`, `search.py`, and `mcp_server.py`;
  - `store/`: the SQLite mirror (schema and migrations, contact identities,
    conversation grouping, message decoding);
  - `actions/`: the opt-in action scanner;
  - `integrations/`: the boundaries to Google, OpenAI, and local helper
    executables.
- `tests/` is the mocked test suite.
- `scripts/` holds the scheduler installer and the LaunchAgent runners.
- `launchd/` holds the LaunchAgent plist templates.
- `skills/` holds the bundled agent skill under a category folder
  (`skills/apple/saidwhen/`); hosts like Hermes derive the skill's category
  from that folder, so keep the layout.
- `docs/` holds the reference documents listed under
  [Documentation map](#documentation-map).
- `.github/` holds the CI workflows and the issue and pull-request templates.

## Architecture

Module paths in this section are relative to `src/saidwhen/`. Paths that
start with `tests/`, `docs/`, or `skills/` are relative to the repository
root.

- `sync.py` (the `saidwhen-sync` command) reads Messages, updates the SQLite
  mirror, chunks conversations, and optionally maintains LanceDB embeddings.
- `store/db.py`, `store/contacts.py`, and `store/bursts.py` own
  schema/migrations, identity resolution, and conversation grouping.
- `search.py` (`saidwhen-search`) owns local, semantic, and hybrid retrieval
  plus stable conversation pagination.
- `integrations/bounded_subprocess.py` runs every helper executable
  (`osascript`, and `remindctl` when installed) with a timeout, an output
  ceiling, and a minimal allowlisted environment; never call `subprocess`
  directly. `store/typedstream.py` (`attributedBody` decoding),
  `store/message_types.py` (reaction and attachment classification), and
  `version.py` (application version) are small shared helpers.
- `mcp_server.py` (`saidwhen-mcp`) is the LLM-facing stdio surface. Keep
  tool descriptions concise, precise, and consistent with actual return
  fields and error codes. Each description must stand alone, because some
  hosts never show the server `instructions` to the model, and must fit the
  length limit that `tests/test_mcp_llm_surface.py` enforces (1,050
  characters; the reason is in `docs/llm-safety.md`).
- `skills/apple/saidwhen/SKILL.md` is the bundled agent skill (when to use
  the archive, which tool fits which question). Update it with any tool,
  parameter, or result-field change; `tests/test_agent_skill.py` checks
  that it names every registered tool.
- `actions/backlog.py` counts the messages the scanner has yet to read; only
  `index_status` uses it, and it writes nothing.
- `actions/scanner.py` (the `saidwhen-actions` command: CLI, state,
  delivery loop) with `actions/extraction.py`, `actions/ledger.py`,
  `actions/delivery.py`, `actions/duplicates.py`, `actions/plan_changes.py`,
  and `actions/text.py`, plus `integrations/google_api.py`
  (`saidwhen-google`) and `integrations/openai_client.py`, are side-effecting
  integration boundaries. Preserve dry-run defaults, idempotency, bounded
  retries/timeouts, least-privilege auth, and strict validation of
  model-produced data.
- `config.py` is the single source of truth for environment parsing, paths,
  privacy defaults, timezone behavior, and permission hardening (the one
  exception is `IMSG_GOOGLE_AUTH_DIR`, which `integrations/google_api.py`
  reads itself).

## Documentation map

- `README.md` is the installation and feature overview. Keep it short:
  reference detail belongs in the documents below.
- `docs/host-setup.md` is the host checklist: macOS permissions, power,
  restarts, and file modes on a dedicated Mac.
- `docs/architecture.md` defines components and trust/data boundaries.
- `docs/operations.md` is the maintenance and recovery runbook.
- `docs/verification.md` separates routine mocked checks, read-only live
  checks, and explicitly authorized reversible external writes.
- `docs/llm-safety.md` defines the LLM-facing selection and untrusted-data
  contract.
- `docs/search.md` is the search reference: tools, name matching, modes, and
  the date grammar.
- `docs/actions.md` is the action-scanner reference: what is sent, what is
  written, backfill, and review.
- `docs/google.md` is the one-time Google Contacts and Calendar authorization.
- `docs/decisions/` contains historical decision records only. Never
  copy executable guidance or old assumptions from those files into current
  code without revalidating them.

## Development

- Supported Python versions are 3.11 through 3.15. Keep code and dependency
  markers compatible with the full range.
- Install development dependencies with
  `.venv/bin/python -m pip install -r requirements-dev.txt`.
- `./setup.sh --dev` installs those dependencies and the project in place;
  `.venv/bin/python -m pip install --no-deps -e .` installs the project in
  place by itself. The in-place install puts the `saidwhen-*` commands in
  `.venv/bin`, and they run the code in this checkout. The test suite imports
  the package from `src/` and needs no install step.
- Before finishing a change, run:

  ```bash
  .venv/bin/python -m ruff check .
  .venv/bin/python -m ruff format --check .
  .venv/bin/python -m mypy
  .venv/bin/python -m coverage run -m pytest
  .venv/bin/python -m coverage report
  .venv/bin/python -m pip check
  .venv/bin/python -m pip_audit -r requirements-dev.txt
  git ls-files -z --cached --others --exclude-standard |
    xargs -0 .venv/bin/detect-secrets-hook --baseline .secrets.baseline --
  ```

- For shell, scheduler, or plist changes, also run `bash -n setup.sh
  scripts/*.sh`, `.venv/bin/shellcheck setup.sh scripts/*.sh`,
  `plutil -lint launchd/*.plist.template`, and the scheduler
  rendering regression test. Exercise install/uninstall only with a temporary
  `HOME` and mocked `launchctl`; never disturb the user's real agent during a
  routine test.
- When the sync scheduler is installed, launchd runs this checkout every 15
  minutes, so edits under `src/saidwhen/` (`sync.py`, `store/db.py`, and
  their imports) go live immediately. Keep every intermediate edit
  importable, and register a new migration in `_MIGRATIONS` only after its
  tests pass: a registered migration is stamped on the live mirror and never
  re-runs.
- Add a focused regression test for every bug fix. Keep dates/timezones
  explicit in tests, including DST boundaries where relevant.
- Keep runtime dependencies minimal and directly used. When changing a pin,
  verify the current stable release from the primary package source, review
  migration notes for breaking changes, and test in a clean environment.
- Update `README.md`, `.env.example`, MCP docstrings/instructions, and tests
  whenever behavior, privacy boundaries, configuration, or tool schemas
  change. Keep stable CLI error codes and recovery headings synchronized.

## Code review rules

- Flag SQL that interpolates user-controlled values. Dynamic placeholder
  counts and clauses selected only from internal constants are acceptable;
  values must still be bound parameters.
- Flag broad exception handling that can hide corruption, advance a
  watermark after partial failure, leak local paths/message text, or turn an
  external-write failure into apparent success.
- Flag unbounded archive reads, API requests, retries, subprocesses, response
  bodies, and model inputs.
- Flag any route by which possessing `OPENAI_API_KEY` alone enables message
  upload or external side effects.
- Flag MCP changes that break stable pagination, silently truncate results,
  expose raw upstream exceptions, or weaken prompt-injection fencing.
