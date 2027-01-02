# Browser E2E Suite

Playwright (Python binding) driving the real React app against a real FastAPI
backend and a real vault. No mocks — if these pass, the stack works.

## Running

```bash
make e2e-install     # once: downloads the Chromium binary
make test            # everything: unit + e2e
make test-e2e        # browser suite only
make test-fast       # unit only — no Node, no browser needed
```

Debugging:

```bash
uv run pytest tests/e2e/ --headed          # watch the browser
uv run pytest tests/e2e/ --slowmo 500      # slow it down
uv run pytest tests/e2e/ --tracing=on      # record traces
npx playwright show-trace test-results/**/trace.zip
```

## How a run works

```
e2e_vault ──► api_server ──► web_server ──► base_url ──► app_page
(temp vault)  (uvicorn)      (vite preview)  (origin)     (loaded page)
```

All server fixtures are **session-scoped** — the vault is built and both
processes start once for the whole run (~5s overhead, then ~1s/test).

1. **`e2e_vault`** copies `../fixtures/vault/` to a temp dir, overlays
   `../fixtures/e2e-overlay/`, writes `assets/e2e-sample.txt` beside the vault,
   and rewrites all dates (see below).
2. **`api_server`** starts uvicorn on an ephemeral port with
   `LOCI_VAULT_ROOT` pointed at that vault. `load_config()`
   (`src/loci/tools/vault_init.py:47`) honours the env var over `config.yml`, so
   your real vault is never touched.
3. **`web_server`** runs `vite build` then `vite preview`, with
   `LOCI_API_URL` set so `app/vite.config.js` proxies `/api` to the API server.
   Preview rather than dev: tests the shipped bundle, no HMR websocket noise.
   It runs vite directly (`node app/node_modules/vite/bin/vite.js`, via
   `vite_command()` in `conftest.py`) — **not** `npm run …`, which would not
   forward signals to vite and would leave it holding the port after teardown.
   Not `node_modules/.bin/vite` either: on Windows that is a shell script
   `subprocess` cannot execute. Missing `node_modules` fails the run rather than skipping it.
   Both servers share one made-up API token (`E2E_API_TOKEN` in `conftest.py`), passed as
   `LOCI_API_TOKEN` to the API and to the UI build (`vite.config.js` reads it). Without it every UI write
   fails with "Missing or invalid API token".
4. **`app_page`** returns a page already loaded and showing node rows.

## Running against a deployment

```bash
LOCI_E2E_BASE_URL=https://loci.example.com uv run pytest tests/e2e/ -m "not fixture_bound"
```

Both server fixtures no-op and the remaining specs run unchanged against that
origin.

**`-m "not fixture_bound"` is required, not optional.** Most of the suite
asserts on the e2e fixture vault — exact counts from `vault_facts.py`, overlay
uids like `e2e00002`, the mnemonic uids the navigation specs open — and none of
that exists on a real deployment. Those specs carry the `fixture_bound` marker:
all of `test_fixture_composition.py`, `test_filtering.py`,
`test_navigation.py`, and `test_frontmatter_parsing.py`, plus
`test_smoke.py::test_overlay_fixtures_present` and
`::test_recent_endpoint_is_populated`.

What is left is genuinely deployment-portable: the error and empty states in
`test_errors.py`, and the smoke specs that derive their expectation from the
API response rather than from a constant.

**When you add a spec that reads `vault_facts` or hardcodes a fixture uid, mark
it `fixture_bound`.**

## Traps

### 1. Dates are rewritten on every run — don't hardcode them

`nx_graph.recent()` filters on `updated_at >= now - 30 days`. The checked-in
fixture vault carries static January 2026 dates, so as real time passes every
node falls outside the window and `/api/nodes/recent` returns `[]` — leaving
the Recent section and the palette's default list permanently empty.

`_freshen_dates()` in `conftest.py` stamps each node `now - N hours`, ordered
by **filename** so the result is deterministic — renaming a fixture file
reshuffles which node is "most recent". `test_smoke.py::
test_recent_endpoint_is_populated` guards it. Hourly steps, not daily: a day per
node capped the vault at 30 nodes and the 31st failed the assert in
`_freshen_dates` rather than anything real.

### 2. Many fixture uids cannot be opened

