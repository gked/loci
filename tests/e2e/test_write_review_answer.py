"""
tests/e2e/test_write_review_answer.py
The review page: open review questions are listed, and answering one resolves it.

Answering writes through the UI (a recorded, undoable change), so this file must
run after test_smoke.py, whose undo spec asserts the e2e vault has no change to
undo — the same ordering rule test_write_conflicts.py follows (name it after
"test_smoke").
"""

import pytest
from playwright.sync_api import expect

import vault_facts as vf

# Opens fixture data by uid and answers the seeded review item, so this cannot
# pass against a deployment.
pytestmark = pytest.mark.fixture_bound


def _open_review(page):
    page.locator("[data-testid='rail-row'][data-rail-id='review']").click()
    page.wait_for_selector("[data-testid='review-list']")


def test_review_page_lists_and_answers_the_seeded_question(app_page):
    """The page lists the one seeded review question, and answering it removes
    the entry from the list."""
    _open_review(app_page)

    # The list renders: one entry for the seeded task question.
    entry = app_page.locator("[data-testid='review-entry']")
    expect(entry).to_have_count(1)
    expect(entry).to_have_attribute("data-kind", "task")
    expect(app_page.locator("[data-testid='review-reason']")).to_contain_text(vf.REVIEW_REASON)
    expect(app_page.locator("[data-testid='review-notes']")).to_contain_text("E2E Review Task")
    # The notes row carries the affected uid (there is exactly one).
    expect(app_page.locator("[data-testid='review-notes']")).to_have_attribute("title", vf.REVIEW_UID)

    # The three answer buttons for a task question, keyed by their canonical
    # labels — never matched on the Latin/display text.
    for answer in ("Yes, keep", "Edit", "Delete"):
        expect(
            app_page.locator(f"[data-testid='review-answer'][data-answer='{answer}']")
        ).to_be_visible()

    # Answer it. The write resolves the question and the list refreshes.
    app_page.locator(f"[data-testid='review-answer'][data-answer='{vf.REVIEW_ANSWER}']").click()

    expect(app_page.locator("[data-testid='review-entry']")).to_have_count(0)
    expect(app_page.locator("[data-testid='review-empty']")).to_be_visible()
