"""
tests/e2e/test_write_review_answer.py
The review page: open review questions are listed, same-reason tasks render as
distinct entries, answering one resolves it, and "Delete" drops the note from
the index — for a task item and for a node item (a project whose type is in
doubt).

Answering writes through the UI (a recorded, undoable change), so this file must
run after test_smoke.py, whose undo spec asserts the e2e vault has no change to
undo — the same ordering rule test_write_conflicts.py follows (name it after
"test_smoke").
"""

import json
import shutil
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import expect

from conftest import E2E_API_TOKEN

import vault_facts as vf

# Opens fixture data by uid and answers the seeded review item, so this cannot
# pass against a deployment.
pytestmark = pytest.mark.fixture_bound

_OVERLAY = Path(__file__).resolve().parents[1] / "fixtures" / "e2e-overlay"


@pytest.fixture
def restore_deleted_note(e2e_vault):
    """The "Delete" spec removes its fixture note; put the file back afterwards so
    the fixture-composition spec (which sorts after this file) sees the full
    vault and its counts hold."""
    yield
    shutil.copy(_OVERLAY / "e2e-review-delete.md", e2e_vault / "e2e-review-delete.md")


@pytest.fixture
def restore_node_deleted_note(e2e_vault):
    """The node-item "Delete" spec removes its fixture project; restore it the
    same way so the composition spec's counts hold."""
    yield
    shutil.copy(_OVERLAY / "e2e-review-node-delete.md", e2e_vault / "e2e-review-node-delete.md")


@pytest.fixture
def restore_merge_notes(e2e_vault):
    """The "Merge" spec deletes the duplicate and rewrites the target; restore
    both files afterwards so later specs (and a re-run) see the full vault."""
    yield
    shutil.copy(_OVERLAY / "e2e-review-merge-target.md", e2e_vault / "e2e-review-merge-target.md")
    shutil.copy(_OVERLAY / "e2e-review-merge-dup.md", e2e_vault / "e2e-review-merge-dup.md")


def _open_review(page):
    page.locator("[data-testid='rail-row'][data-rail-id='review']").click()
    page.wait_for_selector("[data-testid='review-list']")
    # Wait for the list to have loaded (a fetch is in flight after the click):
    # either the entries or the empty state.
    page.wait_for_selector("[data-testid='review-entry'], [data-testid='review-empty']")


def _note_entry(page, uid):
    """The review entry whose notes carry `uid`, paging forward when it is not on
    the first page. Returns the entry locator."""
    notes = f"[data-testid='review-notes'][title='{uid}']"
    if page.locator(notes).count() == 0:
        page.locator("[data-testid='review-more']").click()
        page.wait_for_selector(notes)
    return page.locator("[data-testid='review-entry']").filter(has=page.locator(notes))


def test_two_same_reason_tasks_render_as_distinct_entries(app_page):
    """Finding 2 — the React key collision. Two task entries share one reason; a
    key built from kind/reason alone would collide and drop or merge one. The key
    now carries the note uids, so both render, each with its own note."""
    _open_review(app_page)

    # Six open questions, paged five at a time.
    expect(app_page.locator("[data-testid='review-entry']")).to_have_count(5)
    expect(app_page.locator("[data-testid='review-more']")).to_be_visible()

    # Both same-reason tasks are on the first page, adjacent, and each shows its
    # own note uid — not one entry collapsing into the other.
    pair = app_page.locator("[data-testid='review-entry']").filter(
        has=app_page.locator("[data-testid='review-reason']", has_text=vf.PAIR_REASON)
    )
    expect(pair).to_have_count(2)
    expect(pair.nth(0).locator("[data-testid='review-notes']")).to_have_attribute("title", vf.PAIR_A_UID)
    expect(pair.nth(1).locator("[data-testid='review-notes']")).to_have_attribute("title", vf.PAIR_B_UID)
    expect(pair.nth(0).locator("[data-testid='review-notes']")).to_contain_text(vf.PAIR_A_TITLE)
    expect(pair.nth(1).locator("[data-testid='review-notes']")).to_contain_text(vf.PAIR_B_TITLE)


