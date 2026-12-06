# Action enrichment and plan-change handling — design

> **Historical decision record (2026-08-04).** This design has been
> implemented. It is not a runbook or current specification; use
> [README.md](../../README.md),
> [architecture.md](../architecture.md),
> [llm-safety.md](../llm-safety.md), `AGENTS.md`, tests, and current source
> for authoritative guidance.

## Goal

Make extracted calendar events and reminders substantially richer (real
contact names, timed events, locations, verbatim conversation context,
implied due dates, geofences, notification lead times) and make the scanner
follow plan changes: a follow-up message that reschedules, relocates, or
cancels a plan updates the existing calendar event instead of leaving it
stale or creating a sibling.

## Decisions made during design

- All enrichment clusters are in scope. Real attendee invitations (adding
  other people's email addresses to events) are explicitly excluded: they
  send outward invitations to third parties.
- Locations use the cheap path only: free-text venue strings passed to the
  Calendar `location` field and to `remindctl --location` geofences. No
  Places/Geocoding API. (`remindctl add --location <value>` and
  `--radius <value>` were verified against the installed binary on
  2026-08-04.)
- Plan-change posture: automatic PATCH for reschedule/relocate;
  cancellations mark the event and never delete; anything ambiguous parks
  in `--review-actions`.
- Conversation context is a bounded verbatim excerpt (not paraphrase),
  assembled locally from mirror rows, fenced as untrusted, **off by
  default** (see Consent gates).
- Consent gates: verbatim excerpts and plan-change application are each a
  deliberate opt-in. Upgrading the software must not silently widen what
  leaves the machine or what the scanner may mutate.

## Architecture: two stages plus a conditional correlation step

Stage 1 (model): the existing single extraction call per trigger, with a
modestly extended strict Structured Outputs schema. The model reports facts
and signals; it never receives authority over enrichment output.

Validation (`Action.from_json`): local strict validation of every new field
(belt-and-braces re-caps of schema `maxLength`/enums), plus **slot
resolution** — `time_slot` maps to concrete `time`/`end_time` here, before
dedup, because the payload signature and the all-day/timed branch consume
computed datetimes at extraction time. The raw slot is retained on the
action for provenance only. When both `time` and `time_slot` are present,
`time` wins and the slot is ignored; this is a validation rule, never a
rejection.

Stage 2 (local, deterministic, zero model calls): enrichment and delivery
shaping from validated `Action` objects plus authoritative mirror rows.

Correlation (conditional): plan-change triggers may spend at most one extra
bounded model call, and only for `reschedule`/`relocate` ties — never for
`cancel`.

Rejected alternatives: one fat prompt doing everything (schema bloat,
quality erosion, pays correlation context on every trigger); an agentic
tool-using enricher (unbounded calls, breaks the per-run request caps and
the injection posture).

## Stage 1: schema and prompt changes

New `Action` fields, all nullable in the strict schema
(`anyOf: [..., {"type": "null"}]`, listed in `required`,
`additionalProperties: false`), each re-validated and re-capped locally in
`from_json`:

| Field | Type/limit | Meaning |
| --- | --- | --- |
| `location` | str ≤120 | Venue/place only if stated in the conversation; prompt forbids invention. |
| `time_slot` | enum `morning\|midday\|afternoon\|evening\|night` | Emitted only when no explicit clock time exists. Exact times keep using `time`. |
| `change_type` | enum `reschedule\|relocate\|cancel` | Set when the trigger modifies an existing plan rather than proposing a new one. |
| `change_target_hint` | str ≤160 | Model's short description of which plan is changed ("the Wednesday dinner"). |

Prompt additions: extract implied reminder deadlines into the existing
`date` field ("by Friday", "before school starts"); capture venue text;
emit coarse slots instead of invented precision; flag plan changes.
`cancel` does not require a `date`.

**Candidate identity and dedup.** The fingerprint contract
(`trigger/type/ordinal`) is unchanged. `_action_payload_signature` — the
dedup key ordinals are assigned from — **gains `location`, `change_type`,
and the slot-resolved start/end**, because each changes what the sink
consumes; without this, a create and a cancel with identical title/date
collapse into one candidate and the second is silently dropped. Regression
test required: a create and a cancel from one trigger stay distinct.

## Stage 2: local enrichment

- **Contact names.** Display-name resolution replaces the existing
  authoritative-sender assignment (the post-validation
  `action.sender = sender` overwrite), so it happens upstream of the
  payload signature and the model still cannot choose the origin tag.
  Titles read "Dinner with Casey Example"; the raw handle stays in the notes'
  provenance line. Unresolved handles keep the number; never guess.
- **Time mapping** (performed at validation, listed here for the table):
  fixed, config-overridable — morning 09:00, midday 12:00, afternoon
  15:00, evening 18:00, night 19:00; slot-mapped events default to 2 hours
  (the evening/night 1-hour overlap at 19:00–20:00 is deliberate; slots are
  coarse). Explicit-time events keep the existing 1-hour default end.
  Every slot-mapped wall time passes through the project's DST-aware
  localization; a nonexistent or ambiguous local time degrades that event
  to all-day rather than raising.
- **Notification lead times**, in Calendar API terms
  (`reminders: {useDefault: false, overrides: [...]}` added to both
  branches of the event body): timed events `minutes: 60`; all-day events
  `minutes: 360` (18:00 the prior day relative to the local-midnight
  start).
- **Excerpt** (opt-in; see Consent gates). Delivery re-derives a bounded
  context window from the mirror ending at the trigger's timestamp
  (`messages.rowid → chat_id, date_unix`, then the existing bounded
  context fetch), unioned with the trigger row itself; a missing trigger
  row yields an empty excerpt, never a failure. Newest ≤8 messages, ≤1000
  characters total, each line `[HH:MM] Name: text`. **Line-forgery
  defense:** each component (time, name, text) is sanitized individually
  with newline collapsing on; the name additionally passes the
  origin-component sanitizer so it cannot emit `[` or `]`; only the
  assembled, per-field-sanitized block is joined with newlines, and the
  assembled block is never re-sanitized in newline-preserving mode.
- **Chat back-reference.** Notes gain "From iMessage conversation with …
  (N messages, Aug 3 20:41–21:05)".
- **Note assembly budget.** Notes are assembled under an explicit budget
  mirroring `_tagged_title`: the untrusted-data prefix and the
  provenance/back-reference line are reserved first; the excerpt is
  truncated to the remaining budget. Provenance is never the segment lost
  to truncation.
- **Location passthrough.** `location` goes verbatim into the Calendar
  event `location` field (added to both event-body branches). A reminder
  with a location and no `change_type` gets a
  `remindctl --location <text> --radius <meters>` geofence.
- **Priority/list.** Priority passes through unchanged. List routing ships
  as an empty, documented config map (`IMSG_REMINDER_LIST_RULES`); no rules
  are configured by default.

Every stage-2 transform is a pure function from validated inputs to sink
payloads.

## Plan-change correlation (calendar events only in v1)

Gated: without `IMSG_ACTION_PLAN_CHANGES_ENABLED=1` (in addition to
`IMSG_ACTIONS_ENABLED=1` and `--live`), `change_type` triggers park in
`--review-actions` and nothing is mutated.

1. **Candidates from the local ledger, never from Google.** For a
   `change_type` trigger: `action_log` rows with status `created`, type
   `calendar_event`, a non-NULL `payload_json`, and a live `messages` row
   for their `trigger_rowid` whose `chat_id` matches the change trigger's
   chat. Event dates are parsed from `payload_json` in code and filtered
   to −1/+30 days of the trigger message's date. A row missing
   `payload_json` (retention redaction) or its trigger message is **not a
   candidate — skipped silently, never treated as an unconstrained
   match**. Only scanner-created events (deterministic `imsg…` IDs) are
   reachable; human-created events are structurally untouchable. A change
   trigger whose target is in any status other than `created` finds no
   candidate and parks.
2. **Resolution.** One candidate → proceed. Several → deterministic
   scoring (date named in the trigger, token overlap between
   `change_target_hint` and stored title). Still ambiguous:
   - `cancel`: parks for review, always — the tie-break model call is
     available only for `reschedule` and `relocate`.
   - `reschedule`/`relocate`: one bounded model call. Candidate titles are
     archive-derived untrusted text and are fenced as such in the prompt.
     The model returns **an integer index into the code-built candidate
     list, or abstains**; it never returns an event ID, title, date, or
     chat. An out-of-range index or any non-index output is abstention.
     All eligibility constraints are enforced in code both before the list
     is built and again against the chosen candidate after the pick — the
     model can only narrow the code-approved set, never widen it. The call
     counts against `IMSG_ACTION_MAX_COMPLETION_REQUESTS_PER_RUN`; budget
     exhaustion at this call is an abstention.
   - Abstention or zero candidates → park via `needs_review` with a
     `review_reason`.
3. **Verification before mutation.** The pre-PATCH GET must confirm the
   returned event's `id` equals the ledger's stored target ID **and** that
   its summary still carries the `[imsg from …]` origin tag. A missing or
   altered tag means the user has taken ownership: resolve to
   `needs_review`, do not PATCH. A 404 (user deleted the event) resolves
   the change candidate `dismissed` with a `review_reason`; no retry.
4. **Application.** At most one PATCH per trigger.
   - reschedule: PATCH start/end as a matched pair via the same
     slot-mapping rules — switching between all-day and timed clears the
     opposite key; append a note line "Rescheduled from Wed Aug 5 per
     message on Aug 4" through the budgeted note assembly (no naive
     append: the description is rebuilt so the untrusted prefix is not
     doubled and provenance is not truncated away).
   - relocate: PATCH `location`; append a note line the same way.
   - cancel: prepend `[cancelled?] ` **ahead of the origin tag**
     (`[cancelled?] [imsg from X] <title>`), charged against the same
     200-character title budget; append a note line; **never delete**. The
     PATCH is a no-op if the fetched summary already starts with
     `[cancelled?] `.