`api.get()` resolves a bare uid by matching `[0-9a-f]{8}` (`src/loci/api.py:194`).
14 of the 27 base fixture nodes use mnemonic uids with non-hex letters
(`srch0001`, `hub00001`, `spoke001`, `chain001`, `lang0001`, ...), so
`GET /api/nodes/{uid}` 404s and the detail pane stays empty.

**Never open a node with `.first`.** Use a uid from `vault_facts.OPENABLE_UIDS`.
This is a fixture defect, not an app bug — real vaults only contain generated
hex uids. `test_fixture_composition.py` carries a strict xfail documenting it.

### 3. The palette shows recent nodes until search resolves

`CommandPalette.jsx` renders `debouncedQ.length >= 2 ? searchResults :
recentNodes`, with a 150ms debounce. `fill()` returns immediately, so asserting
"a result is visible" passes against the *recent* list without search ever
running — and clicking it races the re-render.

Always wait for the expected uid: `[data-testid='palette-result'][data-uid='…']`.

### 4. Counts live in one place

`vault_facts.py` holds every expected count. `test_fixture_composition.py` is
the canary — change a fixture node and it fails first with a clear diff instead
of five UI specs failing with confusing off-by-N errors. Its docstring has a
one-liner that recomputes the numbers.

The type and tag specs compare the **whole** histogram, not just the keys
already listed, so adding a node with a new type or tag fails here too.

## Selectors

Production code carries `data-testid` on the seams only. The UI leans on
decorative Latin (`praeceptum · command`, `topologia · locorum chartæ`) and
style-driven markup, so text selectors break on every design pass.

