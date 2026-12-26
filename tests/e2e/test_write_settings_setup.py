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
import yaml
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
    by a stale cached value on save. The route matters — navigating straight
    from Setup (which also reads setup-status) to Settings is the case where the
    two pages would otherwise share a cached read."""
    behavior = e2e_vault / "skills" / "behavior.yaml"
    behavior.parent.mkdir(exist_ok=True)
    behavior.write_text("automatic_saving: true\n", encoding="utf-8")

    # Visit Setup first, so its setup-status read is the latest cached one.
    app_page.locator(RAIL_SETUP).click()
    expect(app_page.locator("[data-testid='setup-item']")).to_have_count(6)

    # Change the policy on disk, then go straight to Settings — no "All loci"
    # detour — so the only way the form can be right is to have fetched afresh.
    behavior.write_text("automatic_saving: false\n", encoding="utf-8")

    app_page.locator(RAIL_SETTINGS).click()
    expect(app_page.locator("[data-testid='settings-automatic-toggle']")).not_to_be_checked()

    # Restore the default for later runs in the same session.
    behavior.write_text("automatic_saving: true\n", encoding="utf-8")


def test_settings_ask_first_is_a_checkbox_list(app_page, e2e_vault):
    """"Ask first" is a checkbox list of the registry's type names, pre-checked
    from the current ask_first; save posts exactly the checked names."""
    app_page.locator(RAIL_SETTINGS).click()
    project = app_page.locator("[data-testid='settings-ask-first-option'][data-type='project']")
    task = app_page.locator("[data-testid='settings-ask-first-option'][data-type='task']")
    expect(project).to_be_checked()          # packaged default is ["project"]
    expect(task).not_to_be_checked()

    project.uncheck()
    task.check()
    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_be_visible()

    saved = yaml.safe_load((e2e_vault / "skills" / "behavior.yaml").read_text(encoding="utf-8"))
    assert saved["ask_first"] == ["task"]

    # Restore the default for later runs in the same session.
    task.uncheck()
    project.check()
    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_be_visible()


def test_settings_save_merges_over_a_concurrent_file_change(app_page, e2e_vault):
    """Editing one field must not overwrite a concurrent change to another:
    save refetches the policy and merges only the edited fields."""
    behavior = e2e_vault / "skills" / "behavior.yaml"
    behavior.parent.mkdir(exist_ok=True)
    behavior.write_text("automatic_saving: true\nask_first: [project]\n", encoding="utf-8")

    app_page.locator(RAIL_SETTINGS).click()
    expect(app_page.locator("[data-testid='settings-automatic-toggle']")).to_be_checked()
    expect(app_page.locator("[data-testid='settings-ask-first-option'][data-type='project']")).to_be_checked()
    expect(app_page.locator("[data-testid='settings-ask-first-option'][data-type='task']")).not_to_be_checked()

    # A concurrent edit on disk: automatic off, ask-first adds task.
    behavior.write_text("automatic_saving: false\nask_first: [project, task]\n", encoding="utf-8")

    # The user edits only ask-first.
    app_page.locator("[data-testid='settings-ask-first-option'][data-type='task']").check()
    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_contain_text("policy saved")

    saved = yaml.safe_load(behavior.read_text(encoding="utf-8"))
    assert saved["ask_first"] == ["project", "task"]
    assert saved["automatic_saving"] is False

    # Restore the default for later runs in the same session.
    behavior.write_text("automatic_saving: true\nask_first: [project]\n", encoding="utf-8")


def test_settings_save_with_no_edits_does_not_post(app_page, e2e_vault):
    """An untouched form must not POST: a concurrent change on disk survives."""
    behavior = e2e_vault / "skills" / "behavior.yaml"
    behavior.parent.mkdir(exist_ok=True)
    behavior.write_text("automatic_saving: true\nask_first: [project]\n", encoding="utf-8")

    app_page.locator(RAIL_SETTINGS).click()
    expect(app_page.locator("[data-testid='settings-automatic-toggle']")).to_be_checked()

    # A concurrent edit on disk.
    behavior.write_text("automatic_saving: false\nask_first: [project, task]\n", encoding="utf-8")

    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_contain_text("No changes to save")

    saved = yaml.safe_load(behavior.read_text(encoding="utf-8"))
    assert saved == {"automatic_saving": False, "ask_first": ["project", "task"]}

    # Restore the default for later runs in the same session.
    behavior.write_text("automatic_saving: true\nask_first: [project]\n", encoding="utf-8")


def test_settings_save_keeps_a_concurrently_added_type(app_page, e2e_vault):
    """Removing one ask-first type must not drop another type a concurrent
    change added: save applies only the user's deltas over the fresh list."""
    behavior = e2e_vault / "skills" / "behavior.yaml"
    behavior.parent.mkdir(exist_ok=True)
    behavior.write_text("automatic_saving: true\nask_first: [project]\n", encoding="utf-8")

    app_page.locator(RAIL_SETTINGS).click()
    project = app_page.locator("[data-testid='settings-ask-first-option'][data-type='project']")
    task = app_page.locator("[data-testid='settings-ask-first-option'][data-type='task']")
    expect(project).to_be_checked()
    expect(task).not_to_be_checked()

    # A concurrent change on disk adds task to ask_first.
    behavior.write_text("automatic_saving: true\nask_first: [project, task]\n", encoding="utf-8")

    # The user removes only project.
    project.uncheck()
    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_contain_text("policy saved")

    saved = yaml.safe_load(behavior.read_text(encoding="utf-8"))
    assert saved["ask_first"] == ["task"]

    # Restore the default for later runs in the same session.
    behavior.write_text("automatic_saving: true\nask_first: [project]\n", encoding="utf-8")


