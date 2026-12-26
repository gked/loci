"""
tests/e2e/test_write_settings_setup.py
The Settings and Setup pages.

Settings writes vault/skills/behavior.yaml through POST /api/behavior, and
"Test Loci" saves then removes a throwaway note through POST /api/test — both
are recorded changes, so this file sorts after "test_smoke" (whose undo spec
asserts the vault has no change to undo). See test_write_conflicts.py.
"""

import json
import urllib.request

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.fixture_bound

RAIL_SETTINGS = "[data-testid='rail-row'][data-rail-id='settings']"
RAIL_SETUP = "[data-testid='rail-row'][data-rail-id='setup']"


def _nodes(page, base_url):
    with urllib.request.urlopen(f"{base_url}/api/nodes?state=all") as r:
        return json.load(r)


def test_settings_toggle_round_trips(app_page):
    """Automatic saving starts on, the toggle turns it off, and the choice
    survives a reload — then it is turned back on to restore the fixture vault."""
    app_page.locator(RAIL_SETTINGS).click()
    toggle = app_page.locator("[data-testid='settings-automatic-toggle']")
    expect(toggle).to_be_visible()
    expect(toggle).to_be_checked()          # packaged default is on

    toggle.uncheck()
    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_be_visible()

    app_page.reload()
    app_page.locator(RAIL_SETTINGS).click()
    expect(app_page.locator("[data-testid='settings-automatic-toggle']")).to_be_visible()
    expect(app_page.locator("[data-testid='settings-automatic-toggle']")).not_to_be_checked()

    # Restore the default so a later run of this spec in the same session starts
    # from automatic_saving on.
    app_page.locator("[data-testid='settings-automatic-toggle']").check()
    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_be_visible()


def test_setup_page_shows_the_six_item_checklist(app_page):
    app_page.locator(RAIL_SETUP).click()
    items = app_page.locator("[data-testid='setup-item']")
    expect(items).to_have_count(6)

    ids = items.evaluate_all("els => els.map(e => e.dataset.id)")
    assert ids == [
        "vault",
        "automatic-saving",
        "old-rules",
        "agent-instructions",
        "daily-summary",
        "app-permission",
    ]

    # The three Loci can determine carry a real status; the three it cannot are
    # shown as instructions for the user or agent.
    expect(app_page.locator("[data-testid='setup-item'][data-id='vault']")).to_have_attribute("data-done", "done")
    expect(app_page.locator("[data-testid='setup-item'][data-id='automatic-saving']")).to_have_attribute("data-done", "done")
    expect(app_page.locator("[data-testid='setup-item'][data-id='old-rules']")).to_have_attribute("data-done", "done")
    for iid in ("agent-instructions", "daily-summary", "app-permission"):
        expect(app_page.locator(f"[data-testid='setup-item'][data-id='{iid}']")).to_have_attribute("data-done", "instruction")


def test_test_loci_leaves_no_extra_note(app_page, base_url, e2e_vault):
    before = {n["uid"] for n in _nodes(app_page, base_url)}

    app_page.locator(RAIL_SETUP).click()
    expect(app_page.locator("[data-testid='setup-item']")).to_have_count(6)
    app_page.locator("[data-testid='test-loci']").click()

    result = app_page.locator("[data-testid='test-loci-result']")
    expect(result).to_have_attribute("data-state", "done")
    expect(result).to_contain_text("Test passed")

    after = {n["uid"] for n in _nodes(app_page, base_url)}
    assert before == after, "Test Loci left a note behind"
    assert not list(e2e_vault.glob("loci-setup-check*.md"))