| Testid | Where | Extra attributes |
|---|---|---|
| `vault-index` | `VaultIndex.jsx` | — |
| `node-row` | `VaultIndex.jsx` | `data-uid`, `data-state` (active/archived/ghost) |
| `type-filter` | `VaultIndex.jsx` | `data-type`, `data-active` — chips come from `/api/types`, so the set is the registry's |
| `rail-type-group` | `VaultRail.jsx` | one per main type; `data-type`, `data-open` (open only for the selected type) |
| `rail-type` | `VaultRail.jsx` | the group's header button; `data-type`, `data-active` |
| `subtype-strip` | `VaultRail.jsx` | present only inside the open group of a type with subtypes |
| `usertype-strip` / `usertype-filter` | `VaultRail.jsx` | the open group's user-defined types (`data-usertype`, `data-count`); no base-fixture node uses one, so no e2e covers them yet |
| `subtype-filter` | `VaultRail.jsx` | `data-subtype`, `data-active`, `data-count` (count within the current type) |
| `row-subtype` | `VaultIndex.jsx` | the subtype label under a row's type |
| `toggle-ghost`, `toggle-archived` | `VaultIndex.jsx` | `data-active` |
| `index-empty` | `VaultIndex.jsx` | — |
| `rail-row` | `VaultRail.jsx` | `data-rail-id`, `data-active` |
| `rail-count` | `VaultRail.jsx` | `data-count` |
| `app-version` | `VaultRail.jsx` | `data-version`; empty until `/api/health` resolves |
| `history-state` | `VaultRail.jsx` | `data-state` (`on`, `ready`, `off`, `error`); absent until `/api/health` resolves |
| `undo` | `VaultRail.jsx` | `data-step` (`idle`, `confirm`, `done`, `error`) |
| `undo-last`, `undo-confirm`, `undo-cancel`, `undo-dismiss` | `VaultRail.jsx` | the control's buttons, one per step |
| `undo-subject`, `undo-result` | `VaultRail.jsx` | the change about to be undone; the outcome (`data-state` `done` or `error`) |
| `merge-conflicts`, `conflicts-toggle` | `VaultRail.jsx` | the rail's merge control, absent when the vault has no conflicted copy; `data-count` |
| `conflict-item` | `VaultRail.jsx` | one per copy; `data-copy`, `data-kind` (`merged`, `conflict`, `restore`, `keep-both`, `error`) |
| `conflict-clash`, `conflict-pick-a`, `conflict-pick-b`, `conflict-apply` | `VaultRail.jsx` | one clash per pair of changed lines; the two sides (`data-active`); the merge button, disabled until every clash has a side |
| `conflict-name`, `conflict-summary`, `conflict-error` | `VaultRail.jsx` | the note, what merging does, the server's refusal |
| `overridden-delete`, `overridden-delete-text`, `overridden-delete-again`, `overridden-delete-error` | `OverriddenDelete.jsx` | the warning on a note whose delete on another computer lost to an edit; the "delete again" button; the server's refusal. Absent on any other note |
| `lang-switch`, `lang-en`, `lang-ru-RU` | `VaultRail.jsx` | the rail's language switch; each button has `data-active`. The choice is kept in localStorage (`loci_language`) |
| `node-detail` | `NodeDetail.jsx` | `data-uid` |
| `node-detail-empty` | `NodeDetail.jsx` | shown while the node query is loading |
| `node-detail-missing` | `NodeDetail.jsx` | a `#/node/<uid>` address with no note behind it |
| `node-title`, `node-body`, `node-frontmatter`, `node-back` | `NodeDetail.jsx` | — |
| `corner` | `Corners.jsx` | `data-corner` (`tl`/`tr`/`bl`/`br`) — one per rendered corner annotation |
| `fm-value` | `NodeDetail.jsx` | `data-field` |
| `node-outbound-item` | `NodeDetail.jsx` | relations rail outbound item; carries `data-uid`, `data-rel-type` |
| `node-inbound` / `node-inbound-item` | `NodeDetail.jsx` | relations rail inbound list (absent when empty); item carries `data-uid`, `data-rel-type` |
| `node-asset` | `NodeDetail.jsx` | `data-mime`; only when the node resolves an asset |
| `node-asset-content` | `NodeDetail.jsx` | inlined text asset body |
| `command-palette`, `palette-input`, `palette-empty` | `CommandPalette.jsx` | — |
| `palette-result` | `CommandPalette.jsx` | `data-uid` |
| `graph-node` | `GraphView.jsx` | `data-uid`, `data-selected` |
| `api-error` | `App.jsx` | — |
| `review-list` | `ReviewList.jsx` | — |
| `review-entry` | `ReviewList.jsx` | one per open question; `data-kind` (relation/duplicate/task/node/archive) |
| `review-kind`, `review-question`, `review-reason`, `review-notes` | `ReviewList.jsx` | the question's kind, the kind's question, its reason and the affected notes (with their types) |
| `review-target` | `ReviewList.jsx` | the target of a relation/duplicate question; `data-uid` |
| `review-answer` | `ReviewList.jsx` | one per answer label; `data-answer` is the canonical label sent to the API, `data-active` |
| `review-freeform-input`, `review-freeform-apply`, `review-freeform-cancel` | `ReviewList.jsx` | the free-form text box for "Edit"/"Change type", its apply and cancel buttons |
| `review-candidates`, `review-candidate`, `review-no-candidates` | `ReviewList.jsx` | the relation "Another <type>" picker; candidate carries `data-uid` |
| `review-entry-error`, `review-notice` | `ReviewList.jsx` | the server's refusal; a "stored edit" or "kept — stays on the review list" confirmation |
| `review-error`, `review-empty`, `review-more` | `ReviewList.jsx` | the list-level fetch error; the empty state; the pagination "more" button |
| `settings-page` | `Settings.jsx` | — |
| `settings-automatic-toggle` | `Settings.jsx` | a checkbox: `automatic_saving`; unchecked + disabled when `review_forced` is true |
| `settings-review-forced` | `Settings.jsx` | the banner shown when the global `review_before_save` force is on |
| `settings-ask-first` | `Settings.jsx` | the "Ask first" checkbox list (one per registry type) |
| `settings-ask-first-option` | `Settings.jsx` | one checkbox per type name; `data-type`, checked mirrors `ask_first`; an unknown (removed) type also carries `data-unknown` |
| `settings-save` | `Settings.jsx` | writes via `POST /api/behavior` |
| `settings-error`, `settings-notice` | `Settings.jsx` | the server's refusal; the "policy saved" confirmation |
| `setup-page` | `Setup.jsx` | — |
| `setup-count` | `Setup.jsx` | the header's "N to do" — only not-done, not-removed items |
| `setup-item` | `Setup.jsx` | one per checklist item; `data-id` (vault/automatic-saving/old-rules/agent-instructions/daily-summary/app-permission), `data-done` (`done`/`todo`/`instruction`) |
| `setup-item-label`, `setup-item-detail` | `Setup.jsx` | the item's label and its value or instruction |
| `setup-item-remove` | `Setup.jsx` | removes an item before "Set up"; `data-id` |
| `setup-vault-input` | `Setup.jsx` | the path input shown when no vault is set (or after "Change") |
| `setup-vault-change` | `Setup.jsx` | re-opens the path input on a set vault item |
| `setup-vault-note` | `Setup.jsx` | the "changing the vault location does not move existing notes" note |
| `setup-vault-confirm` | `Setup.jsx` | the confirm prompt shown before writing into a non-vault, non-empty folder |
| `setup-vault-inspect` | `Setup.jsx` | the folder-state line inside the confirm; `data-state` (`new`/`vault`/`folder`) |
| `setup-vault-confirm-yes`, `setup-vault-confirm-no` | `Setup.jsx` | the confirm and cancel buttons in that prompt |
| `setup-review-forced` | `Setup.jsx` | the automatic-saving detail when `review_before_save` overrides the file |
| `setup-action` | `Setup.jsx` | runs "Set up" — sets the vault via `POST /api/vault-root` |
| `setup-result`, `setup-vault-result` | `Setup.jsx` | the result of a vault set-up and the path it recorded |
| `setup-vault-kind` | `Setup.jsx` | whether the folder was created, was already a vault, or exists as a plain folder; `data-state` (`new`/`vault`/`folder`) |
| `setup-error` | `Setup.jsx` | the server's refusal (e.g. a relative or unusable path) |
| `test-loci` | `Setup.jsx` | runs `POST /api/test` (save → read → delete) |
| `test-loci-result` | `Setup.jsx` | the outcome; `data-state` (`running`/`done`/`error`) |