def test_review_page_lists_and_answers_the_seeded_question(app_page):
    """The page lists the seeded review question, and answering it removes the
    entry from the list."""
    _open_review(app_page)

    entry = _note_entry(app_page, vf.REVIEW_UID)
    expect(entry).to_have_attribute("data-kind", "task")
    expect(entry.locator("[data-testid='review-reason']")).to_have_text(vf.REVIEW_REASON)
    expect(entry.locator("[data-testid='review-notes']")).to_contain_text("E2E Review Task")

    # The three answer buttons for a task question, keyed by their canonical
    # labels — never matched on the Latin/display text.
    for answer in ("Yes, keep", "Edit", "Delete"):
        expect(
            entry.locator(f"[data-testid='review-answer'][data-answer='{answer}']")
        ).to_be_visible()

    # Answer it. The write resolves the question and the list refreshes.
    entry.locator(f"[data-testid='review-answer'][data-answer='{vf.REVIEW_ANSWER}']").click()

    expect(app_page.locator(f"[data-testid='review-notes'][title='{vf.REVIEW_UID}']")).to_have_count(0)


def test_delete_answer_removes_the_note_from_the_index(app_page, restore_deleted_note):
    """Finding 5 — after a "Delete" answer the note leaves "All loci" and the rail
    count drops, so the review page must refresh every query, not just `review`."""
    _open_review(app_page)

    count = app_page.locator("[data-testid='rail-count']")
    expect(count).to_have_attribute("data-count", str(vf.DEFAULT_VISIBLE))
    before = int(count.get_attribute("data-count"))

    entry = _note_entry(app_page, vf.DELETE_UID)
    expect(entry.locator("[data-testid='review-reason']")).to_have_text(vf.DELETE_REASON)
    entry.locator("[data-testid='review-answer'][data-answer='Delete']").click()

    # The review entry is gone, and the note left the index: the rail count
    # dropped by exactly one.
    expect(app_page.locator(f"[data-testid='review-notes'][title='{vf.DELETE_UID}']")).to_have_count(0)
    expect(count).to_have_attribute("data-count", str(before - 1))


def test_node_delete_answer_removes_the_project_from_the_index(app_page, restore_node_deleted_note):
    """A `node` item (a project saved while the user was away) also offers
    "Delete"; answering it removes the project from the index, not just from the
    review list."""
    _open_review(app_page)

    count = app_page.locator("[data-testid='rail-count']")
    expect(count).to_have_attribute("data-count", str(vf.DEFAULT_VISIBLE))
    before = int(count.get_attribute("data-count"))

    entry = _note_entry(app_page, vf.NODE_DELETE_UID)
    expect(entry).to_have_attribute("data-kind", "node")
    expect(entry.locator("[data-testid='review-reason']")).to_have_text(vf.NODE_DELETE_REASON)
    expect(entry.locator("[data-testid='review-notes']")).to_contain_text(vf.NODE_DELETE_TITLE)

    # A node item's three answers; "Edit" is gone (the text box is "Change type").
    for answer in ("Yes, it is this type", "Change type", "Delete"):
        expect(
            entry.locator(f"[data-testid='review-answer'][data-answer='{answer}']")
        ).to_be_visible()
    expect(entry.locator("[data-testid='review-answer'][data-answer='Edit']")).to_have_count(0)

    entry.locator("[data-testid='review-answer'][data-answer='Delete']").click()

    expect(app_page.locator(f"[data-testid='review-notes'][title='{vf.NODE_DELETE_UID}']")).to_have_count(0)
    expect(count).to_have_attribute("data-count", str(before - 1))


def test_merge_answer_folds_the_duplicate_into_the_target(app_page, restore_merge_notes):
    """A duplicate question, answered "Merge": the duplicate is gone and the
    target's body now includes the duplicate's text — the two notes are one."""
    _open_review(app_page)

    count = app_page.locator("[data-testid='rail-count']")
    expect(count).to_have_attribute("data-count", str(vf.DEFAULT_VISIBLE))
    before = int(count.get_attribute("data-count"))

    # The duplicate entry sits on page 2 (its `added` date is the latest).
    entry = _note_entry(app_page, vf.MERGE_DUP_UID)
    expect(entry).to_have_attribute("data-kind", "duplicate")
    expect(entry.locator("[data-testid='review-target']")).to_have_attribute("data-uid", vf.MERGE_TARGET_UID)
    expect(entry.locator("[data-testid='review-notes']")).to_contain_text(vf.MERGE_DUP_TITLE)

    entry.locator("[data-testid='review-answer'][data-answer='Merge']").click()

    # The duplicate's review entry is gone, and the note left the index.
    expect(app_page.locator(f"[data-testid='review-notes'][title='{vf.MERGE_DUP_UID}']")).to_have_count(0)
    expect(count).to_have_attribute("data-count", str(before - 1))

    # The target now carries the duplicate's body.
    app_page.locator("[data-testid='rail-row'][data-rail-id='all']").click()
    target_row = app_page.locator(f"[data-testid='node-row'][data-uid='{vf.MERGE_TARGET_UID}']")
    expect(target_row).to_be_visible()
    target_row.click()
    expect(app_page.locator("[data-testid='node-body']")).to_contain_text("Body for E2E Review Merge Duplicate")


