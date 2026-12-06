# Contributing

Thank you for helping improve SaidWhen. Privacy and fail-closed
behavior are part of the product contract, not optional polish.

Participation is governed by the [Code of Conduct](CODE_OF_CONDUCT.md). By
submitting a contribution you agree to license it under the
[MIT License](LICENSE).

## Before opening a change

Read [AGENTS.md](AGENTS.md), [docs/architecture.md](docs/architecture.md), and
[docs/llm-safety.md](docs/llm-safety.md). Open an issue before making a change
that alters the storage model, provider boundary, external-write behavior, or
stable MCP schema.

Never submit real messages, contacts, phone numbers, email addresses, database
files, OAuth material, dotenv files, API keys, private local paths, or raw
provider errors. Use obviously synthetic values from reserved example domains
and telephone ranges.

## Development setup

The supported runtime is macOS with Python 3.11–3.15:

```bash
git clone https://github.com/NearlCrews/saidwhen-mcp.git
cd saidwhen-mcp
./setup.sh --dev --no-postinstall-snippet
```

`setup.sh` installs the toolchain and the project itself in place, which
puts the `saidwhen-*` commands in `.venv/bin`. It also probes Messages access
and creates the data directory. To install only the toolchain, with no other
side effects, run
`python3 -m venv .venv && .venv/bin/python -m pip install -r requirements-dev.txt`
instead. That is enough for the tests and checks; add
`.venv/bin/python -m pip install --no-deps -e .` if you also want the
commands.

Routine development must use temporary databases and mocked Apple, Google,
and OpenAI boundaries. It must not read `~/Library/Messages/chat.db` or call a
live provider.

## Required checks

Run the full check list in [AGENTS.md](AGENTS.md#development) before opening
a pull request, including its shell, scheduler, and plist checks when you
changed those files.

Add a focused regression test for every bug fix. Keep dates, timezones, and
DST behavior explicit. Append a new idempotent migration for schema changes;
never modify an existing migration.

## Pull requests

Keep each pull request focused. Explain the privacy boundary, failure mode,
new limits, migration behavior, and any API cost or side effect. Update the
README, `.env.example`, MCP descriptions, current docs, and tests whenever the
observable contract changes.
