---
name: loci-inbox
description: >
  Process the inbox (the loci-inbox folder): scan staged files, present a plan to the user,
  then execute file ingestion and content processing in batches. Use whenever
  the user says "process my inbox", "clean up staging", "ingest staged files",
  or "what's in my inbox".
---

# Loci Inbox Skill

Processes loci-inbox/ into the vault in two phases: analysis then execution.

---

## 🔒 Step 0 — Check vault reachability

Call `loci__list_vault` with no arguments. If it errors, relay the error text verbatim — it says
what is wrong and what to do — and stop; on `LOCI_NOT_CONFIGURED`, ask the user where the vault
should live (never guess a path or offer a default) and call `loci__set_vault_root`.

---

## Phase 1 — Scan and Present Plan

### Step 1.1 — Check for existing plan

Call `loci__get_inbox_plan()`.

- If `status: approved` or `status: in-progress`: skip to Phase 2 — offer to resume.
- If `status: done`: tell user inbox is empty, show final summary.
- If `status: no-plan` or `status: pending`: proceed with scan.

### Step 1.2 — Scan

Call `loci__scan_inbox()`.

### Step 1.3 — Present to user

Present a summary:

```
Inbox scan complete:
  Files (auto-ingest):   243 ebooks, PDFs + files over 1MB → asset nodes (~5 runs of 50)
  Content (manual):       44 notes/articles → document/article nodes (~5 runs of 10)

Estimated: multiple sessions. File ingestion is automatic; content items need
your review per batch.

Approve plan and start? [yes / adjust budget / cancel]
```

PDFs are binary, so they always go to the file batch as asset nodes. Text files over 1MB
also go to the file batch: content extraction reads a file as text, and pulling a file that
large into the model is what makes `loci__get_inbox_content_batch` hang.

### Step 1.4 — Approve

Call `loci__approve_inbox_plan()`.

---

## Phase 2 — Execution

Offer two passes per session: files pass and content pass. User can choose either or both.

### File batch (automated)

Call `loci__execute_inbox_file_batch()`.

Present results:
```
File batch complete:
  ✓ 50 books ingested
  ✗  2 failed: [list errors]
  ≈  1 already in vault: dune.epub — matches "Dune" (a1b2c3d4)
  → 193 remaining (~4 runs left)

Continue with another file batch? [yes / switch to content / stop]
```

Items under `duplicates` were not saved — the vault already has a node with that title. Their
inbox files are kept and the plan parks them as `duplicate`, which keeps the plan open until
the user decides. For each, ask: skip it → `loci__update_inbox_item(path=..., status="skipped")`;
or save a second copy → `loci__update_inbox_item(path=..., status="pending", allow_duplicate=true)`
and the next file batch saves it. Never re-queue without asking.

The file batch saves notes without a summary. Tell the user, and offer to read each file
(`loci__resolve_asset(uid)` gives its path) and add one with `loci__patch_vault`: one English paragraph
(a non-English book adds one in its own language), no passwords, keys or contact details. If a file
turns out to hold real passwords or keys, don't summarize it: tell the user which one and
that removing it means deleting both the note and the file at that path. If you can't read a file, leave it without
a summary and say so — never guess from the filename.

### Content batch (agent-assisted)

Call `loci__get_inbox_content_batch()`.

For each item returned:
1. Read the content
2. Classify (type, tags, summary) using loci-save skill logic (Steps 1-2 of loci-save)
3. Call `loci__resolve_mentions` with the names in the content and follow loci-save for
   links and review items (loci-save Steps 3–4): link confirmed hits and record uncertain
   matches as `relation` review items in the note's `needs_user_review` — do not ask the
   user about them now
4. Call `loci__write_vault` to save the node. If it returns `duplicate: true`, nothing was
   written: ask whether to update the existing node or save anyway (`allow_duplicate=true`).
   If it is refused as needing review (a restart, or a long plan), call
   `loci__get_inbox_content_batch()` again: for an approved plan it reopens the batch window.
5. Call `loci__update_inbox_item(path=..., status="done", uid=<uid>)`

Present a summary after each batch:
```
Content batch complete:
  ✓ 10 items processed
  → 34 remaining (~4 runs left)

Continue with another content batch? [yes / switch to files / stop]
```

---

## Wrap-up

Every session ends here, whether the user stopped after one batch or the plan reached `done`.

1. Show the running totals: processed, failed (with the errors), parked as duplicate (with the
   existing node each matched), remaining, and the estimated runs left.
2. Surface anything the tools returned that the user should know — write warnings, a `_notice`
   from Step 0 — in one line each.
3. `tag_warnings` from `loci__write_vault` are collected across the session, not reported per
   item. List each distinct warning once with the nodes it applies to, and offer the fix —
   replace the tag with the named relation, or drop a tag that repeats the type or subtype — in
   one line. Apply it only on a yes, via `loci__patch_vault` per node.
4. Offer the one follow-on that fits: the next batch of the same kind, switching to the other
   pass, or — when the plan is done — a `loci__lint_vault` run over what was ingested.

---

## 🔒 General rules

- Never put passwords, keys or contact details in a summary.
- Never execute without an approved plan.
- Always show batch results before offering to continue — never auto-chain without user confirmation.
- If a file batch has >20% failures, stop and surface errors before continuing.
- Content items: use the same classification rules as loci-save skill Step 1.
- If vault is unreachable mid-execution, stop immediately and tell user to check the server.
