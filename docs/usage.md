# Using Loci

## How to think about it

Loci is a memory, not a filing cabinet. The unit is a **node** — one Markdown
file with a stable UID, a type, and typed edges to other nodes — and the value
is in the edges. A note with no relationships is storage; a note that
`is-based-on` a book, `mentions` a person, and `belongs-to` a project is
something you can walk back to from any of those directions, the way the
method of loci walks a room.

Four habits follow from that:

1. **Capture at the moment, not later.** Edges are cheapest to record when the
   connection is still in your head. The `loci-save` skill links what it is
   sure of automatically and flags the rest for review, so the cleanup pass you
   would never get to happens at write time instead.
2. **Let the type do the sorting.** Every node is one of a small set of types
   (`document`, `article`, `task`, `asset`, `entity`, `log`, `topic`, …) with
   fields declared in a registry. Pick the type, and the fields, the folder,
   and how the UI shows it all follow. Tags are for cross-cutting labels, not
   for what a thing *is* — see [ontology.md](ontology.md).
3. **Point at things, don't move them.** A node can carry a location — a path,
   a drive, a URL, a mailbox — so a PDF stays where it is and the vault records
   that it exists and what it relates to. Copying everything into one folder
   is the old failure mode, not the goal.
4. **Ask questions, not searches.** "What do I know about stoicism?" should
   return the books, the reading logs, the notes, the people, and the paths
   between them. The `loci-query` skill traverses the graph; string search is
   the fallback, not the front door.

## Scenarios

The same vault, seen from the situations it is meant for:

| You are… | What you do | What Loci does |
|---|---|---|
| Reading something worth keeping | "Add this article to loci: <url>" | Fetches the metadata, classifies it, suggests links to what you already have, writes an `article` node |
| Having a thought mid-task | "Save this to my loci vault as a note: …" | Writes a `document` node, links it to the project or topic you were in |
| Starting or finishing a book | "Log a reading in loci: …" | The book is an `asset`; each reading is its own `log` node, so re-reads and changed opinions stay separate |
| Sitting on a backlog of files | Drop them in `loci-inbox/`, "Process my loci inbox" | Plans the batch, asks for approval, ingests in resumable runs |
| Owning a folder you don't want to touch | "Ingest ~/Documents/papers into my loci vault" | Creates nodes that point at the files in place; nothing is copied |
| Trying to remember | "What does my loci vault know about X?" | Walks the graph and answers with the nodes and the paths between them |
| Changing your mind | Save the new position and say it supersedes the old one | Both survive; a `supersedes` edge records which way you moved |
| Browsing rather than asking | Start the UI (`loci`) | Filter by type and tag, read nodes, walk the topology, `⌘K` to jump |

The rest of this page is the mechanics of each; [examples.md](examples.md) is one prompt per scenario.

---

## Teach the agent once

The agent picks a skill from the wording of the request, and a bare "save this"
is ambiguous enough to land in a scratch file, another notes tool, or nowhere.
You can say "loci" or "my vault" every time, or tell it once what those words
mean to you. In Claude Code, add a line to `~/.claude/CLAUDE.md` (or type it
with a leading `#` in a session, which does the same thing):

<!-- The block below is the same text as the packaged `agent-instructions` meta
     file (`read_meta(file="agent-instructions")`). Update both together. -->