def test_settings_renders_unknown_ask_first_names_and_clears_them(app_page, e2e_vault):
    """A hand-edited ask_first name that is no longer a type is shown as a
    "(removed type)" checkmark and can be unchecked so the save succeeds."""
    behavior = e2e_vault / "skills" / "behavior.yaml"
    behavior.parent.mkdir(exist_ok=True)
    behavior.write_text("automatic_saving: true\nask_first: [project, ghost-type]\n", encoding="utf-8")

    app_page.locator(RAIL_SETTINGS).click()
    ghost = app_page.locator("[data-testid='settings-ask-first-option'][data-type='ghost-type']")
    expect(ghost).to_be_checked()
    expect(ghost).to_have_attribute("data-unknown", "true")
    expect(app_page.locator("[data-testid='settings-ask-first']")).to_contain_text("removed type")

    ghost.uncheck()
    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_contain_text("policy saved")

    saved = yaml.safe_load(behavior.read_text(encoding="utf-8"))
    assert saved["ask_first"] == ["project"]

    # Restore the default for later runs in the same session.
    behavior.write_text("automatic_saving: true\nask_first: [project]\n", encoding="utf-8")


def test_settings_save_drops_an_unknown_ask_first_name_with_a_notice(app_page, e2e_vault):
    """An unknown ask-first name still checked at save time is dropped (with a
    notice) rather than sent to the server and refused."""
    behavior = e2e_vault / "skills" / "behavior.yaml"
    behavior.parent.mkdir(exist_ok=True)
    behavior.write_text("automatic_saving: true\nask_first: [project, ghost-type]\n", encoding="utf-8")

    app_page.locator(RAIL_SETTINGS).click()
    expect(app_page.locator("[data-testid='settings-ask-first-option'][data-type='ghost-type']")).to_be_checked()

    # Edit ask-first while leaving the unknown name checked.
    app_page.locator("[data-testid='settings-ask-first-option'][data-type='task']").check()
    app_page.locator("[data-testid='settings-save']").click()
    expect(app_page.locator("[data-testid='settings-notice']")).to_contain_text("Dropped unknown")

    saved = yaml.safe_load(behavior.read_text(encoding="utf-8"))
    assert saved["ask_first"] == ["project", "task"]

    # Restore the default for later runs in the same session.
    behavior.write_text("automatic_saving: true\nask_first: [project]\n", encoding="utf-8")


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


def test_setup_turns_on_automatic_saving(app_page, e2e_vault):
    """"Set up" turns automatic saving back on when it is off, preserving the
    current ask_first list."""
    behavior = e2e_vault / "skills" / "behavior.yaml"
    behavior.parent.mkdir(exist_ok=True)
    behavior.write_text("automatic_saving: false\nask_first: [project]\n", encoding="utf-8")

    app_page.locator(RAIL_SETUP).click()
    expect(app_page.locator("[data-testid='setup-item']")).to_have_count(6)
    app_page.locator("[data-testid='setup-action']").click()

    detail = app_page.locator(
        "[data-testid='setup-item'][data-id='automatic-saving'] [data-testid='setup-item-detail']"
    )
    expect(detail).to_contain_text("Automatic saving is on")

    saved = yaml.safe_load(behavior.read_text(encoding="utf-8"))
    assert saved["automatic_saving"] is True
    assert saved["ask_first"] == ["project"]