Elements with a real accessible name (`aria-label="filter tags"`, placeholders)
use `get_by_role` / `get_by_placeholder` instead — no testid needed.

**When you add a testid, add it to this table.**

## Not covered yet

- **Graph view.** `GraphView.jsx` runs a force simulation with `alphaRef` decay,
  so assertions need a settle strategy — freeze it via the existing spacebar
  pause (`GraphView.jsx:45`) or poll for position stability. `data-testid=
  "graph-node"` is already in place for whoever picks this up.
- **Visual regression.** Deliberately out of scope: the design system animates
  (`--flow-dur`, `--bezel-dur`), so screenshot diffs would be chronically flaky.
  `test_screenshots.py` *captures* the README images from this same fixture
  vault, but asserts nothing about them — it skips unless
  `LOCI_CAPTURE_SCREENSHOTS=1`, so `make test` never runs it. Regenerate with
  `make screenshots` and commit what lands in `docs/images/`. Two things it has
  to work around: shots must avoid the asset-bearing overlay node, whose
  resolved path is a pytest tmp dir containing the local username, and captures
  are taken at 2x then resampled down rather than palette-quantized, which
  collapses the per-type dot colours into grey.
- **Writes.** The HTTP API is read-only (`CORSMiddleware` allows GET only), so
  there is no create/edit flow to test from the browser.

## `test_save_review_view.py` is not the web app

It tests the MCP App card (`src/loci/mcp_apps/node_view.html`, shown by the
`propose_save` tool inside Claude Desktop), not `app/`. It needs no vite build,
no uvicorn and no `node_modules`: the module shadows `base_url` and launches its
own Chromium, so it also runs under `make test-e2e` on a machine without Node.

A fake host in the test page stands in for Claude Desktop. It answers the
view's `ui/initialize`, hands it the result of a **real** `propose_save`, and
forwards every `tools/call` to the **real** FastMCP server over an in-memory
session, against a temp copy of the fixture vault (`tmp_vault`). So a save here
writes a file, and a refusal is `write_vault`'s own. The iframe has the same
restrictive CSP a host applies (`connect-src 'none'`).

What the fake host cannot prove: that a real host renders the card at all (Dispatch
declares the extension and does not, which is why `propose_save` checks the client
name), and that a real host delivers the result's `_meta` (the card's review token)
to the view while keeping it from the model. Both need a manual check in the host.