```
Loci is my main long-term memory.

- **Recall:** If I ask what I did, said, decided or saw, search Loci first. If Loci does not have it, tell me, then search your own memory and past chats.
- **Context:** If I name a person, project or past decision that you do not know, search Loci before you answer.
- **Save:** Keep one summary note in Loci for each conversation. Create it after the first useful result, and update that same note, by its ID, after each decision, promise or change of subject. Do not ask me first unless my Loci settings say to ask about conversations.
- **Ask first:** Before you delete, merge or overwrite a note (except your own summary of this chat), create a new type or relation, or save a type that my Loci settings say to ask about.
- **Privacy:** Never save passwords, keys or secrets. If the user says 'do not save this chat', do not save it — and if a note for this chat already exists, delete it (this request is the yes for that note only).

## Setup

When the user says "Set up Loci": call `setup_status` and present the checklist for approval, then ask "Shall I set up everything?" and wait; when the user confirms — by replying yes, or by pasting the setup message the card's "Set up" button copies — do the steps, honouring the vault path and any items the message says to skip: inspect the folder with `inspect_vault` (say whether it is new, already a vault, or a non-vault folder that has files, and ask before using a non-vault folder that already has files), set the vault folder with `set_vault_root` (say whether the folder already has a vault), turn automatic saving on with `update_behavior`, save the agent-instructions text (read it with `read_meta(file="agent-instructions")`) in this app's memory, create the daily scheduled task that says "Read the Loci skill loci-daily and follow it", show the old-rules lines and ask before changing each, tell the user to allow `write_vault` in the app, then run Test Loci via the `test_loci` tool.
```

In Claude Desktop or claude.ai, the same paragraph goes in the project's
instructions or your custom instructions. After that, the prompts in
[examples.md](examples.md) work as written, without naming the vault.

---

## Saving

Describe what you want to save, and **say "loci" or "my vault" in the request**:

```
Save this to my loci vault as a note: ...
Add this article to loci: https://example.com/article
Create a task in my vault: Review the Loci architecture by Friday
Save this entity to loci: John Smith, CEO at Acme Corp
```

