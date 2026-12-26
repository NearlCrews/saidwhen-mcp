# Verification guide

Verification is tiered so routine development never reads private Messages or
calls live providers. Passing a lower tier does not imply a higher tier passed.

## Tier 1: routine, isolated validation

These checks use temporary fixtures and mocked Apple, Google, and OpenAI
boundaries. Install the toolchain with
`./setup.sh --dev --no-postinstall-snippet`, then run the check list in
[AGENTS.md](../AGENTS.md#development), including its shell, scheduler, and
plist checks.

The pytest suite includes the scheduler rendering and install/uninstall
regression tests (`tests/test_scheduler_script.py`); they use a temporary
`HOME` and a mocked `launchctl`, so they never touch a real LaunchAgent.
`tests/test_agent_skill.py` keeps the bundled agent skill loadable and in
sync with the registered MCP tools.

The CI matrix runs the mocked tests on Python 3.11 through 3.15. Its macOS
job validates platform-specific shell/plist behavior, not Full Disk Access,
a real Messages archive, OAuth, Calendar, or Reminders.

Dependency freshness is distinct from vulnerability auditing. Review direct
pins against the primary package index and upstream migration notes;
Dependabot provides continuing pull-request checks. Never accept a major
upgrade solely because a resolver succeeds.

## Tier 2: authorized local/runtime checks

These checks read private local state or authorized contact providers and are
not appropriate for CI. Run them only with the user's authorization. Do not
print message bodies, contact values, source paths, OAuth tokens, or dotenv
values.

```bash
.venv/bin/saidwhen-sync
.venv/bin/saidwhen-sync --refresh-names
.venv/bin/saidwhen-search --stats
./setup.sh --scheduler-status
```

Interpretation:

- sync success proves a readable source and writable coherent mirror;
- `--refresh-names` proves local Contacts and an already-authorized Google
  Contacts connection, if configured; with semantic indexing enabled it may
  also call the embedding provider;
- stats prove the mirror opens and report only aggregate metadata;
- scheduler status proves loaded state only. Also require a zero last-exit
  code and a recent successful sync marker in the owner-only log.

Do not use `saidwhen-actions --dry-run` as a generic smoke test. With
`IMSG_ACTIONS_ENABLED=1` it sends real archive context and metadata to a
completion provider, does not advance watermarks, and can incur repeated
charges.

## Privacy-safe MCP wire check

With permission to inspect the private mirror, this performs an actual MCP 2
stdio handshake and calls only the metadata-only `index_status` tool:

```bash
.venv/bin/python - <<'PY'
import asyncio
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> None:
    root = Path.cwd()
    server = StdioServerParameters(
        command=str(root / ".venv/bin/saidwhen-mcp"),
        cwd=root,
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            result = await session.call_tool("index_status", {})
            payload = result.structured_content or {}
            print("protocol:", initialized.protocol_version)
            print("tool_error:", result.is_error)
            print("external_api_used:", payload.get("external_api_used"))
            print("local_search_available:", payload.get("local_search_available"))


asyncio.run(main())
PY
```

Expected properties are a negotiated protocol, `tool_error: False`,
`external_api_used: False`, and `local_search_available: True`. The exact
protocol revision may advance with the MCP dependency.

## MCP host check

Server health does not prove that your MCP host can use the server. Use the
host's own diagnostics to confirm the handshake and tool list without calling
a tool or reading the mirror. With OpenClaw, for example:

```bash
openclaw mcp doctor saidwhen --probe
openclaw skills info saidwhen
```

Expect `saidwhen: ok` and eight tools named `saidwhen__<tool>`, and a skill
reported as `Ready` and `Visible to model: yes`. With authorization, one
agent turn proves tool selection end to end while sending only metadata to
the model:

```bash
openclaw agent --agent main --session-key "agent:main:imsg-smoke-$(date +%s)" \
  --message "Is my iMessage archive up to date?" --json
```

The run should list `saidwhen.index_status` among its successful tools. Do
not use a smoke-test prompt that makes the agent read message text.

## Tier 3: authorized provider checks

Provider checks cross privacy, billing, or side-effect boundaries. Obtain
explicit authorization for each category and use synthetic input:

- embedding: send a fixed synthetic sentence and verify the configured model
  returns the configured dimensions;
- extraction: send a synthetic non-actionable burst and verify the structured
  response parses without creating an action;
- Calendar: create a uniquely named synthetic event in the exact configured
  calendar, GET the exact returned ID, delete that exact ID in
  `finally`-equivalent cleanup, then verify it is absent;
- Reminders: create a uniquely named synthetic reminder, find its exact ID,
  delete that exact ID in cleanup, then verify it is absent.

Never derive the synthetic item from real messages or contacts. Never list or
delete objects by a broad title/date query. Record returned IDs in memory,
resolve exact targets before deletion, and report cleanup failures immediately.
These checks must not be added to automated tests.

## Last verified

On 2026-12-25, every direct pin and pinned GitHub Action was checked against
PyPI and the action release pages and moved to the newest stable release
(OpenAI SDK 3.76.1, MCP SDK 2.4.1, httpx2 2.18.2, PyArrow 27.0.0,
google-auth 2.63.7, google-auth-oauthlib 1.6.0, phonenumbers 9.0.46,
setuptools 84.2.1, mypy 2.5.0, Ruff 0.17.8, shellcheck-py 0.12.0.1, and CodeQL
action v4.39.7; the rest were already current). These checks compared the old
and the new versions on synthetic data:

- The OpenAI SDK with a recorded transport sent identical extraction requests
  and handled failed, cut-off, and non-JSON replies the same way.
- The stdio server returned identical results. MCP SDK 2.4 leaves generated
  titles out of the tool schemas, and its argument errors no longer repeat the
  caller's input.
- A LanceDB table written with PyArrow 26 was read, extended, searched, and
  compacted with PyArrow 27.

The 2,353-test mocked suite passed in clean Python 3.11.15 and 3.15.3
environments installed from the exact pins (3.15 also with
`DeprecationWarning` escalated to errors) with 90% branch-aware coverage,
alongside Ruff lint and format, mypy (3.11 and 3.15 targets), pip consistency,
`pip-audit`, the `detect-secrets` baseline, shell syntax, ShellCheck, and
LaunchAgent plist validation. No live service or private store was used for
those checks.

The AppleScript reminder path was checked live on 2026-12-06, with the owner's
approval: two uniquely named synthetic reminders (one timed, one all-day)
were written to the default list, read back, and deleted, and a write to a
list that does not exist failed without creating anything. The lookup that
confirms a write found a synthetic reminder by the ID its write returned and
found nothing for a different title or different notes. On 2026-12-22 the
current lookup told two synthetic reminders with the same title apart.

This is point-in-time evidence, not a guarantee that later macOS privacy
changes, OAuth expiry or revocation, provider outages, account changes, or
future dependency releases will keep live integrations healthy.
