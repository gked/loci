"""
tests/e2e/vault_facts.py
Expected composition of the e2e vault (base fixtures + overlay).

Specs assert against these constants rather than re-deriving numbers from the
API — a test that computes its expectation from the endpoint it is testing
proves nothing.

**If you add or remove a fixture node, `test_fixture_composition.py` fails first
with a clear diff.** Update these constants, then re-run. To recompute:

    uv run python -c "
    import shutil, tempfile, os
    from pathlib import Path
    root=Path(tempfile.mkdtemp()); vault=root/'vault'
    shutil.copytree('tests/fixtures/vault', vault)
    for f in Path('tests/fixtures/e2e-overlay').glob('*.md'): shutil.copy(f, vault/f.name)
    os.environ['LOCI_VAULT_ROOT']=str(vault)
    from loci.tools import nx_graph as g; G=g.get(vault)
    from collections import Counter
    n=[{'uid':u,**d} for u,d in G.nodes(data=True)]
    print('graph', len(n))
    print('ghosts', [x['uid'] for x in n if not x.get('path')])
    print('archived', [x['uid'] for x in n if x.get('state')=='archived'])
    print('types', Counter(x.get('type') for x in n if x.get('path') and x.get('state')!='archived'))
    print('tags', Counter(t for x in n if x.get('path') and x.get('state')!='archived' for t in (x.get('tags') or [])))
    "
"""

# Total nodes in the graph, including the implicit ghost.
TOTAL_GRAPH_NODES = 47

# Nodes with a file on disk (base 27 + 19 overlay).
TOTAL_FILES = 46

# Rendered by default: active state AND has a path.
# App.jsx filters archived and pathless nodes out of the index unless toggled.
DEFAULT_VISIBLE = 45

ARCHIVED_UIDS = ["e2e00001"]
GHOST_UIDS = ["e2e0dead"]
ASSET_UID = "e2e00002"
GHOST_PARENT_UID = "e2e00003"
# Frontmatter value containing a horizontal rule. Dropped from the graph
# entirely before the line-anchored frontmatter split.
RULE_IN_FRONTMATTER_UID = "e2e00004"
# The one node of a user-defined type (`recipe`, extends `procedure`; defined by
# the overlay's meta/ontology-user.yaml). Drives the rail's "yours" group.
USER_TYPE_UID = "e2e00005"
USER_TYPE = "recipe"
USER_TYPE_PARENT = "procedure"
# The one node of the canonical `skill` type (extends `procedure` in the packaged
# ontology, so no user ontology entry is involved). Also nests under USER_TYPE_PARENT.
SKILL_UID = "e2e00006"
SKILL_TYPE = "skill"

# A topic with no outgoing edges that two tasks point belongs-to at. The e2e
# relations spec opens it and asserts both tasks render as inbound items.
TOPIC_WITH_MEMBERS_UID = "e2e00007"
MEMBER_TASK_UIDS = ["e2e00008", "e2e00009"]
MEMBER_TASK_TITLES = ["E2E Member Task One", "E2E Member Task Two"]
# Rows in the parent's view: its own nodes plus every child type's.
PARENT_VIEW_COUNT = 2  # the recipe and the skill

# The one bookmark node, added so the source_url link rendering has a fixture
# to assert against. source_url is a required bookmark field.
BOOKMARK_UID = "e2e00010"
BOOKMARK_SOURCE_URL = "https://example.com/some-path"

# The one node carrying an open review question, added so the review-page e2e
# spec has exactly one entry to list and answer ("Yes, keep" resolves it).
REVIEW_UID = "e2e00011"
REVIEW_REASON = "Confirm this task is still needed"
REVIEW_ANSWER = "Yes, keep"

# Two task nodes carrying the SAME review reason ("task" items never merge), for
# the React key-collision spec: both must render as distinct entries. Their
# `added` dates place them on page 1, adjacent, with the delete fixture on page 2.
PAIR_REASON = "Is this still on the roadmap?"
PAIR_A_UID = "e2e00012"
PAIR_A_TITLE = "E2E Review Pair A"
PAIR_B_UID = "e2e00013"
PAIR_B_TITLE = "E2E Review Pair B"

# A task the review spec answers with "Delete", asserting the note leaves the
# index and the rail count drops.
DELETE_UID = "e2e00016"
DELETE_TITLE = "E2E Review Delete"
DELETE_REASON = "Confirm this can be deleted"

