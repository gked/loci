"""
tests/e2e/test_smoke.py
The app boots, reaches the API, and renders the vault.

These are the tests that fail first when the infrastructure itself is broken —
keep them cheap and unconditional.
"""

import json
import re
import time
import urllib.request

import pytest
from playwright.sync_api import expect


def test_app_loads_and_renders_nodes(app_page):
    """The index renders rows backed by the real API, not an empty shell."""
    rows = app_page.locator("[data-testid='node-row']")
    expect(rows.first).to_be_visible()
    expect(rows).not_to_have_count(0)


def test_no_api_error_banner(app_page):
    """A healthy run must not surface the 'cannot reach API' banner."""
    expect(app_page.locator("[data-testid='api-error']")).to_have_count(0)


def test_row_count_matches_api(app_page, base_url):
    """
    The UI shows exactly the active, non-ghost nodes the API returns.

    App.jsx fetches state=all then filters archived and pathless nodes out by
    default, so this pins the client-side filter to the server's answer.
    """
    with urllib.request.urlopen(f"{base_url}/api/nodes?state=all") as r:
        api_nodes = json.load(r)

    expected = [n for n in api_nodes if n.get("state") != "archived" and n.get("path")]
    expect(app_page.locator("[data-testid='node-row']")).to_have_count(len(expected))


def test_rail_count_matches_visible_rows(app_page):
    """The rail's 'vault · N loci' figure agrees with the rendered index."""
    rail = app_page.locator("[data-testid='rail-count']")
    # Match the shape, not just "non-empty": Playwright treats a *missing*
    # attribute as not-equal to "", so not_to_have_attribute would pass when
    # data-count is gone and the int() below would raise TypeError instead.
    expect(rail).to_have_attribute("data-count", re.compile(r"^\d+$"))
    rail_count = int(rail.get_attribute("data-count"))
    expect(app_page.locator("[data-testid='node-row']")).to_have_count(rail_count)


@pytest.mark.fixture_bound
def test_overlay_fixtures_present(base_url):
    """
    Guards the overlay vault itself: if these uids stop appearing, the archived
    and ghost specs are silently testing nothing.
    """
    with urllib.request.urlopen(f"{base_url}/api/nodes?state=all") as r:
        uids = {n["uid"] for n in json.load(r)}

    assert "e2e00001" in uids, "archived overlay node missing"
    assert "e2e00002" in uids, "asset overlay node missing"
    assert "e2e00003" in uids, "ghost-parent overlay node missing"
    assert "e2e00004" in uids, "rule-in-frontmatter overlay node missing"
    assert "e2e0dead" in uids, "ghost node missing — did someone create e2e0dead.md?"


@pytest.mark.fixture_bound
def test_recent_endpoint_is_populated(base_url):
    """
    Regression guard for the date-freshening step in conftest.

    The checked-in fixture vault carries static January 2026 dates; without the
    rewrite, nx_graph.recent()'s 30-day window returns nothing and the Recent
    section renders empty forever.
    """
    with urllib.request.urlopen(f"{base_url}/api/nodes/recent") as r:
        recent = json.load(r)
    assert len(recent) > 0, "recent is empty — date freshening in conftest broke"


def test_rail_shows_the_version_the_api_reports(app_page, base_url):
    """
    The rail renders the backend's version rather than a literal of its own.

    Deployment-portable on purpose: the expectation is read from /api/health at
    run time, not from a constant, so this passes against any vault or version.
    It guards the drift that prompted the change — the rail once said "v0.4"
    while pyproject.toml said 0.1.0.
    """
    with urllib.request.urlopen(f"{base_url}/api/health") as response:
        expected = json.load(response)["version"]

    assert expected, "/api/health returned no version"

    badge = app_page.locator("[data-testid='app-version']")
    expect(badge).to_have_attribute("data-version", expected)
    expect(badge).to_contain_text(f"v{expected}")


def test_rail_shows_whether_vault_history_is_running(app_page, base_url):
    """
    The rail footer says what state the vault's change history is in, so a
    history that is off or failing is visible before the day it is needed.

    Portable like the version test: the expected state is read from /api/health.
    """
    with urllib.request.urlopen(f"{base_url}/api/health") as response:
        expected = json.load(response)["history"]["state"]

    assert expected in {"on", "ready", "off", "error"}, f"unexpected history state {expected!r}"

    badge = app_page.locator("[data-testid='history-state']")
    expect(badge).to_have_attribute("data-state", expected)
    expect(badge).to_contain_text(f"historia · {expected}")


def test_undo_says_why_when_there_is_nothing_to_undo(app_page, base_url):
    """
    The e2e vault is read-only to the UI and has no recorded change, so the
    first click must end in the reason, not in a write. Portable like the
    history test: the expected outcome is read from /api/history/last.
    """
    with urllib.request.urlopen(f"{base_url}/api/history/last") as response:
        last = json.load(response)
    assert last["undoable"] is False, "the e2e vault must have no change to undo"

    app_page.locator("[data-testid='undo-last']").click()

    result = app_page.locator("[data-testid='undo-result']")
    expect(result).to_have_attribute("data-state", "error")
    expect(result).to_contain_text(last["reason"])
    expect(app_page.locator("[data-testid='undo-confirm']")).to_have_count(0)


def test_undo_buttons_show_where_keyboard_focus_is(app_page):
    """
    `all: unset` strips the browser's focus ring, so the control carries its own:
    a keyboard user must see which undo button they are on before pressing it.
    """
    button = app_page.locator("[data-testid='undo-last']")
    button.focus()
    app_page.keyboard.press("Shift+Tab")
    app_page.keyboard.press("Tab")      # arrive by keyboard, so :focus-visible applies
    expect(button).to_be_focused()
    outline = button.evaluate("el => getComputedStyle(el).outlineStyle")
    assert outline != "none", "a focused undo button has no visible focus ring"


def test_undo_buttons_are_disabled_while_the_request_runs(app_page):
    """A second click during the lookup must not send a second request."""
    seen = []
    held = []

    def hold(route):
        seen.append(1)
        held.append(route)  # keep the request in flight without blocking the loop

    app_page.route("**/api/history/last", hold)
    button = app_page.locator("[data-testid='undo-last']")
    button.click()

    # The route handler runs on Playwright's event loop, not this thread, so
    # wait for it to take the request rather than assume it already has.
    deadline = time.time() + 5
    while not held and time.time() < deadline:
        app_page.wait_for_timeout(10)
    assert held, "/api/history/last was never intercepted"

    # The lookup is still in flight. A second click — force=True, to get past
    # the button's now-disabled state — must not send another request.
    button.click(force=True)
    assert len(held) == 1, f"a second click sent another request ({len(held)} held)"

    # Release the held request and confirm the result of the single lookup.
    held[0].continue_()
    expect(app_page.locator("[data-testid='undo-result']")).to_be_visible()
    assert len(seen) == 1