_OLD_TASK_UID = "e2e00099"


@pytest.fixture
def old_finished_task(e2e_vault):
    """A done task last changed long ago, written straight into the e2e vault:
    review_list walks files (not the graph), so the review page derives an
    archive entry for it. The graph may re-index the file while it exists; the
    file is removed afterwards and the fixture-composition counts recover."""
    path = e2e_vault / "e2e-old-finished-task.md"
    path.write_text(
        "---\n"
        f"uid: {_OLD_TASK_UID}\n"
        "type: task\n"
        "subtype: chore\n"
        "title: E2E Old Finished Task\n"
        "author: self\n"
        "state: active\n"
        "created_at: '2025-01-01T00:00:00Z'\n"
        "updated_at: '2025-01-01T00:00:00Z'\n"
        "archived_at: null\n"
        "status: done\n"
        "tags: []\n"
        "domains: []\n"
        "summary: A done task from long ago, for the archive review entry.\n"
        "relations: []\n"
        "references: []\n"
        "---\n\nDone long ago.\n",
        encoding="utf-8",
    )
    yield _OLD_TASK_UID
    path.unlink(missing_ok=True)


def test_archive_entry_keep_stays_on_the_review_page(app_page, old_finished_task):
    """The React review page renders a derived archive entry; Keep writes
    nothing, shows a notice, and leaves the entry on the list and answerable."""
    _open_review(app_page)

    entry = _note_entry(app_page, old_finished_task)
    expect(entry).to_have_attribute("data-kind", "archive")
    expect(entry.locator("[data-testid='review-question']")).to_contain_text("Archive this completed item?")
    expect(entry.locator("[data-testid='review-reason']")).to_contain_text("Done 2025-01-01")
    for answer in ("Archive", "Keep"):
        expect(entry.locator(f"[data-testid='review-answer'][data-answer='{answer}']")).to_be_visible()

    entry.locator("[data-testid='review-answer'][data-answer='Keep']").click()

    expect(entry.locator("[data-testid='review-notice']")).to_contain_text("stays on the review list")
    expect(app_page.locator(f"[data-testid='review-notes'][title='{old_finished_task}']")).to_have_count(1)
    expect(entry.locator("[data-testid='review-answer'][data-answer='Archive']")).to_be_enabled()


def test_archive_answer_archives_from_the_review_page(app_page, base_url, e2e_vault):
    """The web Review page's Archive answer writes state: archived through
    /api/review/answer. Uses an existing fixture task (aaa00001): made a long-done
    candidate directly on disk (review_list walks files), archived in the UI,
    then undone through /api/undo so the fixture node and its counts are back."""
    path = e2e_vault / "task-build-test-suite.md"
    original = path.read_text(encoding="utf-8")
    edited = original.replace("status: todo", "status: done", 1)
    lines = [
        "updated_at: '2025-01-01T00:00:00Z'\n" if line.startswith("updated_at:") else line
        for line in edited.splitlines(keepends=True)
    ]
    path.write_text("".join(lines), encoding="utf-8")
    try:
        _open_review(app_page)
        entry = _note_entry(app_page, "aaa00001")
        expect(entry).to_have_attribute("data-kind", "archive")
        expect(entry.locator("[data-testid='review-answer'][data-answer='Archive']")).to_be_visible()

        entry.locator("[data-testid='review-answer'][data-answer='Archive']").click()

        expect(app_page.locator("[data-testid='review-notes'][title='aaa00001']")).to_have_count(0)
        node = json.load(urllib.request.urlopen(f"{base_url}/api/nodes/aaa00001"))
        assert node["frontmatter"]["state"] == "archived"
        assert app_page.evaluate("""async (token) => {
            const last = await (await fetch('/api/history/last')).json();
            const res = await fetch('/api/undo?commit=' + encodeURIComponent(last.commit), {
                method: 'POST', headers: {'x-loci-token': token},
            });
            if (!res.ok) throw new Error('undo failed: ' + res.status);
            const body = await res.json();
            if (!body.undone || body.undone_commit !== last.commit) {
                throw new Error('undo did not restore the archive change');
            }
            return true;
        }""", E2E_API_TOKEN)
        node = json.load(urllib.request.urlopen(f"{base_url}/api/nodes/aaa00001"))
        assert node["frontmatter"]["state"] == "active"
    finally:
        path.write_text(original, encoding="utf-8")
