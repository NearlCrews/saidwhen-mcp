# Action scanner

The action scanner (`saidwhen-actions`) is an optional feature: it reads new
incoming messages, asks an OpenAI model whether they contain a calendar event
or a reminder, and writes the result to Google Calendar or Apple Reminders
(`todo` and `reminder` both use the Reminders sink).

It is off until `IMSG_ACTIONS_ENABLED=1` is set: an API key alone never sends
message text. It is dry-run by default; writes need `--live` as well. It is
separate from semantic search.

- [Turning it on](#turning-it-on)
- [What is sent](#what-is-sent)
- [How an answer is checked](#how-an-answer-is-checked)
- [What is written](#what-is-written)
- [Writes that wait](#writes-that-wait)
- [Late scans](#late-scans)
- [Repeated messages](#repeated-messages)
- [Plan changes](#plan-changes)
- [Backfilling event descriptions](#backfilling-event-descriptions)
- [Reviewing uncertain items](#reviewing-uncertain-items)

Day-to-day commands and the hourly scheduler are in
[operations](operations.md#action-scanner-operations). The two gates and the
rules for untrusted text are in
[LLM safety](llm-safety.md#action-scanner-model-boundary).

## Turning it on

1. Set `OPENAI_API_KEY` and `IMSG_ACTIONS_ENABLED=1` in `.env`.
2. For Calendar, [authorize Google Calendar](google.md) and set
   `IMSG_CALENDAR_ID` (a Calendar API calendar ID; `primary` is recommended).
   Reminders need nothing installed: they are written with AppleScript,
   which macOS includes. The first time a reminder is due to be written,
   macOS asks whether the program running the scanner (your terminal, or
   Python for the scheduled scan) may control Reminders. Approve it; until
   then reminders [wait](#writes-that-wait) and each run reports that it
   could not reach Reminders.
3. Start with a bounded dry run and read what it would create:

   ```bash
   .venv/bin/saidwhen-actions --lookback 2 --dry-run
   ```

4. Only after reviewing the extracted items, add `--live` to permit external
   writes, or install the hourly agent with
   `./setup.sh --install-action-scheduler`.

A dry run prevents Calendar and Reminders writes, but it does **not** keep the
scan local: message text is still sent to the model provider.

## What is sent

Each request carries exactly one new incoming message as the trigger, plus
messages from the same chat as context: up to five before the trigger and up
to five after it, incoming and your own. A message is included only if

- it was sent at most 15 minutes before the first, or after the last, message
  in the trigger's own run of new messages; and
- no gap of five minutes or more in the conversation separates it from them.

Later messages are sent because they can change what the trigger means: your
own "can't on Saturday, Sunday works" right after an invitation, for example.
Only messages that were already synced when the scan runs can be included.

Besides message text a request includes chat, contact, and sender labels,
timestamps with their weekday and the timezone, and the configured
`IMSG_USER_NAME` and `IMSG_KIDS` context. Tapbacks and unsent messages are
never a trigger and are left out of the context, of a backfill's messages,
and of the conversation excerpt.

- **Provider.** Extraction calls OpenAI's Responses API directly with
  `OPENAI_API_KEY`; a configured `OPENROUTER_API_KEY` is ignored, and the
  endpoint is fixed to OpenAI's official HTTPS API origin. The default model
  is the intentionally cost-sensitive [`gpt-6-luna`][openai-luna] (override
  with `IMSG_ACTION_MODEL`).
- **Request settings.** Reasoning effort `none`, single-turn reasoning
  context, low output verbosity, and strict Structured Outputs. Requests set
  `store=false` and select explicit prompt-cache mode without a cache
  breakpoint, which disables the model's implicit prompt-cache write for
  message content.
- **Repeated cost.** Dry runs and explicit `--lookback` scans do not advance
  the scanner's watermarks. A message whose answer a live run has stored is
  not sent as a trigger again unless it is edited. Any other message is, so
  repeating a dry run resends the same text and can incur additional provider
  charges.
- **One-time notice.** The first extraction on an install prints a notice to
  stderr that message text is sent to OpenAI and records the acknowledgement
  in `IMSG_DATA_DIR/.extraction_disclosure_acked` (the same mechanism
  semantic indexing uses). It never blocks: the hourly scheduler logs the
  notice once and keeps running with no operator action. Delete the marker
  to see it again.
- **Limits.** Each run caps the messages it considers, the context window
  (`IMSG_ACTION_CONTEXT_MAX_MESSAGES`, default 100), the size of one
  serialized request, the number of provider calls
  (`IMSG_ACTION_MAX_COMPLETION_REQUESTS_PER_RUN`, default 20), and the model
  wall time (`IMSG_ACTION_MAX_RUNTIME_SECONDS`, default 300 seconds), across
  extraction and any plan-change tie-breaks. Because a request has one
  trigger, its 30-item response cap cannot use up another trigger's results.
  Backlog left over stays eligible for the next successful live run.
  Provider responses are limited to 4 MiB before parsing, and compressed
  responses and HTTP redirects are refused.

## How an answer is checked

Model output is untrusted. Prompt injection cannot be eliminated completely,
so inspect dry-run output before enabling writes.

- An answer must pass local schema and provenance validation before anything
  is delivered. Action dates must fall in 1970 to 2199. A relocation or a
  cancellation may omit the date; a new or rescheduled event may not. Timed
  events longer than `IMSG_ACTION_MAX_TIMED_EVENT_HOURS` (default 18) are
  rejected.
- An accepted item is stored under a key derived from its trigger message
  before any external write, so a retry cannot create a differently worded
  duplicate.
- **Three strikes.** An answer that cannot be used delivers nothing: one that
  was cut off, refused, empty, malformed, or that fails validation. A trigger
  that gets three such answers in a row, on live runs without `--lookback`,
  is parked for review as `unextracted`, with nothing written and no message
  text stored, so one message cannot block every later one. The per-trigger
  count lives in `scanner_state.json` under `unusable_response_counts`.
  Transport and provider failures neither add to the count nor reset it, and
  dry runs and `--lookback` scans never count or park.

## What is written

Titles and notes are derived from untrusted messages and, with `--live`, are
stored in Google Calendar or in iCloud-synced Reminders. They are sanitized
and length-bounded first.

### Calendar events

- **Title.** Just the event title, for example `Dinner at Example Pizza`.
- **Description.** A notice that the content is untrusted, then **Details**,
  **Source**, and an optional **Conversation excerpt**, separated by blank
  lines. Empty sections are omitted, only code adds section breaks, and
  message text is escaped for Calendar's HTML-capable description field.
- **Source line.** `Contact Name (+1555…)`: the contact name resolved at
  extraction time plus the trigger message's phone or email handle, or just
  the handle when no name resolves. It and the conversation reference survive
  the 2,000-character note budget.
- **Private properties.** The event's private extended properties hold a
  versioned scanner marker and the trigger handle (`imessage_sender`), so
  backfills and plan changes correlate on the stable address, not on a
  contact name that can be renamed.
- **Time and place.** Coarse times ("Wednesday night") become timed events
  through a fixed slot table (`IMSG_ACTION_TIME_SLOTS`). A stated venue fills
  the event location.

### Reminders

- **Title.** The item title behind an `[imsg from …]` label naming the
  contact. When the trigger message names exactly one reference code, the
  title ends with it in parentheses, so several reminders from one automated
  sender can be told apart.
- **Notes.** The untrusted-content notice, the details, a reference to the
  conversation, and the trigger's handle.
- **Due time.** The time is read in `IMSG_TIMEZONE` and written in the Mac's
  own timezone, which is the one Reminders uses.
- **List.** The default list, or the list a title keyword selects
  (`IMSG_REMINDER_LIST_RULES`). A reminder for a list that does not exist is
  not written.
- **Place.** A stated venue is added to the notes. AppleScript cannot set a
  location alert, so a geofence is optional: if
  [`remindctl`](https://remindctl.sh/) is installed
  (`brew install steipete/tap/remindctl`, then `remindctl doctor --for-agent`
  once), a reminder with a venue is written through it with a geofence
  (`IMSG_ACTION_GEOFENCE_RADIUS_METERS`), which sends the venue text to
  iCloud Reminders.

### Conversation excerpt (opt-in)

With `IMSG_ACTION_EXCERPT_MAX_MESSAGES>0` (default 0, off), Calendar
descriptions and Reminder notes also include a bounded verbatim excerpt of
the conversation: both parties' quoted words plus participant names. Only
complete, recent lines are kept. Google Calendar and iCloud Reminders store
it, and anyone the calendar or the list is shared with can read it.

### Reference codes

A reference code is an order, ticket, or prescription number such as
`ORD48213`: a run of six or more capital letters and digits (hyphens
allowed) that mixes letters with digits, or pairs a word with a number of
four or more digits, or ends in a mask such as `XXXX`. Times, doses, and
dates are not codes.

## Writes that wait

Once an answer is stored, the scan moves on, even if an item in it could not
be written: Calendar was unreachable, or Reminders has not been allowed yet.
The run exits 1, and the item waits in the local ledger. Each later live run,
with or without `--lookback`, first retries the waiting items, up to 20 per
run and the longest untried first, without sending the message again. The
usual checks apply each time: the message must be unchanged, and the item must
not repeat another one. One item that keeps failing does not hold up the
others or the scan. Dry runs never touch these items.

A waiting item is never written long after the fact. It goes to
`--review-actions` instead once

- it has waited for more than 7 days (or there is no record of since when); or
- its date has passed. An item for today is still written.

A waiting plan change that would need a model call to pick its event also goes
to review.

## Late scans

Each run reads a limited number of messages, so after a break (the Mac was
off, or nobody was logged in) the scanner catches up over several runs. An
item it finds then may be for a day that is already over. Such an item goes to
`--review-actions` instead of being written, with the reason `its date had
passed before the scan reached it`. An item for today is still written, and a
repeat of something already written is dismissed as usual.

`index_status` shows how far the scanner is behind:
`action_scan_pending_messages` counts the messages it has yet to read, and
`action_scan_lag_seconds` is the age of the oldest one. More than a day behind
makes `healthy` false. See
[operations](operations.md#action-scanner-operations) for catching up.

## Repeated messages

A message that restates a plan the scanner already wrote from the same chat
(a recurring appointment reminder, "see you Saturday at 7") does not become
a second item. The check is local, with no provider call and no Calendar or
Reminders lookup: it uses only the action ledger and the mirrored trigger
messages.

- **What is compared.** A new item is compared with items already created
  from another message in the same chat and the same sink (Calendar, or
  Reminders for both `reminder` and `todo`), by schedule and by title words.
- **Clear match.** The same date and time, or two undated reminders at most
  `IMSG_ACTION_DUPLICATE_WINDOW_DAYS` (default 14) apart, with strongly
  overlapping titles. The new item is recorded as `dismissed` with the reason
  `duplicate of …` and never written.
- **Partial match.** The same title at another time, only one side timed or
  dated, a merely similar title, or an earlier event marked cancelled. Titles
  that each contain a word or number the other lacks ("Call Al" and "Call
  Bo", "Pay invoice 41" and "Pay invoice 42") are at most a partial match,
  however much else they share. The new item parks in `--review-actions` as
  `possible duplicate of …`, so a separate item is never dropped silently.
- **Never a match.** Items in different chats, on different days, or in
  different sinks are always written, and a stored item that cannot be
  compared is never a match.
- **Reference codes.** Two messages are kept apart when each names a
  reference code the other does not. An automated sender that texts once per
  order gets the same title every time, and the code is what tells a new
  order from a repeat about the old one. A code both messages share, such as
  a store number, does not merge two different orders.

The check runs before an item is marked as being written, so a failed check
leaves the item retryable. Stored reasons name the earlier item's key only,
never a title.

## Plan changes

With `IMSG_ACTION_PLAN_CHANGES_ENABLED=1` (default 0, off), a follow-up
message that reschedules, relocates, or cancels a plan updates the event the
scanner created for it instead of creating a sibling.

- Only the scanner's own events are touched, and only with a PATCH. Before
  any change the event is verified against the local ledger, its `imsg` ID,
  its private origin marker, and its original title (with or without the
  cancellation prefix). Older events are verified by the origin tag at the
  start of their title.
- Renaming an event, or removing its marker, sends later changes to review.
- A cancellation prefixes the title with `[cancelled?] ` and never deletes.
- A change whose target event was deleted in Calendar is dismissed without a
  PATCH.
- What the message does not say stays as it is in Calendar now, including
  changes you made there. A new day alone keeps the event's time and length,
  or keeps an all-day event all-day with the same number of days. A new start
  time alone keeps the length. If the clock change on the new day skips or
  repeats that time, the change goes to review.
- A message that names a plan ("the dentist appointment") changes only an
  event whose title, weekday, or date matches. If the only event on record
  does not, the change goes to review. A message that names none ("the plan",
  "tonight") can still mean the only event there is.
- Anything ambiguous parks in `--review-actions` with a reason. An ambiguous
  reschedule or relocation may first spend one bounded model call to pick
  among the candidate events; an ambiguous cancellation always parks without
  one.
- In `--dry-run`, previewing an eligible plan change still reads the target
  event from Google Calendar (requiring `IMSG_CALENDAR_ID` and Calendar
  authorization) and suppresses only the `PATCH`.

With the setting off, detected changes park in `--review-actions`.

## Backfilling event descriptions

`--backfill EVENT_ID` rewrites the description of one existing event in the
configured Calendar with the sections described above, preserving line
breaks. For an event in the local ledger it reads the exact message the event
was made from, in a group chat too, and sends only that one as the trigger. It
stops if that message was unsent or is no longer mirrored.

For any other event it finds the source through the event's private
properties, an older scanner-tagged title (`[imsg from …]`), or the legacy
`Event with …` format, and uses the event only when that source resolves to
exactly one one-on-one chat. It then searches that chat within 15 minutes of
the event's creation.

- The title is left unchanged, and there is no automatic bulk reformat:
  installing an update does not touch existing events.
- An event that was deleted in Calendar is refused.
- A dry run still needs Calendar authorization: it reads the event and calls
  the model, and suppresses only the PATCH.
- A live backfill replaces the event's entire description. Review the dry-run
  preview in a trusted shell first; set `IMSG_SHOW_MESSAGE_CONTENT=1` only if
  you want the terminal output to include the proposed private description.
- Events created before the private property held the handle store a contact
  display name there; backfill resolves those by name and current events by
  handle.

The commands are in
[operations](operations.md#action-scanner-operations).

## Reviewing uncertain items

The scanner stops and waits for you, without retrying, when:

- a Reminder write failed or was interrupted and the scanner could not
  settle it. It first asks Reminders whether the reminder exists: one that
  is found is recorded as written, and one that is confirmed absent is
  written (once more, after a reported failure). What reaches you is a
  write that failed twice, one Reminders could not answer about, or one
  that cannot be told from another reminder made from the same message;
- an item [waited too long](#writes-that-wait), or its date passed before it
  could be written or [before the scan reached it](#late-scans). The reason
  says whether it was never written or may have been;
- a stored item can no longer be read, for example after a limit was lowered;
- a message was edited after it already produced, or may have produced, an
  external write (a retracted message only invalidates a snapshot that was
  never attempted);
- a plan change or a possible duplicate was parked, as described above;
- the model gave no usable answer for a message three times (`unextracted`).

The list also shows writes that were started and not confirmed yet, with the
reason `write not confirmed yet; retried by live runs`. You can leave those
alone. Resolve one only if its retries can never succeed.

Check Calendar or Reminders yourself, then list and resolve the items with
the review commands in
[operations](operations.md#action-scanner-operations).

[openai-luna]: https://developers.openai.com/api/docs/models/gpt-6-luna