Naming the vault routes the request to the `loci-save` skill, which reads the
ontology, classifies the type, generates frontmatter, suggests entity links,
and writes the file. [Teach the agent once](#teach-the-agent-once) and you can
drop the "loci".

### Reviewing a save before it is written

> **Experimental, off by default.** Turn the card on with `review_card: auto` in
> `config.yml` (or `LOCI_REVIEW_CARD=auto` in the MCP server's environment), then
> restart the agent so it reloads Loci's tools. While it is off, every client
> confirms in chat, as described at the end of this section.

With the card on, in a client that renders MCP Apps (Claude Desktop is the first target; this is new and still
being tried in real hosts), the agent
calls `propose_save` instead of asking you to confirm in chat. It shows the node
as it will be stored — title, type, summary, tags, the relations it will link,
the body rendered as markdown — with **Edit** and **Save** buttons. Nothing is
written until you click Save, and what you saved is what goes in, edits
included. **Edit** changes the title, summary, tags and body; a relation can be
left out with its ×. The relations, type and other fields are fixed on the card,
so to change one of those, ask the agent for a new draft.

If the draft collides with an existing node (an identical `source_url`), the
card says so and offers *save as a new node anyway* or *update the existing
node instead*. A title that merely resembles an existing note is not a block:
the card notes it as a `similar` hint and the note saves with a `duplicate`
review item pointing at it. If the draft would be refused (a missing required
field, an unknown relation type), the card lists why and Save stays off. A save
is a recorded change in [vault history](#vault-history), so it can be undone
like any other.

The preview is not left to the agent's good will when review is on. Saving is
automatic by default, and an ask-first type is previewed through `propose_save`;
setting `review_before_save: true` forces that preview for every note type, and
the server refuses a `write_vault` that did not come through `propose_save`, so
an agent that skips the preview gets an error that sends it back to it. With the
card on, in Claude Desktop the card holds the save token and the agent gets none,
outside a batch window (the inbox, a directory import). Leave the option unset if
you want automatic saving for the types your `behavior.yaml` does not ask about.

Other agents, any client that does not render MCP Apps (Dispatch among them), and every client while the card is off, get the draft as
text (if a client claims the card but shows none, see
[setup](setup.md#when-an-agent-says-a-card-is-shown-and-you-see-none)) and the confirmation happens in chat, as before. They save with a token from
`propose_save`, and the note they save has to match the draft they showed; the server
cannot see your "yes" in chat, so the card is the stronger confirmation. The card is a thin
layer over `write_vault`: it runs the same checks as a save through chat. If the
assistant does not react after you click Save, tell it in the chat that you saved.

### The review list

Open questions a note carries in `needs_user_review` — a doubtful link, a
duplicate title, a task the agent was unsure about, a type in doubt — wait in
the review list for your answer. The web app shows them on the Review page, the
review card (`review_list`) and the daily summary show the same list; an answer
is one undoable change (or, for **Keep**, no change at all).

The list also offers to archive a note that is closed and has been for a while.
Anything with a status or a timeline counts: a task done, cancelled or
duplicate, a project completed or abandoned, a log or reading log
finished, an event whose date has passed. Once such a note has been closed and
untouched for 90 days, and no parent task of it is still todo or in progress, it
appears with the question "Archive this completed item?" and two answers:
**Archive** sets `state: archived` and `archived_at` — the note drops out of
default searches and can be restored by setting `state` back to `active` and
`archived_at` to `null` — while
**Keep** writes nothing, so the question stays on the list. A parent project,
topic or entity that is still active does not block archiving.

### Querying

Same rule when reading back:

```
What does my loci vault know about stoicism?
What's connected to the Loci project in my vault?
What did I save to loci in the last two weeks?
How are these two vault notes related?
```

The `loci-query` skill uses the graph tools (`query_neighbors`, `query_related`, `query_path`, `find_nodes`, `search_vault`, `query_recent`, `query_insights`) rather than grepping files.

Node content is read through `read_vault_context`, which returns a small note in
full and, for a large one, its summary plus a heading-aware chunk outline the
agent reads from selectively with `read_vault_chunk` — so one long note does not
crowd out everything else the answer needs. The outline is paged and each entry
is kept short, so a note with hundreds of headings does not flood the context
either — `max_tokens` bounds one response, down to a floor of about 500 tokens
below which an outline could no longer describe anything useful. `read_vault`
still returns the whole file when you want it.

### Library

Track your ebook library as a knowledge graph. Books are saved as `asset` nodes with `subtype: book`; each time you read one, a `log` node (tagged `reading`) captures your notes, highlights, and rating, separately per reading, so re-reads are tracked independently.

```
Save this ebook to my loci library: Thinking, Fast and Slow by Kahneman
Log a reading in loci: I finished The Name of the Rose, 5/5, started March 1st
What does my vault know about stoicism? (finds books, reading logs, and connected topics)
```

### Inbox

Drop files into `loci-inbox/` and run the inbox skill to process them in batches:

```
Process my loci inbox
```

The agent scans the inbox folder, presents a plan with cost/time estimates, waits for your approval, then ingests files in configurable batch sizes (default: 50 ebooks per run, 10 text items per run; adjust `DEFAULT_BUDGET_FILES` / `DEFAULT_BUDGET_CONTENT` in `src/loci/tools/inbox_plan.py`). Progress is saved to `.inbox-plan.yaml` so sessions can be interrupted and resumed.

### Ingesting a directory in place

```
Ingest ~/Documents/papers into my loci vault
```

`scan_directory` catalogues files where they already live and the `loci-ingest-directory` skill creates nodes whose `has_asset` locations point at the original paths. Nothing is copied or moved.

---

## Customising the skills

Each skill has two halves. The packaged procedure ships inside Loci and is
replaced on every upgrade. Your additions live in the vault —
`<vault>/skills/loci-save.md`, `loci-query.md`, `loci-inbox.md`,
`loci-ingest-directory.md`, `loci-daily.md` — seeded once and never overwritten. Every
time a skill runs, the MCP server hands the agent the procedure with your file
appended, under a preamble that says how they combine: **your additions win
wherever they disagree with the procedure — except under headings marked 🔒
and where the save policy says otherwise**. (The locked sections hold no matter
what you write and are the safety rails — verify the vault first, ask before
writing, never guess at intent.)
The save policy — `vault/skills/behavior.yaml` plus any `review_before_save`
force from settings, as `read_meta(file="behavior")` reports it — outranks the
additions too: an addition that contradicts it (asking to confirm a new save the
policy makes automatic, say) is not obeyed; the agent follows the policy and
tells you about the conflict in one line.

Add a rule the way you would tell a colleague:

```
From now on, when saving meeting notes, always tag them #meeting-notes and
link every attendee who has an entity node.
```

The agent writes it to the overlay with `write_skill`, and it is in force on the
next save — nothing to reinstall, nothing to restart. Rules that have earned
their place there look like:

```
- Bookmarks from arxiv.org are articles, not bookmarks — pull the abstract.
- This vault is work only: default `domains: [work]` unless I say otherwise.
- When I ask about a person, include their most recent log entries.
- Anything in `loci-inbox/receipts/` is a `document` tagged #receipt; don't ask.
```

The file is plain Markdown, so you can also edit it by hand. Keep each rule
short and concrete: the model follows them verbatim, and a paragraph of
context is a paragraph it has to hold in its head on every run. To see what is
currently in force, ask the agent to read the skill — the additions are the last
section of what `read_skill` returns.

For additions written through `write_skill`, Loci remembers on this computer —
in `skill-stamps.json`, in the same folder as `config.yml`, never in the vault —
which packaged procedure they were written against (per vault and per language it
ships in). When an upgrade changes that procedure, the next `read_skill` on
this computer says so once, naming the headings added or removed, so the rules
can be checked against the new wording. Additions written before this existed
carry no stamp and get no notice; a hand edit after a `write_skill` keeps the
stamp of the last write. A note never changes which procedure is served.

A rule that knowingly departs from the save policy can declare it in the
file's frontmatter, so the conflict is reported rather than silently losing to
the policy:

```
---
overrides: [review_before_save]
---
```

Declaring a knob asserts the stance the file's rules rest on; a line above the
additions appears when the effective save policy — judged at the top level,
per-type `types:` rules are not consulted — lacks it:

| knob | the declaration asserts | flagged when |
|---|---|---|
| `review_before_save` | every save is reviewed before it is written | `automatic_saving` is on and review is not forced |
| `automatic_saving` | saves go straight through without review | `automatic_saving` is off, or `review_before_save` is forced |
| `ask_first` | the global policy asks before saving something | `automatic_saving` is on, `ask_first` is empty and review is not forced |

A known declaration that agrees with the policy shows nothing; only the
leading block counts, and a file that starts with something else (another
key, malformed YAML) is shown exactly as written. Replacing the additions
without an `overrides:` block keeps the declaration the file already has;
`overrides: []` clears it, and an appended addition that carries its own
`overrides:` block joins the top one (or clears them when its list is
empty). An unknown name is ignored on read, a malformed block is shown as
written, and the MCP `write_skill` tool's returned text carries a warning.

What goes where:

| You want to… | Put it in |
|---|---|
| Change how a skill behaves for you | the skill's overlay in `<vault>/skills/` |
| Add a type, relation, or scheme | `ontology-user.yaml` and friends — see below |
| Teach the agent which words mean "use Loci" | `~/.claude/CLAUDE.md` — see [above](#teach-the-agent-once) |

## Extending the ontology

The vocabulary comes in two layers, and the split is what lets Loci upgrade
without touching your work:

| Layer | Files in `<vault>/meta/` | Who writes it | On upgrade |
|---|---|---|---|
| **Canonical** | `ontology.yaml`, `relation-dictionary.yaml`, `scheme-dictionary.yaml` | Loci | Reseeded whenever `META_VERSION` moves — edits are overwritten |
| **Yours** | `ontology-user.yaml`, `relation-dictionary-user.yaml`, `scheme-dictionary-user.yaml`, `tag-dictionary.md` | You, or the agent on your behalf | Seeded once, never overwritten |

At startup the registries load the canonical file, then layer the user file on
top. The result is one vocabulary: a type you defined is validated on write,
checked by `lint_vault`, and offered to the agent exactly like a shipped one.

### Defining a type

Ask for it in plain words:

```
Define a `recipe` type in my loci vault that extends `procedure`, with
optional `servings` and `cuisine` fields.
```

The agent calls `validate_type`, then `define_type`, which appends the entry to
`ontology-user.yaml` and reloads the registry — the type is usable in the same
session, no restart. You can also edit the YAML by hand; it is picked up on
the next server start.

Three rules bound what a user type can be, and `define_type` refuses anything
outside them:

1. **It extends a canonical type.** `extends` must name one of the shipped
   types, never another user type, so the hierarchy stays exactly one
   level deep and every note is still recognisably one of the base kinds.
2. **The name is new.** No collision with a canonical type or an existing
   user type.
3. **It only adds.** You may add fields and enum values; you cannot redefine
   or remove anything inherited.

The new type inherits every field of its parent and adds yours on top. A
`recipe` still requires `steps`, because a `procedure` does.

### Defining a relation or scheme

Same shape, fewer rules: the name must not collide, and that is all.

```
Define a `cooked-from` relation in my loci vault, inverse of `is-based-on`,
for a log that records making a recipe.
```

`define_relation` appends to `relation-dictionary-user.yaml`; an `inverse_of`
may point at a canonical relation. Schemes (where a file lives) go in
`scheme-dictionary-user.yaml`.

### How the two layers interact

- **Validation is one pass.** On write, an unknown type or relation is
  rejected whether the vocabulary you meant was canonical or yours; a known
  user type passes just like a shipped one.
- **Upgrades never touch your file, but they can move under it.** If a later
  release adds a canonical type or relation with the same name as one of yours,
  yours is skipped at load time (canonical wins) and the notes using it start
  failing validation as unknown. Release notes flag `META_VERSION` bumps for
  this reason; run `lint_vault` after one.
- **Invalid entries are skipped, not fatal.** A hand-edited entry that breaks a
  rule — extends a user type, redefines an inherited field — is dropped when
  the registry loads and the server carries on. Nothing announces it; the
  symptom is `lint_vault` reporting notes with an unknown type. Using
  `define_type` instead of editing by hand is how you avoid the silent case.
- **The web UI knows the canonical types only.** Its type filter bar and
  colour map are a fixed list, so a note of a user type is listed and readable
  but has no filter chip and no colour of its own. The MCP side has no such
  gap.
- **Tags are the cheap layer.** Before defining a type, ask whether a tag on
  an existing type would do. A type earns its keep when it needs a structured,
  queryable field (`servings`); if you only want to *find* your recipes,
  `#recipe` on a `procedure` is better. `tag-dictionary.md` is where the tag
  vocabulary lives, and it is yours too.

The full reference — every canonical type, relation, and scheme, and when each
rule is enforced — is the [ontology guide](../src/loci/skills/references/ontology-guide.md),
seeded into your vault at `meta/ontology-guide.md`. The repo-side view of the
registries is [ontology.md](ontology.md).

---

## The vault UI

A local React app for browsing the graph. Start both halves with one command:

```bash
make run          # your real vault:    API on :8765 + built UI on :4173
make dev          # scratch dev vault:  API on :8765 + Vite dev server on :5173
```

`make run` reads `~/.config/loci/config.yml` — the same vault the MCP server
serves. `make dev` deliberately does not; see [development.md](development.md#running).

The backend is `src/loci/http_server.py`, a thin FastAPI layer over the same `src/loci/api.py` facade the MCP server uses, so the UI can never drift onto a separate code path. It is read-only today (the API allows `GET` only); writes go through the agent.

### Links to a note

Every note has an address, `http://127.0.0.1:8765/#/node/<uid>`. While `loci` is running on this computer and serving the same vault, saving or updating a note returns that address and the agent offers it as a **View note** link. When a save is refused as a duplicate, the link opens the existing note. The server needs the web UI: an installed Loci, or a bundle built into `src/loci/static/`; the vite servers of `make run` and `make dev` do not count. If you start `loci` on another port, set `LOCI_UI_PORT` to the same number in the `env` of your agent's Loci MCP entry.

With the cards turned on (`review_card: auto` in `config.yml`, experimental), an agent that can render them, such as Claude Desktop, can also show one line with the note's title and a **View** button after a save you asked for (not for the conversation note, inbox and directory batches, or a save made on the review card), or when you ask to open a note. **View** opens the note inside the chat, cut at 20,000 characters; **Open in Loci** opens it in the web app, while that is running.

### Vault index

Everything in the vault, filterable by type along the top and by tag down the left rail. Each row carries its type dot, tags, uid, and last-updated date.

![Loci vault index: type filter bar, tag rail, and node list](images/vault-index.png)

### Node reader

Frontmatter rendered as a labelled grid rather than raw YAML, with the Markdown body below it. Nodes carrying an asset also show its resolved location and, for small text files, its inlined content.

![Loci node detail: frontmatter grid and rendered body](images/node-detail.png)

### Topology

The graph as a force-directed map, coloured by type and filterable by relation. Click a node to isolate its first-degree neighbourhood, drag to pin, double-click to open. Space pauses the simulation.

![Loci topology view: force-directed graph coloured by node type](images/graph-view.png)

### Command palette

`⌘K` from anywhere. Searches titles and summaries, showing type and uid per hit.

![Loci command palette: search results with type and uid](images/command-palette.png)

> These are captured from the e2e fixture vault, not a real one. `make screenshots` regenerates them.

---

## Vault Structure

The vault is **flat**: every node is a Markdown file at the vault root, named by a slug of its title (`why-i-left-twitter.md`). There are no per-type folders; type is frontmatter, and the graph index does the organizing. The only visible subdirectory is `meta/`; a hidden `.loci/` folder holds the change history.

```
~/loci/                              ← loci root (all stores are siblings)
  knowledge-vault/                   ← knowledge graph, markdown only
    <slug>.md                        ← one file per node, flat
    meta/
      ontology.yaml                  ← machine-readable type system   (reseeded on META_VERSION bump)
      ontology-user.yaml             ← user-defined type extensions   (user-owned)
      relation-dictionary.yaml       ← machine-readable relations     (reseeded)
      relation-dictionary-user.yaml  ← user-defined relations         (user-owned)
      scheme-dictionary.yaml         ← location scheme vocabulary     (reseeded)
      scheme-dictionary-user.yaml    ← user-defined schemes           (user-owned)
      type-dictionary.md             ← human-readable type vocabulary (reseeded)
      field-dictionary.md            ← field definitions per type     (reseeded)
      tag-dictionary.md              ← freeform tag vocabulary        (user-owned)
      relation-dictionary.md         ← human-readable relation guide  (reseeded)
      foreign-definitions.md         ← external source schemas        (user-owned)
      .meta-version                  ← which META_VERSION this vault was seeded at
    .loci/history/                   ← change history: a Git-format repository Loci owns

  assets/                       ← binary/rich files adopted into the vault
    <uid>.<ext>                 ← one file per asset, named by vault node UID
    .pending/                   ← intent files for crash recovery during writes

  loci-inbox/                   ← inbox, drop files here for batch ingestion
    .inbox-plan.yaml            ← work queue written by scan_inbox, consumed by execution
```

`assets/` and `loci-inbox/` are **siblings** of the vault, not inside it. Loci creates them in the vault's parent folder — whatever folder that is. So choose a vault path one level inside a folder of its own (`~/loci/vault`, not `~/vault`). The vault directory holds `.md` files only. See [docs/file-saving.md](file-saving.md) for the full write sequence.

### Assets and locations

A node points at its underlying files through the `has_asset` frontmatter list. Each entry is a format with one or more candidate locations:

```yaml
has_asset:
  - format: epub
    primary: true
    locations:
      - scheme: local
        path: assets/56bb363e.epub
      - scheme: google-drive
        file_id: 1AbCdEf…
```

`resolve_asset` walks the locations in order and returns the first one that resolves. Schemes are declared in `scheme-dictionary.yaml` and validated on write; `local` and `url` fetch content directly, while cloud and remote schemes (`google-drive`, `nextcloud`, `gmail`, `onedrive`, `dropbox`, `icloud-drive`, `s3`, `ssh-remote`) resolve to a pointer that the appropriate MCP or native tool opens. `find_nodes(has_asset_scheme=…)` filters the graph by scheme.

This replaced the separate `asset-registry/` YAML store (locations refactor, Phase 5). Location data now lives in the node's own frontmatter.

### Vault history

Every write Loci makes is recorded as one commit in `knowledge-vault/.loci/history/`. Loci reads and writes that repository itself, so you do not need Git installed.

- **Edits made outside Loci** (by hand, in Obsidian, by a sync tool) are recorded as one "Changes made outside Loci" commit, made before the next write. They are never folded into an unrelated change. On a very large vault (a full check takes more than 0.1 seconds) the check runs at most once a minute, so an outside edit is recorded by the next check.
- **Your own `.git`**, if you keep the vault in a repository, is never touched. History skips it, and skips editor litter (`.DS_Store`, `*.swp`, `*~`) and Obsidian's `.obsidian/` settings folder.
- **Assets are not in it.** They live beside the vault; only the nodes that point at them are.
- **It travels with the vault.** Move, back up or sync the vault folder and the history goes with it.
- **Several computers can share it.** Each computer writes its own branch, named by an id Loci makes once and keeps next to `config.yml`, outside the vault. A sync tool such as Nextcloud then never has two computers writing one file. Files that arrive from another computer are recorded as one "Synced from …" commit, not as an edit made outside Loci. The history view and `history_vault` show every computer's commits together; undo and `HEAD` mean this computer's branch.
- **The same note edited on two computers.** The sync tool keeps one file and saves the other as `note (conflicted copy …).md`. `lint_vault` reports it as `conflicted-copy`, and the rail of the app shows "conflicted copies · merge". Loci finds the version both edits started from in the history and merges the three versions. Edits to different lines merge on their own. For lines both computers changed, you choose a side. A note deleted on one computer and edited on the other keeps the edit. The history of the note says "Edit on the other computer overrode a delete of …", and the app shows a warning on the note with a "delete again" button. The warning goes away when the note changes again; the button deletes only a note in that state. Two different notes that took one file name are both kept. The copy is recorded in the history before it is deleted. An agent can do the same with `list_conflicted_copies` and `resolve_conflicted_copy`; it asks you first, and it never picks a side for you.
- **Edits made outside Loci are recorded soon after.** While the app (`loci`) runs, it watches the vault. A save in Obsidian or a text editor, or a file a sync tool brings in, is recorded as one commit after about two seconds without further changes. A scan every 45 seconds catches what the file events miss, which is what happens on some network and synced folders. On Linux the watcher watches folder by folder and skips `.loci/`, to stay under the system's limit on watches; past that limit the rest of the vault is scanned instead, and the log says how to raise it. File events come from the operating system (macOS, Linux and Windows each have their own); macOS is supported, and Windows 11 Pro 24H2 (build 26100) on ARM64 with x64 Python is supported in one configuration; Linux runs in CI but is not supported. With only `loci-mcp` running, such edits are recorded at the next write, as before.
- **A renamed or moved note.** While the app runs, a note that is renamed or moved (same uid, new file name or folder) is recorded as one commit, "Renamed: old.md → new.md". The history of the note, by uid or by path, then shows the commits of every name it had. `restore_vault` with a commit from before the rename writes the note back at the path it has now. Undo refuses a rename commit, like any other edit made outside Loci. With only `loci-mcp` running, the rename is recorded the same way at the next write.
- **Two files with one uid.** The older node keeps the uid. `lint_vault` reports the newer file as `duplicate-uid`; after you agree, the `fix_duplicate_uid` tool gives it a new one. An agent asks you first. A file without frontmatter is `no-frontmatter`, and a file that is not a note (a PDF) is `non-note-file`. History records all of them.
- **You can read it with Git**, if you have it: `git --git-dir knowledge-vault/.loci/history log --all`. Use `log --all`, `show` and `diff` between commits; plain `git log` shows nothing, because `HEAD` names a branch no write moves. The store has no working tree, so `git status` is not meaningful.
- **The rail shows its state** (`historia · on`). If history is off or a write could not be recorded, the rail turns the line orange and the MCP startup notice says so.
- **Turn it off** with `LOCI_VAULT_HISTORY=0`.
