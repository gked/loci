# e2e overlay nodes

Extra vault nodes layered on top of `../vault/` by the e2e suite only
(`tests/e2e/conftest.py` → `e2e_vault` fixture).

**Why these live here and not in `../vault/`:** the base fixture vault backs the
Python unit suite, and CLAUDE.md forbids reshaping it — adding archived or
asset-bearing nodes there would shift the counts that existing tests assert on.
The UI, however, has states the base vault cannot express:

| File | uid | Exercises |
|---|---|---|
| `e2e-archived-note.md` | `e2e00001` | `state: archived` → the "archived" toggle in `VaultIndex.jsx` |
| `e2e-asset-note.md` | `e2e00002` | `has_asset` → the asset block in `NodeDetail.jsx` |
| `e2e-ghost-parent.md` | `e2e00003` | relation to a uid with **no file** → ghost node, "ghost" toggle |
| `e2e-bookmark.md` | `e2e00010` | `source_url` → a clickable external link in `NodeDetail.jsx`'s frontmatter grid |
| `e2e-review-task.md` | `e2e00011` | `needs_user_review` → the review page's list/answer flow in `ReviewList.jsx` |
| `e2e-review-pair-a.md` | `e2e00012` | a task review item sharing its reason with `e2e00013`, for the key-collision spec |
| `e2e-review-pair-b.md` | `e2e00013` | the second same-reason task review item |
| `e2e-review-filler-one.md` | `e2e00014` | a filler review item so the list spans two pages |
| `e2e-review-filler-two.md` | `e2e00015` | a second filler review item |
| `e2e-review-delete.md` | `e2e00016` | a task the spec answers with "Delete", asserting the index count drops |
| `e2e-review-node-delete.md` | `e2e00017` | a project carrying a `node` item, so the spec can answer "Delete" on a node item |
| `e2e-zz-recipe.md` | `e2e00005` | a user-defined type (`recipe` extends `procedure`) → the rail's "yours" group |
| `meta/ontology-user.yaml` | — | defines `recipe`; conftest copies it to `vault/meta/` beside the packaged `ontology.yaml` |

## Ghost nodes

`nx_graph._build()` calls `g.add_edge(uid, target_uid)` for every relation
(`src/loci/tools/nx_graph.py:120`). NetworkX creates the target implicitly with no
attributes, so it has no `path` — which is exactly how the UI defines a ghost
(`App.jsx`: `n.path` falsy). `e2e-ghost-parent.md` points at `e2e0dead`, which
deliberately has no file. **Do not create `e2e0dead.md`** — that would delete the
only ghost in the vault and break `test_filtering.py`.

## Assets

`e2e-asset-note.md` uses the `local` scheme. `LocalResolver._resolve_path`
(`src/loci/tools/resolvers/local_resolver.py:25`) resolves relative paths against
`loci_root`, which is `vault_root.parent` — so the conftest writes the asset to
`<tmp>/assets/e2e-sample.txt` alongside the vault, not inside it. The file is
small and `text/plain`, so `api.get()` inlines its content rather than returning
a path reference.

## Dates

Do not hardcode meaningful dates here. The conftest rewrites `updated_at` /
`created_at` on **every** node (base + overlay) to be relative to today —
see the `_freshen_dates` docstring for why.