What it cannot prove: whether Claude Desktop asks permission for each
`tools/call` the view makes, whether it shows `ui/message` text to the user, and
how the card looks in the real iframe. Check those by hand when the view or the
host changes.

| Testid | Where | Extra attributes |
|---|---|---|
| `node-view` | `node_view.html` | `data-status` (`waiting`, `draft`, `saving`, `saved`, `handoff`) |
| `nv-title`, `nv-summary`, `nv-body`, `nv-type`, `nv-badge` | `node_view.html` | the read-only card |
| `nv-tag` | `node_view.html` | one per tag |
| `nv-relation` | `node_view.html` | `data-uid`, `data-off` (the user left it out) |
| `nv-relation-toggle` | `node_view.html` | leaves a relation out of the save, or keeps it |
| `nv-edit`, `nv-preview`, `nv-reset`, `nv-save` | `node_view.html` | toolbar buttons; `nv-save` is disabled while the draft has errors or an unanswered duplicate |
| `nv-title-input`, `nv-summary-input`, `nv-tags-input`, `nv-body-input` | `node_view.html` | the edit form |
| `nv-errors`, `nv-warnings`, `nv-problem` | `node_view.html` | what `propose_save` or `write_vault` reported |
| `nv-chat-only` | `node_view.html` | the server sent this client to the chat review (`review: unsupported`); Save stays disabled |
| `nv-similar` | `node_view.html` | the non-blocking "Similar notes:" hint for a title-only match (Save stays enabled) |
| `nv-duplicate`, `nv-dup-new`, `nv-dup-update` | `node_view.html` | the blocking identical-`source_url` choice |
| `nv-saved`, `nv-not-notified`, `nv-unconfirmed`, `nv-quiet`, `nv-handoff` | `node_view.html` | the outcome: written; written but the host refused the message; written but the host has not confirmed the message arrived; written and only the quiet context fallback took the message (the assistant will not react until the user writes); handed back to the assistant |

**When you add a testid to the view, add it to this table.** The setup and settings cards below keep their own tables, and a new `sp-*` or `st-*` testid goes there.

## `test_review_list_view.py` — the review-list card

Like `test_save_review_view.py`, this drives `src/loci/mcp_apps/review_list.html`
in Chromium behind a fake host, but hands it a real `review_list` result and
forwards the card's `tools/call` to the real server. It needs no vite build or
uvicorn. It proves the relation "Another <type>" answer lists candidate names
(same-type nodes) rather than only a text box, a simple answer is applied through
`apply_review_answer` (not `ui/message`), and an edit answer is copied to the
clipboard for the assistant.

| Testid | Where | Extra attributes |
|---|---|---|
| `rl-card` | `review_list.html` | `data-status` (`waiting`, `loaded`) |
| `rl-entry` | `review_list.html` | one per question; `data-kind` (relation/duplicate/task/node) |
| `rl-question`, `rl-reason`, `rl-kind`, `rl-target`, `rl-notes` | `review_list.html` | the kind's question, its reason, the kind badge, the target and the affected notes (with their types) |
| `rl-answer` | `review_list.html` | one per answer label; `data-answer` is the canonical label sent to the assistant |
| `rl-candidate-box`, `rl-candidates` | `review_list.html` | the "Another <type>" picker and its heading |
| `rl-candidate` | `review_list.html` | one per same-type candidate; `data-uid` |
| `rl-no-candidates` | `review_list.html` | shown when no same-type node matches |
| `rl-someone-else` | `review_list.html` | arms the free-form box for a brand-new node |
| `rl-freeform-input`, `rl-freeform-submit`, `rl-freeform-hint` | `review_list.html` | the free-form text box for "Edit"/"Change type"/"Someone else" |
| `rl-sent` | `review_list.html` | the outcome line: "Resolved" for an applied answer, "Copied — …" for a copied edit, or the failure text |

## `test_setup_settings_view.py` — the setup and settings cards

Like `test_review_list_view.py`, this drives `src/loci/mcp_apps/setup.html` and
`src/loci/mcp_apps/settings.html` in Chromium behind a fake host, handing each a
real `setup_status` / settings result and forwarding the card's `tools/call` to
the real server. It needs no vite build or uvicorn. It proves the setup card's
"Set up" no longer calls `set_vault_root` / `update_behavior` directly — instead
it copies a ready-to-send message for the user to paste in the chat — and the
settings card's Save writes the policy through `update_behavior` directly, with
a merged ask-first list and `user_confirmed: true`. There is no "Test Loci"
button.

