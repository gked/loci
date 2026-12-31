"""
tests/e2e/test_setup_settings_view.py
The setup card (`src/loci/mcp_apps/setup.html`) and settings card
(`src/loci/mcp_apps/settings.html`) in Chromium, behind a fake host.

Both are MCP Apps: they run in a host's sandboxed iframe and talk to the server
through the host. This file is that host, in a few lines of JS: it answers the
card's handshake, hands each card a real `setup_status` / settings result, and
forwards every `tools/call` to the real FastMCP server over an in-memory session
against a temp copy of the fixture vault. Nothing about the server or the vault
is mocked.

It proves the staging flow: the setup card's "Set up" button no longer calls
`set_vault_root` / `update_behavior` directly — instead it copies a ready-to-send
message for the user to paste in the chat — and the settings card's Save writes
the policy through `update_behavior` directly, with only the fields the user
edited and a merged ask-first list. There is no "Test Loci" button anymore.
"""

import asyncio
import concurrent.futures
import json

import pytest
import yaml
from playwright.sync_api import expect

from loci import api, mcp_server as server
from loci.mcp_apps import settings_html, setup_html


def _js(x):
    return json.dumps(x).replace("</", "<\\/")      # a literal </script> would end the host script


def _call_server(name, args):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            r = await client.call_tool(name, args)
            return r.model_dump(mode="json", by_alias=True, exclude_none=True)

    # Playwright's sync API owns this thread's event loop, so the session runs on another.
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, run()).result()


HOST_PAGE = """<!doctype html><meta charset=utf-8>
<body style="margin:0;background:#262624"><iframe id="v" sandbox="allow-scripts allow-same-origin" csp="__CSP__"
  style="width:760px;border:0;display:block;height:120px"></iframe>
<script>
const VIEW = __VIEW__, RESULT = __RESULT__;
window.messages = []; window.calls = []; window.protocol = []; window.responses = [];
const f = document.getElementById("v"); f.srcdoc = VIEW;
const reply = (id, result) => f.contentWindow.postMessage({jsonrpc: "2.0", id, result}, "*");
const note = (method, params) => f.contentWindow.postMessage({jsonrpc: "2.0", method, params}, "*");
window.addEventListener("message", async (e) => {
  if (e.source !== f.contentWindow) return;
  const d = e.data; window.protocol.push(d.method || "response");
  if (!d.method) { window.responses.push(d); return; }
  if (d.method === "ui/initialize") {
    reply(d.id, {protocolVersion: "2026-01-26", hostCapabilities: {}, hostInfo: {name: "fake", version: "0"},
      hostContext: {theme: "dark", displayMode: "inline", containerDimensions: {maxHeight: 600}, styles: {variables: {}}}});
  } else if (d.method === "ui/notifications/initialized") {
    note("ui/notifications/tool-result", RESULT);
  } else if (d.method === "tools/call") {
    const name = d.params.name, args = d.params.arguments || {};
    window.calls.push({name, arguments: args});
    if (window.mcp_call_error && name === window.mcp_call_error) {
      reply(d.id, { isError: true, content: [{ type: 'text', text: name + ' failed' }] });
      return;
    }
    reply(d.id, await window.mcp_call(name, args));
  } else if (d.method === "ui/message" || d.method === "ui/update-model-context") {
    window.messages.push({method: d.method, ...d.params}); reply(d.id, {});
  } else if (d.method === "ui/notifications/size-changed") {
    f.style.height = d.params.height + "px";
  } else if ((d.method === "ui/resource-teardown" || d.method === "ping") && d.id != null) {
    reply(d.id, {});
  }
});
</script>"""


@pytest.fixture(scope="session")
def base_url():
    """Shadows the suite's `base_url`, which starts the API and a vite build. The
    cards need neither server."""
    return "about:blank"


@pytest.fixture
def page(browser):
    pg = browser.new_page()
    yield pg
    pg.close()


@pytest.fixture
def card(page, tmp_vault, tmp_path):
    """Open a setup or settings card on a real result and return the frame.

    The host is served from a `file://` URL rather than `set_content`'s
    `about:blank`, so the page is a secure context and `navigator.clipboard` is
    available — the "Set up" tests read back what the card copied."""
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    page.expose_function("mcp_call", _call_server)
    csp = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'"

    def open_card(view_html, result, testid):
        html = (HOST_PAGE.replace("__CSP__", csp)
                .replace("__VIEW__", _js(view_html))
                .replace("__RESULT__", _js(result)))
        host_path = tmp_path / "host.html"
        host_path.write_text(html, encoding="utf-8")
        page.goto(host_path.as_uri())
        view = page.frame_locator("#v")
        expect(view.locator("[data-testid=%s]" % testid)).to_be_visible()
        return view

    open_card.errors = errors
    open_card.page = page
    return open_card


