"""
tests/e2e/test_write_settings_setup.py
The Settings and Setup pages.

Settings writes vault/skills/behavior.yaml through POST /api/behavior, and
"Test Loci" saves then removes a throwaway note through POST /api/test — both
are recorded changes, so this file sorts after "test_smoke" (whose undo spec
asserts the vault has no change to undo). See test_write_conflicts.py.
"""

import json
import os
import sys
import urllib.request

import pytest
from playwright.sync_api import expect

from conftest import (
    APP_DIR,
    REPO_ROOT,
    E2E_API_TOKEN,
    _start_server,
    _terminate,
)

pytestmark = pytest.mark.fixture_bound

RAIL_SETTINGS = "[data-testid='rail-row'][data-rail-id='settings']"
RAIL_SETUP = "[data-testid='rail-row'][data-rail-id='setup']"
RAIL_ALL = "[data-testid='rail-row'][data-rail-id='all']"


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


def test_settings_reflects_a_fresh_external_change(app_page, e2e_vault):
    """The Settings form must not hydrate from a cached setup-status read: a
    change to behavior.yaml outside the app is shown on return, not overwritten
    by a stale cached value on save."""
    behavior = e2e_vault / "skills" / "behavior.yaml"
    behavior.parent.mkdir(exist_ok=True)
    behavior.write_text("automatic_saving: true\n", encoding="utf-8")

    app_page.locator(RAIL_SETTINGS).click()
    toggle = app_page.locator("[data-testid='settings-automatic-toggle']")
    expect(toggle).to_be_checked()

    # Navigate away without a reload, so the only way the form can be right on
    # return is to have dropped (or refetched) the cached query.
    app_page.locator(RAIL_ALL).click()
    expect(app_page.locator("[data-testid='node-row']").first).to_be_visible()

    behavior.write_text("automatic_saving: false\n", encoding="utf-8")

    app_page.locator(RAIL_SETTINGS).click()
    expect(app_page.locator("[data-testid='settings-automatic-toggle']")).not_to_be_checked()

    # Restore the default for later runs in the same session.
    behavior.write_text("automatic_saving: true\n", encoding="utf-8")


def test_setup_header_count_reflects_todo_items(app_page):
    """The "N to do" count names only the not-done items, and drops as items are
    removed before "Set up"."""
    app_page.locator(RAIL_SETUP).click()
    expect(app_page.locator("[data-testid='setup-item']")).to_have_count(6)
    # Three determinable items are done; the three instruction items are "to do".
    expect(app_page.locator("[data-testid='setup-count']")).to_have_text("3")

    app_page.locator("[data-testid='setup-item-remove'][data-id='agent-instructions']").click()
    expect(app_page.locator("[data-testid='setup-count']")).to_have_text("2")
    expect(app_page.locator("[data-testid='setup-item']")).to_have_count(5)


# ---------------------------------------------------------------------------
# Setting a vault from the Setup page needs an unpinned server: the shared
# api_server pins LOCI_VAULT_ROOT, which set_vault_root correctly refuses to
# change. This one runs with a scratch LOCI_CONFIG and no LOCI_VAULT_ROOT, so
# POST /api/vault-root records the path for real.
# ---------------------------------------------------------------------------

@pytest.fixture
def unpinned_server(web_server, server_logs, tmp_path):
    config = tmp_path / "config.yml"
    env = {
        **os.environ,
        "LOCI_CONFIG": str(config),
        "LOCI_STATIC_DIR": str(APP_DIR / "dist"),
        "LOCI_API_TOKEN": E2E_API_TOKEN,
    }
    env.pop("LOCI_VAULT_ROOT", None)

    def ready_problem(body):
        try:
            payload = json.loads(body)
        except ValueError:
            return f"/api/setup-status returned non-JSON: {body[:200]!r}"
        if payload.get("vault", {}).get("set") is not False:
            return f"vault unexpectedly set: {payload.get('vault')!r}"
        return None

    proc, url = _start_server(
        "unpinned-server",
        cmd_for_port=lambda port: [
            sys.executable, "-m", "uvicorn",
            "loci.http_server:app",
            "--host", "127.0.0.1",
            "--port", str(port),
            "--log-level", "warning",
        ],
        url_for_port=lambda port: f"http://127.0.0.1:{port}",
        cwd=REPO_ROOT,
        env=env,
        log_dir=server_logs,
        ready_path="/api/setup-status",
        check=ready_problem,
    )
    try:
        yield url
    finally:
        _terminate(proc)


@pytest.fixture
def unpinned_page(page, unpinned_server):
    page.goto(unpinned_server, wait_until="domcontentloaded")
    page.wait_for_selector(RAIL_SETUP)
    return page


def test_setup_sets_a_new_vault_path(unpinned_page, tmp_path):
    target = tmp_path / "vault-new"

    unpinned_page.locator(RAIL_SETUP).click()
    vault_item = unpinned_page.locator("[data-testid='setup-item'][data-id='vault']")
    expect(vault_item).to_have_attribute("data-done", "todo")
    expect(unpinned_page.locator("[data-testid='setup-vault-input']")).to_be_visible()
    expect(unpinned_page.locator("[data-testid='setup-vault-note']")).to_contain_text(
        "does not move existing notes"
    )

    unpinned_page.locator("[data-testid='setup-vault-input']").fill(str(target))
    unpinned_page.locator("[data-testid='setup-action']").click()

    expect(unpinned_page.locator("[data-testid='setup-vault-kind']")).to_have_attribute(
        "data-state", "new"
    )
    expect(unpinned_page.locator("[data-testid='setup-vault-result']")).to_contain_text(str(target))
    # The checklist re-fetches and the vault item is now done.
    expect(vault_item).to_have_attribute("data-done", "done")
    assert target.is_dir()


def test_setup_adopts_an_existing_vault_folder(unpinned_page, tmp_path):
    target = tmp_path / "vault-existing"
    target.mkdir()

    unpinned_page.locator(RAIL_SETUP).click()
    expect(unpinned_page.locator("[data-testid='setup-vault-input']")).to_be_visible()

    unpinned_page.locator("[data-testid='setup-vault-input']").fill(str(target))
    unpinned_page.locator("[data-testid='setup-action']").click()

    expect(unpinned_page.locator("[data-testid='setup-vault-kind']")).to_have_attribute(
        "data-state", "existing"
    )