# A project carrying a `node` review item, so the review spec can answer "Delete"
# on a node item (not just a task) and assert the project leaves the index.
NODE_DELETE_UID = "e2e00017"
NODE_DELETE_TITLE = "E2E Review Node Delete"
NODE_DELETE_REASON = "Confirm this is a project"

# A document and its duplicate (carrying a `duplicate` review item pointing at
# the target), so the review spec can answer "Merge" and assert the two notes
# become one: the duplicate is gone and the target's body includes its text.
MERGE_TARGET_UID = "e2e00018"
MERGE_DUP_UID = "e2e00019"
MERGE_DUP_TITLE = "E2E Review Merge Duplicate"

# The local asset carried by ASSET_UID. conftest writes ASSET_FILENAME with
# ASSET_CONTENT into <loci_root>/assets/ so these cannot drift from the file.
# api.get() emits an absolute path, so specs match on the filename only.
ASSET_FILENAME = "e2e-sample.txt"
ASSET_MIME = "text/plain"  # mimetypes.guess_type on .txt (local_resolver.py:36)
ASSET_CONTENT = "Sample asset content for the e2e suite.\n"

# Counts among default-visible nodes, keyed as the UI's type filter uses them.
TYPE_COUNTS = {
    "document": 18,
    "task": 13,
    "topic": 5,
    "article": 3,
    "entity": 1,
    "project": 2,
    "bookmark": 1,
    "recipe": 1,
    "skill": 1,
}

# Subtype counts among default-visible nodes of one type (drives the subtype
# strip under the type chips). Every task and document carries a subtype since
# ontology v2; these are the fixture's spread.
SUBTYPE_COUNTS = {
    "task": {"feature": 6, "chore": 7},
    "document": {"note": 16, "spec": 2},
}

# Tag counts among default-visible nodes (drives the rail).
TAG_COUNTS = {
    "python": 7,
    "testing": 5,
    "ml": 4,
    "e2e": 4,
}

# ---------------------------------------------------------------------------
# KNOWN DEFECT — many fixture uids cannot be opened
# ---------------------------------------------------------------------------
# api.get() resolves a bare uid by matching `[0-9a-f]{8}` (src/loci/api.py:194),
# matching generate_uid()'s 8-char hex output. 14 of the 27 base fixture nodes
# predate that convention and use mnemonic uids containing non-hex letters
# (srch0001, hub00001, spoke001, chain001, lang0001, dup00001, due00001, ...).
# For those, GET /api/nodes/{uid} returns 404 and the detail pane stays empty.
#
# This is a fixture defect, not an app bug — real vaults only contain generated
# hex uids. The Python suite misses it because it drives nx_graph directly
# rather than going through api.get().
#
# Consequence for specs: never open a node picked with `.first`. Use a uid from
# OPENABLE_UIDS. test_fixture_composition.py carries an xfail that documents
# the defect and will flip to a hard failure if the fixture uids are ever fixed.
OPENABLE_UIDS = [
    "aaa00001", "aaa00002", "aaa00003", "aaa00004",
    "bbb00001", "bbb00002", "bbb00003",
    "ccc00001", "ccc00002",
    "ddd00001", "eee00001", "eee00002", "fff00001",
    "e2e00001", "e2e00002", "e2e00003", "e2e00004", "e2e00006",
    "e2e00007", "e2e00008", "e2e00009", "e2e00010", "e2e00011",
    "e2e00012", "e2e00013", "e2e00014", "e2e00015", "e2e00016",
    "e2e00017", "e2e00018", "e2e00019",
]
UNRESOLVABLE_UID_COUNT = 14

# Palette search terms.
#
# SEARCH_HIT must match exactly ONE node, that node must be in OPENABLE_UIDS,
# and specs must wait for SEARCH_HIT_UID specifically: the palette shows recent
# nodes until the debounced query resolves (CommandPalette.jsx:
# `debouncedQ.length >= 2 ? searchResults : recentNodes`), so asserting "some
# result is visible" would pass against the recent list without search running.
SEARCH_HIT = "ecosystem"
SEARCH_HIT_UID = "eee00001"
SEARCH_HIT_COUNT = 1

SEARCH_MISS = "zzzznosuchthing"

# Index filter box (VaultIndex.jsx matches uid OR title, case-insensitively).
# "python" hits four visible nodes: bbb00001 "Python Best Practices",
# ccc00001 "Python Type Hints Deep Dive", eee00001 "Python Ecosystem",
# lang0001 "Introducción a Python".
INDEX_FILTER_TERM = "python"
INDEX_FILTER_MATCHES = 4