### `setup.html`

| Testid | Where | Extra attributes |
|---|---|---|
| `sp-card` | `setup.html` | `data-status` (`waiting`, `loaded`) |
| `sp-title`, `sp-rerun` | `setup.html` | the header and its re-check button |
| `sp-item` | `setup.html` | one per checklist item; `data-id` (vault/automatic-saving/old-rules/agent-instructions/daily-summary/app-permission), `data-done` (`done`/`todo`/`instruction`) |
| `sp-item-mark`, `sp-item-label`, `sp-item-state`, `sp-item-detail` | `setup.html` | the item's mark, label, state badge, and value/instruction |
| `sp-item-remove` | `setup.html` | removes an item before "Set up"; `data-id` |
| `sp-vault-change` | `setup.html` | re-opens the path input on a set vault item |
| `sp-vault-input` | `setup.html` | the path input (shown when no vault is set, or after "Change") |
| `sp-vault-note` | `setup.html` | the "changing the vault location does not move existing notes" note |
| `sp-vault-kind` | `setup.html` | the folder-kind line under the input; `data-state` (`new`/`vault`/`folder`) |
| `sp-vault-confirm` | `setup.html` | the confirm prompt shown for a non-vault, non-empty folder |
| `sp-vault-confirm-yes`, `sp-vault-confirm-no` | `setup.html` | the confirm and cancel buttons in that prompt |
| `sp-vault-error` | `setup.html` | the `inspect_vault` error message (`data-state` `error`) |
| `sp-copy-text`, `sp-copy-done`, `sp-copy-error` | `setup.html` | copies the agent-instructions text; the "copied" confirmation; the copy-failure message |
| `sp-setup` | `setup.html` | copies a ready-to-send message for the user to paste in the chat |
| `sp-result` | `setup.html` | the result line: the copy outcome ("Copied — paste it in the chat…" or a failure) |
| `sp-version`, `sp-refresh-fail` | `setup.html` | the running version; the re-check failure |

### `settings.html`

| Testid | Where | Extra attributes |
|---|---|---|
| `st-card` | `settings.html` | `data-status` (`waiting`, `loaded`) |
| `st-title`, `st-policy` | `settings.html` | the header and the "Save policy" section label |
| `st-automatic-toggle`, `st-automatic-label`, `st-automatic-hint` | `settings.html` | the automatic-saving checkbox and its label/hint |
| `st-review-forced` | `settings.html` | the banner shown when `review_before_save` overrides the file |
| `st-ask-first-label`, `st-ask-first` | `settings.html` | the "Ask first" section label and its checkbox list |
| `st-ask-first-option` | `settings.html` | one checkbox per type name; `data-type`, checked mirrors `ask_first`; a removed (unknown) type is unchecked and `disabled` |
| `st-removed` | `settings.html` | the "removed type" marker on an unknown ask-first name |
| `st-no-types` | `settings.html` | shown when no type vocabulary is available |
| `st-save`, `st-sent`, `st-dropped` | `settings.html` | the Save button (writes through `update_behavior`); the "policy saved"/error line; the notice naming dropped unknown types |

**When you add a testid to these cards, add it to this table.**

## `test_show_note_view.py` — the View card

`show_note.html` behind a fake host; no API or vite. Testids: `sn-card`, `sn-title`, `sn-type`, `sn-view`, `sn-detail`, `sn-summary`, `sn-body`, `sn-open`, `sn-link`.

## `test_packaged_ui.py` runs its own server

Every other spec drives the developer layout: `vite preview` for the UI,
uvicorn for the API, a proxy between them. An installed wheel runs neither —
one process serves the compiled bundle out of the package and answers `/api` on
the same origin.

That spec therefore builds its own bundle and starts its own uvicorn with
`LOCI_STATIC_DIR` pointed at `app/dist`, standing in for `src/loci/static/`,
which `make wheel` populates. It deliberately does not reshape the shared
`api_server` / `web_server` fixtures, so nothing about the rest of the suite
changes. It sets `LOCI_API_TOKEN` to a known value, because the token the
server stamps into `index.html` is one of the things it asserts on.