def test_setup_vault_change_reopens_the_path_input(app_page):
    """A set vault shows a "Change" control that re-opens the path input."""
    app_page.locator(RAIL_SETUP).click()
    vault_item = app_page.locator("[data-testid='setup-item'][data-id='vault']")
    expect(vault_item).to_have_attribute("data-done", "done")
    expect(app_page.locator("[data-testid='setup-vault-input']")).to_have_count(0)

    app_page.locator("[data-testid='setup-vault-change']").click()
    expect(app_page.locator("[data-testid='setup-vault-input']")).to_be_visible()
    expect(app_page.locator("[data-testid='setup-vault-note']")).to_contain_text(
        "does not move existing notes"
    )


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


def test_setup_empty_vault_path_shows_a_clear_error(unpinned_page):
    """Clicking "Set up" with an empty path must not send an empty path (which
    the server would turn into a 422 and the UI would render as [object Object])."""
    unpinned_page.locator(RAIL_SETUP).click()
    expect(unpinned_page.locator("[data-testid='setup-vault-input']")).to_be_visible()

    unpinned_page.locator("[data-testid='setup-action']").click()

    expect(unpinned_page.locator("[data-testid='setup-error']")).to_contain_text(
        "Enter a vault path"
    )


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


def test_setup_vault_change_refetches_the_node_list(unpinned_page, tmp_path):
    """Changing the vault invalidates the node list, so the index drops the old
    vault's note and shows the new (empty) vault's instead of stale notes."""
    vault_a = tmp_path / "vault-a"
    vault_a.mkdir()
    (vault_a / "meta").mkdir()
    (vault_a / "a-note.md").write_text(
        "---\n"
        "uid: aaaa0001\n"
        "type: document\n"
        "subtype: note\n"
        "title: A note in vault A\n"
        "author: self\n"
        "state: active\n"
        "created_at: '2026-01-04T00:00:00Z'\n"
        "updated_at: '2026-01-04T00:00:00Z'\n"
        "tags: []\n"
        "domains: []\n"
        "relations: []\n"
        "references: []\n"
        "---\n\nBody of the vault A note.\n",
        encoding="utf-8",
    )
    vault_b = tmp_path / "vault-b"
    vault_b.mkdir()
    (vault_b / "meta").mkdir()

    page = unpinned_page
    page.locator(RAIL_SETUP).click()
    page.locator("[data-testid='setup-vault-input']").fill(str(vault_a))
    page.locator("[data-testid='setup-action']").click()
    expect(page.locator("[data-testid='setup-vault-kind']")).to_have_attribute("data-state", "vault")

    # Reload so the node list is read from vault A.
    page.reload()
    page.wait_for_selector("[data-testid='vault-index']")
    expect(page.locator("[data-testid='node-row'][data-uid='aaaa0001']")).to_be_visible()

    # Change to vault B without reloading: the index must drop vault A's note.
    page.locator(RAIL_SETUP).click()
    page.locator("[data-testid='setup-vault-change']").click()
    page.locator("[data-testid='setup-vault-input']").fill(str(vault_b))
    page.locator("[data-testid='setup-action']").click()
    expect(page.locator("[data-testid='setup-vault-kind']")).to_have_attribute("data-state", "vault")

    page.locator("[data-testid='rail-row'][data-rail-id='all']").click()
    expect(page.locator("[data-testid='index-empty']")).to_be_visible()
    expect(page.locator("[data-testid='node-row']")).to_have_count(0)


def test_setup_names_an_existing_empty_folder(unpinned_page, tmp_path):
    target = tmp_path / "vault-folder"
    target.mkdir()

    unpinned_page.locator(RAIL_SETUP).click()
    expect(unpinned_page.locator("[data-testid='setup-vault-input']")).to_be_visible()

    unpinned_page.locator("[data-testid='setup-vault-input']").fill(str(target))
    unpinned_page.locator("[data-testid='setup-action']").click()

    expect(unpinned_page.locator("[data-testid='setup-vault-kind']")).to_have_attribute(
        "data-state", "folder"
    )
    expect(unpinned_page.locator("[data-testid='setup-vault-kind']")).to_contain_text(
        "not a vault"
    )


def test_setup_adopts_an_existing_vault(unpinned_page, tmp_path):
    target = tmp_path / "vault-existing"
    target.mkdir()
    (target / "meta").mkdir()

    unpinned_page.locator(RAIL_SETUP).click()
    expect(unpinned_page.locator("[data-testid='setup-vault-input']")).to_be_visible()

    unpinned_page.locator("[data-testid='setup-vault-input']").fill(str(target))
    unpinned_page.locator("[data-testid='setup-action']").click()

    expect(unpinned_page.locator("[data-testid='setup-vault-kind']")).to_have_attribute(
        "data-state", "vault"
    )
    expect(unpinned_page.locator("[data-testid='setup-vault-kind']")).to_contain_text(
        "Already a vault"
    )


