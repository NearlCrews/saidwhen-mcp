# Burst-aware iMessage event extraction

> **Historical decision record (2026-04-28).** This captures the problem and
> design direction that motivated burst-aware extraction. It is not a runbook
> or current implementation specification. Use
> [README.md](../../README.md),
> [architecture.md](../architecture.md),
> [llm-safety.md](../llm-safety.md), `AGENTS.md`, tests, and current source
> for authoritative guidance.

## Problem observed

An actionable time and its useful URL/location can arrive in adjacent message
bubbles. Per-message extraction lost the neighboring context, producing an
event whose description contained the time but not the preceding link.

The design needed to preserve nearby same-chat context across scan boundaries
without allowing an older context row to create a duplicate action.

## Decision

Group nearby same-chat messages into deterministic bursts and include a bounded
lookback when a burst crosses the scan boundary. Mark which inbound rows are
new and eligible to trigger an action; all other inbound and user-outbound rows
are context only.

The core invariants were:

- same-chat grouping with deterministic time/message/character bounds;
- explicit new-trigger provenance;
- synthetic regression fixtures for adjacent-bubble context;
- no reliance on prompt wording alone for duplicate suppression;
- no real Messages, Calendar, or Reminders data in routine validation.

## Current implementation delta

The production design now goes materially beyond the original proposal:

- each provider request has exactly one authoritative inbound trigger;
- serialized requests, context, response bytes/items, call count, runtime, and
  message sizes are all capped;
- archive fields are fenced and treated as untrusted, including user-sent
  context;
- strict schema, source-row, revision, confidence, date/time, and provenance
  checks run after the model;
- candidates are durably reserved before delivery with deterministic Calendar
  IDs and manual review for uncertain Reminder outcomes;
- edits/retractions use revision-aware watermarks, and dry-run/explicit
  lookback never advances state;
- Google Calendar uses the direct API, while Reminder/todo items use
  `remindctl`;
- live writes require both `IMSG_ACTIONS_ENABLED=1` and `--live`;
- backfill supports current origin-tagged summaries plus the legacy
  `Event with …` format, reads from the configured Calendar, and replaces the
  full description only in dual-gated live mode.

## Historical acceptance intent

The enduring acceptance case is a synthetic two-bubble fixture: a context row
contains a link and a following eligible inbound trigger contains the time.
The extracted action must retain relevant context, name the correct trigger,
and remain idempotent under retries and overlapping scans.

The old suggestion to dry-run over real messages as a routine success
criterion has been retired. Live/provider checks require explicit user
authorization and the process in
[verification.md](../verification.md).