5. **Ledger.** Change actions are ordinary candidates under the existing
   trigger/type/ordinal contract. A new migration adds two columns to
   `action_log`: `change_target_id TEXT` (the PATCHed event ID — a change
   row's `external_id` stays NULL, preserving "external_id = event this
   row created") and `review_reason TEXT` (human-readable parking/skip
   reason shown by `--review-actions`). The applied delta lives in
   `payload_json` and is subject to normal retention redaction. Replays
   skip exactly like creation writes. Triggers process in rowid order, so
   a run containing both a new plan and its correction creates first, then
   patches.
6. **Reminders excluded.** The current `remindctl add --quiet` path
   captures no stable ID to re-target (no ID is parsed from stdout), so
   reminder change signals park for review. Documented limitation.

## Dry-run semantics for plan changes

Under `--dry-run`, plan-change handling performs the correlation candidate
query, any tie-break model call, and the target GET, and suppresses only
the PATCH. It prints a BEFORE/AFTER preview of summary/location/times
passed through the existing redaction helper, so content appears only
under `IMSG_SHOW_MESSAGE_CONTENT=1`. A dry run writes no target event ID,
no applied delta, and no status change to `action_log`. Divergence to
document: because dry-run also suppresses creation, a run containing both
a new plan and its correction parks the correction (no `created` target
exists) rather than previewing the patch.