def test_setup_requires_confirm_for_a_non_vault_non_empty_folder(unpinned_page, tmp_path):
    """A folder that exists, is not a vault, and has files must not be written
    into until the user confirms — "Set up" inspects it first and holds off."""
    target = tmp_path / "not-a-vault"
    target.mkdir()
    (target / "notes.txt").write_text("keep me", encoding="utf-8")

    unpinned_page.locator(RAIL_SETUP).click()
    expect(unpinned_page.locator("[data-testid='setup-vault-input']")).to_be_visible()

    unpinned_page.locator("[data-testid='setup-vault-input']").fill(str(target))
    unpinned_page.locator("[data-testid='setup-action']").click()

    confirm = unpinned_page.locator("[data-testid='setup-vault-confirm']")
    expect(confirm).to_be_visible()
    expect(unpinned_page.locator("[data-testid='setup-vault-inspect']")).to_have_attribute(
        "data-state", "folder"
    )
    expect(confirm).to_contain_text("not a vault")
    expect(unpinned_page.locator("[data-testid='setup-item'][data-id='vault']")).to_have_attribute(
        "data-done", "todo"
    )
    assert not (target / "meta").exists()

    unpinned_page.locator("[data-testid='setup-vault-confirm-yes']").click()

    expect(unpinned_page.locator("[data-testid='setup-vault-kind']")).to_have_attribute(
        "data-state", "folder"
    )
    assert (target / "meta").is_dir()
    assert (target / "notes.txt").exists()


def test_setup_cancel_leaves_a_non_vault_folder_untouched(unpinned_page, tmp_path):
    """Cancelling the confirm writes nothing and keeps the vault item to-do."""
    target = tmp_path / "keep-out"
    target.mkdir()
    (target / "photos").mkdir()

    unpinned_page.locator(RAIL_SETUP).click()
    unpinned_page.locator("[data-testid='setup-vault-input']").fill(str(target))
    unpinned_page.locator("[data-testid='setup-action']").click()

    expect(unpinned_page.locator("[data-testid='setup-vault-confirm']")).to_be_visible()
    unpinned_page.locator("[data-testid='setup-vault-confirm-no']").click()

    expect(unpinned_page.locator("[data-testid='setup-vault-confirm']")).to_have_count(0)
    assert not (target / "meta").exists()
    expect(unpinned_page.locator("[data-testid='setup-item'][data-id='vault']")).to_have_attribute(
        "data-done", "todo"
    )


# ---------------------------------------------------------------------------
# review_before_save is a global force the shared api_server deliberately leaves
# unset. These tests start their own server with LOCI_REVIEW_BEFORE_SAVE=true so
# the UI can show the override instead of claiming automatic saving is on.
# ---------------------------------------------------------------------------

@pytest.fixture
def review_forced_server(web_server, server_logs, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    env = {
        **os.environ,
        "LOCI_VAULT_ROOT": str(vault),
        "LOCI_STATIC_DIR": str(APP_DIR / "dist"),
        "LOCI_API_TOKEN": E2E_API_TOKEN,
        "LOCI_REVIEW_BEFORE_SAVE": "true",
    }

    def ready_problem(body):
        try:
            payload = json.loads(body)
        except ValueError:
            return f"/api/setup-status returned non-JSON: {body[:200]!r}"
        if payload.get("review_forced") is not True:
            return f"review_forced unexpectedly false: {payload!r}"
        return None

    proc, url = _start_server(
        "review-forced-server",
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
def review_forced_page(page, review_forced_server):
    page.goto(review_forced_server, wait_until="domcontentloaded")
    page.wait_for_selector(RAIL_SETUP)
    return page


def test_review_forced_is_explained_on_setup_and_settings(review_forced_page):
    review_forced_page.locator(RAIL_SETUP).click()
    auto = review_forced_page.locator("[data-testid='setup-item'][data-id='automatic-saving']")
    expect(auto).to_have_attribute("data-done", "todo")
    expect(auto.locator("[data-testid='setup-review-forced']")).to_contain_text("review_before_save")

    review_forced_page.locator(RAIL_SETTINGS).click()
    expect(review_forced_page.locator("[data-testid='settings-review-forced']")).to_contain_text(
        "review_before_save"
    )
    expect(review_forced_page.locator("[data-testid='settings-automatic-toggle']")).not_to_be_checked()
