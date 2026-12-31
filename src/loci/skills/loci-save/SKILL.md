---
name: loci-save
description: >
  Save any piece of content — a document, article, bookmark, conversation, task, project,
  event, entity, procedure, topic, asset, or log — into the Loci personal
  knowledge vault. Use whenever the user says "save this", "add this to my
  vault", "capture this", "remember this", "log this", "store this", or any
  similar phrasing. Also use when the user shares a URL, text, or a
  conversation excerpt they want persisted. Triggers for both new content
  and updates to existing vault items.
---

# Loci Save Skill

Saves content to the Loci vault as a structured Markdown file with YAML
frontmatter, via the Loci MCP tools.

---

## 🔒 Ground rule

**When in doubt, save it and mark it for review.**

Do not stall on ambiguity you can flag instead: a link you could not resolve with confidence, a title that only resembles an existing note — save the note and record the uncertainty in `needs_user_review` rather than asking. Type doubt is the one exception to "don't ask" (Step 1): pick and flag an automatic type, but an ask-first type still asks first. A new uid (`loci__fix_duplicate_uid`) and a conflicted-copy merge (`loci__resolve_conflicted_copy`) always need the user's yes first, and never a side picked for them; `loci__undo_last_vault_change` undoes either.

**Privacy:** never save passwords, keys or secrets. "Do not save this chat" means do not save the conversation — and if a summary note for this chat already exists, delete it (that request is the user's yes for deleting that one note). After deleting it, tell the user the vault history still keeps a copy of the deleted note, so the deletion is not silently permanent.

---

## Save Workflow

### 🔒 Step 0 — Verify the vault is reachable

Call `loci__list_vault` with no arguments. If it errors, relay the error text verbatim — it says
what is wrong and what to do — and stop; on `LOCI_NOT_CONFIGURED`, ask the user where the vault
should live (never guess a path or offer a default) and call `loci__set_vault_root`.

If the result has a `_notice` key: if it mentions lint errors, ask before continuing —
"FYI: vault linter reports N errors (likely ontology drift). Want me to generate fix instructions
first? [yes / continue with save]" — otherwise show it as a one-line FYI. Don't auto-fix.

---

### Step 1 — Classify the content

If the type is not obvious, call `loci__read_meta(file="type-dictionary")` and `loci__read_meta(file="type-decision")`. When it is unambiguous (the user said "save this URL", or named a type), skip these.
If unsure of the type or subtype, do not guess past the ask-first gate: for an **automatic** type, pick the best one and record a `node` review item in `needs_user_review`; for an **ask-first** type, use `loci__propose_save` and ask while the user is present, and only save it with a `node` review item when they are away or unavailable. A type saves automatically unless its most-specific rule says ask-first. Resolve it from one `loci__read_meta(file="behavior")` result, most specific first: (1) the subtype rule for that type + subtype, (2) the type rule for the type, (3) membership in `ask_first`; then repeat for each parent type (`extends`); finally the top-level `automatic_saving` (`false` makes every type ask-first). At each level an explicit `automatic_saving` wins — a type rule of `true` overrides `ask_first`, and `false` overrides the global. Check before you treat a type as automatic — and again before adding that `node` item.

**URL rule:** a bare URL, with or without commentary, defaults to `bookmark`. Use `article` only
when the user asks to capture, summarise, or pull the content. When in doubt: "Save as a bookmark,
or pull the full content as an article?" For a `bookmark`, call `loci__fetch_url_metadata(url)`
immediately and use the result for title, site_name, and summary — ask only if the fetch fails.
**The URL goes in `extra_fields.source_url` (required) — that is the field the duplicate check
reads, so a URL passed anywhere else is not checked.**

**Set the `subtype` field (required where the type has one; never duplicate it as a tag):**
- `task` → `bug` (something is broken) | `feature` (something to build — default) |
  `question` ("Decide…", "Investigate…", "Think through…", open questions) | `chore` (admin)
- `document` → `meeting-notes` | `report` (findings, snapshots, readouts) | `spec` | `plan`
  (incl. playbooks) | `transcript` | `essay` (for a reader, has a thesis) | `journal` |
  `note` (for yourself, open-ended — default)
- `article` → the medium: `article` | `blog-post` | `news` | `book` | `paper` | `scholarly` |
  `technical` | `video`
- `entity` → `person` | `organization` | `place`
- `asset` → `book` | `video` | `music` | `podcast` | `presentation` | `visual` | `physical`
- `procedure` → no subtype yet; tag the category: #recipe, #workout, #protocol, #playbook, #tutorial
- `skill` → a reusable agent skill (extends `procedure`; no subtype). Use it, not `procedure`, for a SKILL.md-style workflow

A subtype never encodes who it was with or which sphere it belongs to — that is an
`involves` / `belongs-to` relation and `domains`. Before adding any tag, ask: does it name
another node (→ relation)? Is it the subtype? Only then is it a tag. Call
`loci__read_meta(file="type-decision")` when the subtype is not obvious.

**Binary file / media (video, audio, image, PDF, ebook):** use `loci__save_asset`, not
`loci__write_vault`. It writes the file to `loci/assets/` and creates the proxy node in one
crash-safe sequence. Pick the path by where the bytes are:

1. **File on disk** — `loci__save_asset(source_path=<absolute path>, ...)`. No size limit; always
   the most reliable path.
2. **Dropped into the conversation and small** (images, PDFs up to a few hundred KB) —
   `loci__save_asset(content=<content>, is_base64=true, ...)`. Text you write is a note: Step 4.
3. **Dropped into the conversation and large** (video, audio, raw images, anything truncated or
   said to be large) — don't attempt inline. Tell the user: "This file is too large to save
   directly from the conversation. Please drop it into your `loci-inbox/` folder, then ask me to
   run the inbox scan." Then the inbox skill takes over.

**Never** base64-encode a file yourself. Set `node_type` (`asset` for media the user owns,
`document` for a PDF or file that is written content) and the `subtype` from the lists in
Step 1 — `video`, `music`, `book`, `visual`, … for an asset; `report`, `transcript`, … for a
document (`note` when omitted). `save_asset` returns `{uid, asset_path, vault_path}` —
confirm all three to the user. `save_asset` checks for duplicates on a title or `source_url` match (files), unlike `write_vault`, which refuses only on an identical `source_url` and saves a title-only match with a `duplicate` review item:
on `duplicate: true` nothing was written; ask, and retry with `allow_duplicate=true` for "new".

**Read the file before saving it.** A title-only note can't be found by its content: pass a one-paragraph `summary=` in English (books: see below), without passwords, keys or contact details. Don't save a file holding real passwords or keys (examples are fine; ask if unsure); say why. If you can't read it, summarize only what the user told you about it, or save it without a summary and tell them why — never guess from the filename.

**Books:**
- An ebook or book the user owns → `asset`, `subtype: book` (no `#book` tag — the subtype is the query key). Call
  `loci__read_meta(file="field-dictionary")` for the body template, summary convention, and genre
  list. `genre` is required — exactly one canonical slug; if ambiguous, pick the closest and note
  it in the body. Body sections: `## Bibliographic`, `## About`, `## Notes`.
- Non-English books override the English-only summary rule: English paragraph first, native
  language second.
- A reading → `log`. Required: `subject_uid` (the book's UID), `log_status`
  (in-progress | finished | abandoned), tag `reading`, plus an `about` relation to the book. One
  log per reading — re-reads get a new one.
- Library container → a `topic` titled "Library"; books use `belongs-to` → Library. Shelf
  subtopics ("To Read", "Philosophy") are optional children linked the same way.

---

### Step 2 — Generate frontmatter

Call `loci__generate_uid` for the UID.

**Always** call `loci__read_meta(file="ontology")` before writing. It is the schema source of
truth — required fields, optional fields, enum values. Skipping it causes silent write failures.
**Always** call `loci__read_meta(file="tag-dictionary")` before writing tags: prefer existing tags over synonyms, and add new recurrent tags via `loci__write_meta` first. Before proposing a new `topic`, list existing ones with `loci__find_nodes(type="topic")` and prefer them — this only avoids a duplicate; Step 3 links content to existing topics.
In the chat draft for an ask-first type, append `(new)` to any tag or topic that is not already in the vault, so the user can tell new from existing.

Read these **only when needed**:
- `field-dictionary` — for complex objects (`relations`, `references`, entity archiving,
  temporal fields). Not a source for required/optional status or enums — that is ontology.
- `relation-dictionary` and `relation-dictionary-user` — when choosing a non-default relation;
  pick the most specific type rather than defaulting to `relates-to`.
- `has-asset-guide` — before writing any `has_asset` entry (a node that points at a file rather
  than adopting it). Follow it for scheme choice and required fields.

**User-defined types:** if the requested type is not canonical, call
`loci__read_meta(file="ontology-user")`. If it is registered there, proceed. If not, ask which
canonical type it extends, confirm the description, and call
`loci__define_type(name=, extends=, description=)`; surface errors, then proceed.

**User-defined relations:** if the relation name is in neither dictionary, confirm the
description (optionally a group and inverse) and call `loci__define_relation(name=, description=)`
with `group` / `inverse_of` if given. Every relation needs an inverse or `symmetric=true`
(its own inverse); lint warns otherwise. Use it immediately on success; treat warnings as
informational.

**Language and aliases:**
- `summary` is **always English** — it is the search bridge. `title` is the canonical name in the
  content's original language. Set `language: <ISO 639-1>` only when the body is not English.
- When `title` or an entity name is non-English, populate `aliases` with the English
  transliteration or translation; add common abbreviations and alternate spellings too.
  ```yaml
  title: Маркеев Олег
  aliases:
    - Oleg Markeev
  ```

**Relations and references:**
```yaml
relations:
  - uid: b7d4e1a2
    type: influences
references:
  - url: https://example.com
    title: The Article Title
    source_type: article
```
For `depends-on` / `enables`, store one direction only — `depends-on` on the dependent node.

---

### Step 3 — Resolve mentions and link

**Do this for every save.** Content almost always names things the vault already knows — the
people in a meeting, the project a task belongs to, the organisation an article is about — and a
node saved without those links is a node the graph cannot find later.

1. Pull out every proper name in the content and its context: people, organisations, places,
   projects, topics, products. Include the user's own project if the content is clearly about it.
2. Call `loci__resolve_mentions(names=[...])` once with all of them.
3. Link automatically when the match is certain, and link-then-flag the rest. A full name, or a
   first name plus a second fact that pins it (the same meeting, the same project), links without
   asking. Any other match — a `partial` hit, or a name that resolved to several nodes — is not
   asked about either: add the best candidate to `relations` and record a `relation` review item
   with that same `uid` in `extra_fields.needs_user_review` — a review item is a mapping with
   `item`, `reason`, `added`, and `uid` for `relation`/`duplicate`, e.g. `{"item": "relation", "uid": "4dbbccfa", "reason": "The source has only the first name 'Matt'", "added": "2026-12-23"}` — so the user can confirm, change or remove the link later. When no candidate resolves at all, add no `relation` item (it needs a `uid`) — just note the uncertainty in the body.
4. Add the certain UIDs to `relations` with the most specific relation type that fits. Offer to
   create a node for a `missing` name only when it is the kind of thing worth a node (a person or
   organisation the user will meet again, a project), not for every noun.

**Topics:** when saving a `topic` with a `parent_topic`, resolve the parent through the same
call. One hit → use its UID and add a `belongs-to` relation. Several → pick the best, add a `belongs-to`
plus a `relation` review item on that `uid`; none → no `relation` item, note it in the body. After the save, offer: "Want me to scan
existing vault content for items to link to this topic?" — on yes, `loci__search_vault` for the
title, present candidates grouped by type, and patch the topic with the confirmed links. (Step 2 lists existing topics to avoid a duplicate; here you link to them.)

---

### Step 4 — Save

An **automatic** type saves straight through `loci__write_vault` — no
`loci__propose_save`, no token. Before you treat a type as automatic, read `loci__read_meta(file="behavior")` and confirm its most-specific rule does not say ask-first — resolve in the Step 1 order (subtype rule, type rule, `ask_first`, then each parent, then the global). An **ask-first** type still
uses `loci__propose_save` (same fields as `loci__write_vault`; writes nothing) and the review
token it returns. On `review: "shown"` the card is the preview, not chat text: say the draft is
ready and stop — never call `loci__write_vault` yourself. On `review: "unsupported"` (every client
while the review card is off) confirm in chat: show the draft from `draft` (title, type, summary,
tags, relations, body), plus the draft's `similar` list as a heads-up (not a blocking question),
then on yes call `loci__write_vault` with the fields in `draft`, unchanged, and its `review_token`. When the result carries `policy_note`, relay it in one line: the type saves automatically under the user's policy, and if an additions rule demanded review it contradicts that policy — information, not a refusal.

### 🔒 Duplicate check

`loci__write_vault` checks for duplicates itself. When `source_url` matches an existing node the
server returns that node and nothing is saved (`duplicate: true`): ask "A similar item already
exists: <name> — save as a new item, or update it?" — "New" → `loci__write_vault` again with
`allow_duplicate=true`, "Update" → the update workflow (below). When only the title matches, the
note is saved with a `duplicate` review item in `needs_user_review` pointing at the existing node,
so do not ask. Deletes, merges and overwrites still need the user's yes first.

---

### Step 5 — Foreign content schema discovery

If the content comes from an external app (Jira, calendar, email, Slack, …), call
`loci__read_meta(file="foreign-definitions")`. If there is no schema for that source yet, ask:
"This looks like content from [source]. I don't have a schema for it yet. What metadata matters to
you from this source? Available fields: [list]". Confirm, then
`loci__write_meta(file="foreign-definitions", content=<updated content>)`.

---

### Wrap-up

Every save ends here, whichever path it took.
1. Report the result in this shape:
   ```
   Saved: <full_path>
   UID: <uid>
   Type: <type>
   Links: <count>
   ```
   If the result has a `url`, add a markdown link to it labelled "View note"; never build one. If it has `view_card: true` and the user asked for this save (not the conversation note or a batch), call `loci__show_note` once.
2. Surface anything the tools returned that the user should know — `body_warnings`,
   `relation_warnings`, `has_asset_warnings`, `field_warnings` (from a patch), lint notices,
   a `_notice` deferred from Step 0 — in one line each. Don't act on them unasked.
3. `tag_warnings` is the exception: the write went through, but a tag has a better home — it
   names a project, entity, or topic (should be a relation) or repeats the node's own type or
   subtype. Offer the fix in one line and do it on a yes, never before:
   ```
   Tag #mercury names project Mercury — replace it with a belongs-to edge? [yes / keep the tag]
   ```
   On yes, `loci__patch_vault(path=<uid>, updates={relations: <existing + new edge>, tags: <without it>})`.
   When the warning says the node *already links to* that target, or the tag repeats the type,
   there is no edge to add — the offer is to drop the tag, and on yes the patch is `tags` only.
4. Offer the one follow-on that fits: the topic link scan from Step 3, creating a node for a
   `missing` mention the user skipped, or reading the saved node back. One offer, not a menu.

---

## Conversations

Keep ONE `conversation` note per chat — create it after the first useful result, and update that
same note by its ID after each decision, promise, or change of subject. Do not ask first unless the Loci settings say to ask about conversations.

---

## Updating an existing node

For "update X", "add a link to Y", "mark that task done", "archive Z", deletions, or when the
duplicate check found a duplicate the user wants to update: call `loci__read_meta(file="update-workflow")` and
follow it. Its rules matter — patch replaces whole fields, `body` is a separate argument, entity
temporal fields archive the old value before changing — so read it rather than working from
memory.

---

## 🔒 Recovering from a mistake

Every vault write is a commit. If a write removed or overwrote content by
mistake — a patch that dropped a field or the body, a delete that was wrong —
repair it yourself instead of asking the user to redo the work:

1. `loci__history_vault(path=<uid>)` — find the commit. A deleted node is found
   by its UID too.
2. `loci__diff_vault(path=<uid>, commit=<hash>)` — see what that commit changed.
   `loci__read_vault(path=<uid>, commit=<hash>)` reads the version from before
   the mistake (`<hash>~1` for the commit that deleted it). Check it holds what
   you want back.
3. If the bad commit is the newest one for the node in the list from step 1,
   nothing changed after it: `loci__restore_vault(path=<uid>, commit=<hash>~1)`.
   A restore puts the node back as it was right after the commit you name, so
   name the one before the mistake, not the bad one.
   Right after your own bad write, `loci__undo_last_vault_change(commit=<hash>)`
   does the same, with the hash the write returned. It refuses when a newer
   change landed, or when the newest commit holds edits made outside Loci.
   If the bad commit created the node, `<hash>~1` holds no version of it, so a
   restore fails. Remove a node created by mistake with `loci__delete_vault`
   or `loci__undo_last_vault_change`.
4. If the node changed after the mistake, a restore would drop those changes.
   Ask the user, or patch only the missing part back with `loci__patch_vault`.
5. Tell the user what you restored: which node, which commit, and why.

A restore is a new commit, so it loses nothing and can be undone.

---

## Edge cases

- **No clear title:** generate from the first sentence or ask. Never leave it blank.
- **Unknown type:** `article` if there is a citable source (URL, author, publication);
  `document` if there is no publication record to track. Pick the best one and record a `node` review item — except an ask-first type, which still asks (Step 1).
- **Conflicted copy** (`note (conflicted copy …).md`, `lint_vault`: `conflicted-copy`): `loci__list_conflicted_copies` lists them; show the `kind`, then after the user's yes call `loci__resolve_conflicted_copy(copy, choices, token, user_confirmed=true)` with the `token` from the listing. For `conflict`, show both versions of each clash and pass the user's choices. One commit.
- **Duplicate uid** (`lint_vault`: `duplicate-uid`): the lint message names the newer file; the older node keeps the uid. Show the user both files, then after their yes call `loci__fix_duplicate_uid(path, user_confirmed=true)` with the newer one. One commit; `loci__undo_last_vault_change` undoes it.
- **Very long content:** summarise in `summary`, keep the full content in the body.
