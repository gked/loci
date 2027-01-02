---
name: loci-daily
description: >
  Run the Loci daily summary: collect from the sources the user named, update
  each conversation's summary note from the session queue, apply stored review
  edits, save what was collected, and show the day's summary with the open
  review questions. Use when a scheduled task says "read the Loci skill
  loci-daily and follow it", or when the user asks for the daily summary.
---

# Loci Daily Skill

Runs the daily summary once a day. It has five parts: collect from the user's
sources, update each conversation's summary note, apply stored edits, save what
was collected, and show the summary with the review list.

---

## Step 0 — Verify the vault is reachable

Call `loci__list_vault` with no arguments. If it errors, relay the error text
verbatim — it says what is wrong and what to do — and stop; on
`LOCI_NOT_CONFIGURED`, ask the user where the vault should live (never guess a
path or offer a default) and call `loci__set_vault_root`.

If the result has a `_notice` key that mentions lint errors, show it as a one-line
FYI and continue — the daily summary must not stall on them.

---

## Step 1 — Read the sources to collect

Note the current time now — this is the run's START time. Keep it for Step 6,
which records it with `loci__record_daily_run(iso=<start time>)`, so the NEXT run
starts after this run's START, not its end, and never skips a Slack message or a
chat that arrived while this run was working.

The user's additions (the "Your additions" section at the end of this document,
from `vault/skills/loci-daily.md`) name the sources to collect each day — Slack
channels, meeting notes, inbox folders, and the like. Follow them. Start from
the last successful run: collect only what is newer than the `last_success` that
`loci__daily_summary()` returns (Step 2), or everything when it is null. If none
are named yet, collect only the missed chats from the session queue (Step 2).

---

## Step 2 — Start from the daily state

Call `loci__daily_summary()`. It returns:

- `queued_transcripts` — the session-end transcript paths recorded by
  `loci hook session-end`, one per finished chat.
- `read_at` — the ISO timestamp the queue was read at. Keep it; Step 3 uses it
  to drain the queue without dropping a transcript re-recorded mid-run.
- `transcript_notes` — a map of transcript path → conversation note uid: the note
  a previous run already made for each transcript. Step 3 looks each path up here
  first, so a chat that finishes on several days keeps ONE note.
- `last_success` — the ISO timestamp of the last successful run, or null when
  there has been none. Step 1 uses it as the start point; Step 6 records the
  next one with `loci__record_daily_run`.
- `stored_edits` — notes with an edit the user typed in the web app, waiting to
  be applied (Step 4).
- `review_list` — the open review questions.

Keep the result; Steps 1, 3 and 4 work from it.

---

## Step 3 — Update each conversation's summary note

For each path in `queued_transcripts`:

1. Read the transcript file at that path. If the file is missing or cannot be
   read, mark the path as handled (there is nothing to summarise) and move on,
   noting it for the summary — never leave it queued, or it re-queues every run.
2. Skip a transcript that is the `loci-daily` run itself, not a normal chat: if
   its content is the daily-summary work (it names the `loci-daily` skill as
   what it did), there is no conversation to summarise — mark its path as
   handled and move on.
3. Find the Loci note ID for this conversation, in this order:
   - First, look the path up in the `transcript_notes` map `loci__daily_summary()`
     returned. If it has an entry, that uid is the note a previous run already
     made for this chat — use it.
   - Otherwise, look for the `uid` returned by a `loci__write_vault` call in this
     transcript — the conversation note THIS chat created. Use it ONLY when this
     chat created the note with `loci__write_vault`. A `uid` from a
     `loci__patch_vault` result, or a note another chat created, is NOT this
     chat's note: treat it as no ID (step 5) and make a fresh conversation note.
4. If you have an ID (from the map or the transcript), call
   `loci__read_vault(path=<uid>)` and confirm the note's `type` is `conversation`.
   If it is, update that same note with the session's new decisions, promises and
   changes of subject, with `loci__patch_vault(path=<uid>, updates={...})`. One
   note per conversation: never save a second one. If the note's `type` is not
   `conversation`, treat it as no ID (step 5): never write a conversation summary
   into a note of another type.
5. If you find no ID (or the note is not a `conversation`), save a new
   `conversation` note with `loci__write_vault`, then add a review item to its
   `needs_user_review`: a `duplicate` item ONLY when a similar conversation note
   already exists — point the item's `uid` at that similar note's uid (the note
   may already exist under a different ID). When no similar note exists, add a
   `node` item (or no item) instead: never add a `duplicate` item with no uid —
   the linter flags it.