## Safety and error handling

- **New outbound data, enumerated.** With excerpts enabled, Google
  Calendar receives verbatim inbound *and outbound* message text (both
  parties' words), resolved contact display names, group-chat participant
  names in the back-reference, and venue strings — and calendar sharing
  extends that audience. Geofenced reminders send venue text to iCloud
  Reminders via `remindctl`. These flows are documented as exact edits:
  llm-safety.md "External writes" gains a sentence naming them; README's
  action bullet ("titles/notes are derived from untrusted messages") is
  extended the same way; `.env.example` documents each new variable with
  its privacy consequence.
- Excerpts and locations stay inside the untrusted-content fencing; caps
  bound per-event exposure.
- Mutation surface: scanner-created events only, PATCH-only. "No delete"
  is a **code-level** guarantee — the granted `calendar.events` scope
  could delete, so the invariant lives in this codebase, enforced by its
  tests, not in the token.
- The malicious-steering bound: `change_target_hint` is model-controlled
  and can be crafted to maximize overlap scoring, but the blast radius is
  capped by code-enforced constraints (same chat, scanner-created,
  `created` status, live payload, date window, PATCH-only, no delete,
  origin-tag verification, cancel never model-resolved).
- Enrichment is additive, never blocking: unresolved names, slots, or
  locations degrade to today's plain item.
- Partial PATCH failures reuse the existing `attempting`/`needs_review`
  machinery, same as creation writes.

## Testing

- Stage-2 mappers are pure functions: unit tests for name resolution, slot
  mapping (including DST-transition days and the degrade-to-all-day path),
  lead-time overrides, excerpt truncation and line-forgery attempts
  (newlines and `[HH:MM] Name:` prefixes embedded in message text and
  contact names), note-budget assembly (provenance survives truncation),
  and geofence passthrough.
- Dedup: create + cancel from one trigger produce distinct candidates;
  signature includes location/change_type/slot-resolved times.
- Correlation: ledger fixtures covering zero/one/many candidates, redacted
  `payload_json` skipped, deleted trigger message skipped, ambiguity
  abstention, out-of-range model index treated as abstention, ambiguous
  cancel parks without a model call, 404 target dismissal, origin-tag
  mismatch parking, cancel-marker idempotency, replay idempotency, budget
  exhaustion abstention.
- Schema: strict-mode round-trips for the four new fields plus
  `Action.from_json` rejection and precedence cases (`time` beats
  `time_slot`).
- No live providers anywhere in tests (mocked, per AGENTS.md).

## Configuration added

| Variable | Default | Purpose |
| --- | --- | --- |
| `IMSG_ACTION_EXCERPT_MAX_MESSAGES` | 0 (off) | Verbatim-excerpt bound. **Opt-in**: enabling widens what reaches Google. |
| `IMSG_ACTION_EXCERPT_MAX_CHARS` | 1000 | Excerpt character cap when enabled. |
| `IMSG_ACTION_PLAN_CHANGES_ENABLED` | 0 (off) | Third gate for PATCHing existing events; without it change triggers park for review. |
| `IMSG_ACTION_TIME_SLOTS` | built-in table | Override slot→clock mapping as comma-separated `slot=HH:MM` pairs (e.g. `night=20:00`). Unknown slots or malformed values: fall back to the built-in table, warn once, never abort the scan. |
| `IMSG_ACTION_GEOFENCE_RADIUS_METERS` | 100 | Geofence radius passed to `remindctl --radius`. |
| `IMSG_REMINDER_LIST_RULES` | empty | Optional keyword→list routing. |

## Phasing

- Phase 1: schema extension + validation-time slot mapping + stage-2
  enrichment (names, times, locations, excerpts, lead times, due dates,
  geofences) + the dedup-signature change.
- Phase 2: the `action_log` migration (`change_target_id`,
  `review_reason`) + plan-change correlation and application + dry-run
  preview.

Each phase lands with its tests and the documentation edits named in
Safety (README action section, llm-safety.md, .env.example).