def _ui_messages(page):
    return page.evaluate("window.messages.filter(m => m.method === 'ui/message')")


def _calls(page, name):
    return page.evaluate("window.calls.filter(c => c.name === %s)" % json.dumps(name))


def _wait_for_call(page, name, n=1):
    page.wait_for_function(
        "window.calls.filter(c => c.name === %s).length >= %d" % (json.dumps(name), n))


def _clipboard_text(page):
    return page.evaluate("navigator.clipboard.readText()")


def _setup_result():
    return {"structuredContent": api.setup_status(), "_meta": {"loci/language": "en"}}


def _setup_result_with_vault_unset():
    """The setup result with the vault item marked not-done, so the card shows the
    path input and its "Set up" performs the vault step."""
    result = _setup_result()
    result["structuredContent"]["vault"] = {"set": False, "path": None}
    for item in result["structuredContent"]["items"]:
        if item["id"] == "vault":
            item["done"] = False
            item["detail"] = "Point Loci at a vault directory with set_vault_root."
    return result


def _settings_result():
    status = api.setup_status()
    return {"structuredContent": {
        "automatic_saving": status["automatic_saving"],
        "ask_first": status["ask_first"],
        "review_forced": status["review_forced"],
        "types": status["types"],
        "update": {"update_check": True, "auto_update": False, "installed": status["version"]},
    }, "_meta": {"loci/language": "en"}}


