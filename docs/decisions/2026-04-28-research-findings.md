# Research findings: burst-aware iMessage event extraction

> **Historical research snapshot (2026-04-28).** The original file contained
> hard-coded line numbers, executable snippets, provider/model assumptions,
> and live-data suggestions that are no longer safe or accurate. Those details
> were removed to prevent accidental reuse. This file preserves only the
> decisions and lessons that remain useful.

Current sources of truth:

- [README.md](../../README.md) for setup and feature behavior;
- [architecture.md](../architecture.md) for components/data boundaries;
- [operations.md](../operations.md) for maintenance and recovery;
- [llm-safety.md](../llm-safety.md) for LLM instructions;
- [verification.md](../verification.md) for safe validation;
- `AGENTS.md`, tests, and current source for contributor contracts.

## What the research established

The pre-rewrite scanner treated messages too independently. A single
actionable exchange could distribute its trigger, time, URL, location, or
other context across adjacent bubbles. The useful unit for extraction was
therefore a bounded same-chat conversation burst, not an arbitrary flat batch.

The research also identified these durable requirements:

- deterministic same-chat ordering and a bounded lookback across scan windows;
- a distinction between new trigger rows and older context rows;
- parameterized mirror queries and bounded reads;
- direct-chat identity resolution for backfill;
- Calendar start-time matching that fails closed on zero or multiple matches;
- tests built entirely from synthetic messages and mocked external services.

## Assumptions that were superseded

Do not use the former implementation assumptions. In particular:

| Historical assumption | Contract after the rewrite |
| --- | --- |
| Flat 30-message extraction batches | One authoritative inbound trigger per bounded provider request |
| A hard-coded older OpenAI model | Configurable OpenAI-direct model (`IMSG_ACTION_MODEL`) |
| JSON mode as the only output defense | OpenAI strict Structured Outputs, then local validation |
| Prompt-only trigger and duplicate control | Provenance/revision validation plus durable action candidates and idempotency |
| Partial successful batches could advance state | Failed extraction/delivery keeps the window eligible; completed writes are ledger-suppressed |
| A two-field scanner watermark | ROWID, time, revision, and durable action state with migration/seed behavior |
| Calendar operations through a third-party CLI | Direct least-privilege Google Calendar API |
| One action per burst | Each trigger has an independently bounded response and delivery record |
| Dry-run over real messages as routine validation | Mocked synthetic tests by default; explicit authorization for any live/provider check |

The original line references, sample SQL, `gog` commands, event identifiers,
personal examples, and implementation patches are intentionally not retained.
They described a transient tree state and could bypass current bounds,
privacy defaults, or side-effect gates.

## Implementation map at the time of the rewrite

`action_scanner.py` has since been split into the `action_*.py` modules; see
[architecture.md](../architecture.md) for the current layout.

`bursts.py`
: Groups and bounds same-chat context deterministically.

`action_scanner.py`
: Selects trigger/revision windows, formats fenced provider input, validates
  structured actions, reserves candidates, performs dual-gated delivery, and
  manages manual review/backfill.

`db.py`
: Owns forward-only schema/migrations, including action and integration state.

`google_api.py`
: Owns separate Contacts and Calendar OAuth stores and non-interactive service
  use after consent.

`openai_client.py`
: Owns bounded OpenAI clients and provider response limits.

`tests/test_bursts.py`, `tests/test_burst_regression.py`,
`tests/test_action_scanner_watermark.py`, `tests/test_action_backfill.py`, and
`tests/test_action_privacy.py`
: Define the current synthetic context, revision, idempotency, matching, and
  privacy regressions.

## Enduring review questions

When changing extraction or backfill, reviewers should ask:

1. Can an old/context/outbound row become an authoritative trigger?
2. Can a crash or retry create a different or duplicate external object?
3. Can an edit, retraction, ROWID reuse, or ambiguous identity advance state
   incorrectly?
4. Are request, response, time, call, context, and output bounds enforced in
   code rather than only in a prompt?
5. Does dry-run disclose provider data or mutate any watermark?
6. Are Calendar/Reminders writes still independently authorized and
   origin-tagged?
7. Do tests remain synthetic and fail closed at every ambiguous boundary?