6. When this run created or updated the note for this transcript, record it with
   `loci__record_transcript_note(path=<path>, uid=<note uid>)` so a later run
   reuses the same note instead of making another.

Saving here follows the usual rules (Step 5): a `conversation` saves
automatically unless the user's settings say otherwise.

Collect the path of each transcript as you finish with it, processed or skipped.
After every path in `queued_transcripts` has been handled, call
`loci__clear_session_queue(paths=[...], as_of=<read_at>)` with that list, where
`<read_at>` is the `read_at` value `loci__daily_summary()` returned — and only
then. Never clear the queue before or between transcripts: if the run fails
partway, the queue still holds the transcripts you have not processed, so a later
run picks them up. The `as_of` keeps a transcript that was recorded again while
the run was in flight, so the next run picks it up too. `loci__daily_summary`
only reads the queue; it never clears it.

---

## Step 4 — Apply the stored edits

Call `loci__apply_stored_edits()`. It applies the edits the user stored in the
web app, correctly, as one commit per edit group: it reuses or creates ONE node
of the target's kind per name and re-points the old relation edges, patches a
type change, and resolves each review item it applies. These are decisions the
user already stored, so it needs no `user_confirmed`.

Look at each entry it returns under `unapplied` and act on its `edit`, which says
what kind of edit it is:

- Only an entry whose `edit` is a STRING is a stored text edit: apply it by
  changing the FIELD the edit names, not only the note's body — "move it to
  Monday" sets `due_date`, "mark it done" sets `status: done`, a new title sets
  `title` — with `loci__patch_vault`, then clear its review item with
  `loci__resolve_review_item` (`path=<uid>`, the stored `item`,
  `user_confirmed=true`) — the edit itself is the user's stored "yes". Do NOT
  guess: when the edit cannot be mapped to a concrete field, or it names a date
  that is ambiguous or could resolve wrongly on a late run (a relative date like
  "move it to Monday" whose day has already passed), keep the review item — do
  not patch the note, do not resolve it — and report it in the summary (Step 6).
- An entry whose `edit` is `{"entity": ...}` or `{"type": ...}` is an entity or
  type edit this tool could not apply (ask-first target, ambiguous name, or
  invalid type — its `reason` says which). Keep it: do NOT patch the note, do NOT
  resolve its review item, and report it to the user in the daily summary
  (Step 6) with its `reason`.

Read the note first (`loci__read_vault`) when the stored `item` no longer
matches; pass the item exactly as stored.

---

## Step 5 — Save what you collected

For everything collected from the user's sources (Step 1) or the transcripts
(Step 3), save with the usual rules. Read `loci__read_meta(file="behavior")` to
resolve whether a type saves automatically or asks first:

- Automatic type — save with `loci__write_vault`. When unsure of a link, type or
  possible duplicate, save anyway and record the uncertainty in
  `needs_user_review` rather than asking.
- Ask-first type — if the user is present, call `loci__propose_save` and ask
  them, as before. If the user is away or unavailable (a scheduled run with no
  one to answer), do not call `loci__propose_save` and stall: save the note with
  `loci__write_vault` and pass a `node` review item in `needs_user_review` (in
  `extra_fields`) — the `node` item is the note's own review, so the save goes
  through and the user reviews it later.

---

## 🔒 Safety

Never save passwords, keys or secrets — in any note, from any source. Deletes,
merges and overwrites still need the user's yes, whatever the daily run would
otherwise do. The stored edits in Step 4 are the one exception: the user already
gave that instruction in the web app.

Before Step 3 saves or updates a conversation note for a transcript, check the
transcript for the user's request not to save that chat ("do not save this
chat", "don't save this", or the same in the user's words). If it is present,
save nothing for that transcript — do not create or update a note — and if a
conversation note already exists for that transcript, delete it (the user's
"do not save this chat" is the yes for deleting that one note); report it in the
summary (Step 6) and mark that path as handled so it leaves the queue and does
not come back every run.

---

## Step 6 — Show the summary

Show one short line: what was saved today and how many items wait for review.
Also name any stored edits Step 4 kept (with their `reason`), so the user knows
they still need a decision. Then call `loci__review_list()` and present the list
(the card if the client can show one, otherwise the text). An `archive` entry
asks whether to archive a closed note untouched for 90 days: `Archive` patches
its state to archived, `Keep` writes nothing and the entry stays listed. Then call `loci__record_daily_run(iso=<start time>)` with
the start time you noted in Step 1 to record the run as successful, and stop —
the NEXT run starts after this run's START, not its end, so a Slack message or a
chat that arrived mid-run is not skipped. Do not answer the review questions
yourself; wait for the user's choices and apply them with
`loci__apply_review_answer`.