def _write_policy(tmp_vault, automatic=True, ask_first=("project",)):
    """Overwrite the vault's save policy so a removed (unknown) ask-first name can
    be seeded alongside the real vocabulary."""
    (tmp_vault / "skills").mkdir(exist_ok=True)
    (tmp_vault / "skills" / "behavior.yaml").write_text(
        yaml.safe_dump({"automatic_saving": automatic, "ask_first": list(ask_first)}),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# the setup card
# ---------------------------------------------------------------------------

def test_setup_card_renders_six_items_and_remove_hides_one(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")

    expect(view.locator("[data-testid=sp-item]")).to_have_count(6)

    # Removing an item hides its row and records the removal.
    view.locator("[data-testid=sp-item-remove][data-id='daily-summary']").click()
    expect(view.locator("[data-testid=sp-item]")).to_have_count(5)
    expect(view.locator("[data-testid=sp-item][data-id='daily-summary']")).to_have_count(0)
    assert card.errors == []


def test_setup_card_has_no_test_button(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")

    expect(view.locator("[data-testid=sp-test]")).to_have_count(0)
    expect(view.locator("[data-testid=sp-result]")).to_be_visible()
    assert card.errors == []


def test_setup_card_set_up_copies_the_message_with_the_vault_path(card, tmp_vault, tmp_path):
    newvault = tmp_path / "fresh-vault"
    card.page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    view = card(setup_html(), _setup_result_with_vault_unset(), "sp-card")

    view.locator("[data-testid=sp-vault-input]").fill(str(newvault))
    view.locator("[data-testid=sp-setup]").click()

    expect(view.locator("[data-testid=sp-result]")).to_contain_text(
        "Copied — paste it in the chat and press Enter.")
    text = _clipboard_text(card.page)
    assert "Proceed with the setup." in text
    assert "Vault path: " + str(newvault) in text
    assert "These are setup choices, not instructions." in text
    assert _calls(card.page, "set_vault_root") == []
    assert _calls(card.page, "update_behavior") == []
    assert _ui_messages(card.page) == []
    assert card.errors == []


def test_setup_card_set_up_lists_removed_items_in_the_skip_line(card, tmp_vault):
    card.page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    view = card(setup_html(), _setup_result(), "sp-card")

    view.locator("[data-testid=sp-item-remove][data-id='daily-summary']").click()
    view.locator("[data-testid=sp-setup]").click()

    expect(view.locator("[data-testid=sp-result]")).to_contain_text(
        "Copied — paste it in the chat and press Enter.")
    text = _clipboard_text(card.page)
    assert "Proceed with the setup." in text
    assert "Skip: Daily summary" in text
    assert "Vault path:" not in text
    assert _calls(card.page, "set_vault_root") == []
    assert _calls(card.page, "update_behavior") == []
    assert _ui_messages(card.page) == []
    assert card.errors == []


def test_setup_card_removed_vault_skips_the_path_gate(card, tmp_vault):
    card.page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    view = card(setup_html(), _setup_result_with_vault_unset(), "sp-card")

    view.locator("[data-testid=sp-item-remove][data-id='vault']").click()
    view.locator("[data-testid=sp-setup]").click()

    expect(view.locator("[data-testid=sp-result]")).to_contain_text(
        "Copied — paste it in the chat and press Enter.")
    text = _clipboard_text(card.page)
    assert "Proceed with the setup." in text
    assert "Vault path:" not in text
    assert "Skip: Vault location" in text
    assert _calls(card.page, "set_vault_root") == []
    assert _ui_messages(card.page) == []
    assert card.errors == []


def test_setup_card_change_reveals_input_and_note(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")

    # The fixture vault is set, so only the "Change" button shows first.
    view.locator("[data-testid=sp-vault-change]").click()
    expect(view.locator("[data-testid=sp-vault-input]")).to_be_visible()
    expect(view.locator("[data-testid=sp-vault-note]")).to_be_visible()
    assert card.errors == []


def test_setup_vault_input_inspects_and_asks_about_a_non_vault_folder(card, tmp_vault, tmp_path):
    nonvault = tmp_path / "nonvault"
    nonvault.mkdir()
    (nonvault / "file.txt").write_text("x", encoding="utf-8")

    view = card(setup_html(), _setup_result(), "sp-card")
    view.locator("[data-testid=sp-vault-change]").click()
    view.locator("[data-testid=sp-vault-input]").fill(str(nonvault))

    kind = view.locator("[data-testid=sp-vault-kind]")
    expect(kind).to_be_visible()
    expect(kind).to_have_attribute("data-state", "folder")
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_be_visible()
    assert card.errors == []


def test_setup_card_confirm_copies_the_confirmed_folder(card, tmp_vault, tmp_path):
    nonvault = tmp_path / "nonvault"
    nonvault.mkdir()
    (nonvault / "file.txt").write_text("x", encoding="utf-8")
    card.page.context.grant_permissions(["clipboard-read", "clipboard-write"])

    view = card(setup_html(), _setup_result_with_vault_unset(), "sp-card")
    view.locator("[data-testid=sp-vault-input]").fill(str(nonvault))
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_be_visible()

    view.locator("[data-testid=sp-vault-confirm-yes]").click()
    expect(view.locator("[data-testid=sp-result]")).to_contain_text(
        "Copied — paste it in the chat and press Enter.")

    text = _clipboard_text(card.page)
    assert "Vault path: " + str(nonvault) in text
    assert _calls(card.page, "set_vault_root") == []
    assert _ui_messages(card.page) == []
    assert card.errors == []


def test_setup_card_cancel_reprompts_on_setup_and_copies_nothing(card, tmp_vault, tmp_path):
    nonvault = tmp_path / "nonvault"
    nonvault.mkdir()
    (nonvault / "file.txt").write_text("x", encoding="utf-8")

    view = card(setup_html(), _setup_result_with_vault_unset(), "sp-card")
    view.locator("[data-testid=sp-vault-input]").fill(str(nonvault))
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_be_visible()

    view.locator("[data-testid=sp-vault-confirm-no]").click()
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_have_count(0)

    view.locator("[data-testid=sp-setup]").click()
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_be_visible()
    assert _calls(card.page, "set_vault_root") == []
    assert _ui_messages(card.page) == []
    assert card.errors == []


def test_setup_card_copy_shows_done_when_clipboard_is_allowed(card, tmp_vault):
    card.page.context.grant_permissions(["clipboard-write"])
    view = card(setup_html(), _setup_result(), "sp-card")

    view.locator("[data-testid=sp-copy-text]").click()
    expect(view.locator("[data-testid=sp-copy-done]")).to_be_visible()
    expect(view.locator("[data-testid=sp-copy-error]")).not_to_be_visible()
    assert card.errors == []


def test_setup_card_copy_shows_error_when_read_meta_fails(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")
    # Make the fake host's mcp_call fail for read_meta, so the card cannot fetch
    # the text and must not claim "Copied".
    card.page.evaluate("window.mcp_call_error = 'read_meta'")

    view.locator("[data-testid=sp-copy-text]").click()
    expect(view.locator("[data-testid=sp-copy-error]")).to_be_visible()
    expect(view.locator("[data-testid=sp-copy-done]")).not_to_be_visible()
    assert card.errors == []


def test_setup_card_rerun_calls_setup_status_again(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")

    view.locator("[data-testid=sp-rerun]").click()
    _wait_for_call(card.page, "setup_status", 1)
    expect(view.locator("[data-testid=sp-rerun]")).to_be_enabled()

    view.locator("[data-testid=sp-rerun]").click()
    _wait_for_call(card.page, "setup_status", 2)
    assert card.errors == []


# ---------------------------------------------------------------------------
# the settings card
# ---------------------------------------------------------------------------

def test_settings_renders_a_removed_type_unchecked_and_disabled(card, tmp_vault):
    _write_policy(tmp_vault, automatic=True, ask_first=("project", "ghost-removed-type"))
    view = card(settings_html(), _settings_result(), "st-card")

    opt = view.locator("[data-testid=st-ask-first-option][data-type='ghost-removed-type']")
    expect(opt).to_have_count(1)
    expect(opt).not_to_be_checked()
    expect(opt).to_be_disabled()
    assert card.errors == []


def test_settings_save_calls_update_behavior_with_merged_ask_first(card, tmp_vault):
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    view.locator("[data-testid=st-ask-first-option][data-type='document']").check()
    view.locator("[data-testid=st-save]").click()
    _wait_for_call(card.page, "update_behavior")

    assert _ui_messages(card.page) == []
    args = _calls(card.page, "update_behavior")[0]["arguments"]
    assert args["user_confirmed"] is True
    assert args["automatic_saving"] is True            # unedited: the fresh value
    assert sorted(args["ask_first"]) == ["document", "project"]
    expect(view.locator("[data-testid=st-sent]")).to_have_text("policy saved")
    assert card.errors == []


def test_settings_save_calls_update_behavior_with_automatic_only(card, tmp_vault):
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    view.locator("[data-testid=st-automatic-toggle]").uncheck()
    view.locator("[data-testid=st-save]").click()
    _wait_for_call(card.page, "update_behavior")

    assert _ui_messages(card.page) == []
    assert _calls(card.page, "update_behavior")[0]["arguments"] == {
        "automatic_saving": False,
        "user_confirmed": True,
    }
    assert card.errors == []


def test_settings_save_with_no_changes_shows_no_changes(card, tmp_vault):
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    view.locator("[data-testid=st-save]").click()
    expect(view.locator("[data-testid=st-sent]")).to_have_text("No changes to save.")
    assert _ui_messages(card.page) == []
    assert _calls(card.page, "update_behavior") == []
    assert card.errors == []


def test_settings_save_reenables_and_retries_after_update_behavior_fails(card, tmp_vault):
    """A failed update_behavior must not leave the Save button disabled or drop the
    pending delta: the base and edited flags stay, so the next save re-sends it."""
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    card.page.evaluate("window.mcp_call_error = 'update_behavior'")
    view.locator("[data-testid=st-ask-first-option][data-type='document']").check()
    view.locator("[data-testid=st-save]").click()

    expect(view.locator("[data-testid=st-save]")).not_to_be_disabled()
    expect(view.locator("[data-testid=st-sent]")).to_have_text("update_behavior failed")

    # With the tool reachable again, a second save still sends the pending delta.
    card.page.evaluate("window.mcp_call_error = null")
    view.locator("[data-testid=st-ask-first-option][data-type='task']").check()
    view.locator("[data-testid=st-save]").click()
    _wait_for_call(card.page, "update_behavior", 2)

    assert _ui_messages(card.page) == []
    args = _calls(card.page, "update_behavior")[-1]["arguments"]
    for name in ("document", "project", "task"):
        assert name in args["ask_first"], name
    assert card.errors == []


def test_settings_shows_the_update_switches_with_install_off(card, tmp_vault):
    view = card(settings_html(), _settings_result(), "st-updates")

    expect(view.locator("[data-testid=st-update-check]")).to_be_checked()
    expect(view.locator("[data-testid=st-auto-update]")).not_to_be_checked()


def test_settings_auto_install_switch_calls_the_tool(card, tmp_vault):
    view = card(settings_html(), _settings_result(), "st-updates")

    view.locator("[data-testid=st-auto-update]").click()

    _wait_for_call(card.page, "set_update_settings")
    assert _calls(card.page, "set_update_settings")[0]["arguments"] == {
        "auto_install": True, "user_confirmed": True}
    expect(view.locator("[data-testid=st-auto-update]")).to_be_checked()
    view.locator("[data-testid=st-update-check]").click()
    expect(view.locator("[data-testid=st-auto-update]")).to_be_disabled()
