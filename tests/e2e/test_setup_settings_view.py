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

It proves the Gate-2 fixes: the setup card is interactive (remove an item, then
"Set up" sends one message naming the remaining ids and omitting the removed one;
"Test Loci" sends its own message), and the settings card sends only the fields
the user changed (an ask-first edit sends no `automatic_saving:` line and vice
versa) and renders a removed/unknown type unchecked and disabled.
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
<body style="margin:0;background:#262624"><iframe id="v" sandbox="allow-scripts" csp="__CSP__"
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
  } else if (d.method === "ui/message" && window.refuse_message) {
    f.contentWindow.postMessage({jsonrpc: "2.0", id: d.id, error: {code: -32000, message: "refused"}}, "*");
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
def card(page, tmp_vault):
    """Open a setup or settings card on a real result and return the frame."""
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    page.expose_function("mcp_call", _call_server)
    csp = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'"

    def open_card(view_html, result, testid):
        html = (HOST_PAGE.replace("__CSP__", csp)
                .replace("__VIEW__", _js(view_html))
                .replace("__RESULT__", _js(result)))
        page.set_content(html)
        view = page.frame_locator("#v")
        expect(view.locator("[data-testid=%s]" % testid)).to_be_visible()
        return view

    open_card.errors = errors
    open_card.page = page
    return open_card


def _ui_messages(page):
    return page.evaluate("window.messages.filter(m => m.method === 'ui/message')")


def _wait_for_messages(page, n):
    page.wait_for_function("window.messages.filter(m => m.method === 'ui/message').length >= %d" % n)


def _setup_result():
    return {"structuredContent": api.setup_status(), "_meta": {"loci/language": "en"}}


def _settings_result():
    status = api.setup_status()
    return {"structuredContent": {
        "automatic_saving": status["automatic_saving"],
        "ask_first": status["ask_first"],
        "review_forced": status["review_forced"],
        "types": status["types"],
    }, "_meta": {"loci/language": "en"}}


def _write_policy(tmp_vault, automatic=True, ask_first=("project",)):
    """Overwrite the vault's save policy so a removed (unknown) ask-first name can
    be seeded alongside the real vocabulary."""
    (tmp_vault / "skills").mkdir(exist_ok=True)
    (tmp_vault / "skills" / "behavior.yaml").write_text(
        yaml.safe_dump({"automatic_saving": automatic, "ask_first": list(ask_first)}),
        encoding="utf-8",
    )


def test_setup_card_renders_six_items_and_remove_hides_one(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")

    expect(view.locator("[data-testid=sp-item]")).to_have_count(6)

    # Removing an item hides its row and records the removal.
    view.locator("[data-testid=sp-item-remove][data-id='daily-summary']").click()
    expect(view.locator("[data-testid=sp-item]")).to_have_count(5)
    expect(view.locator("[data-testid=sp-item][data-id='daily-summary']")).to_have_count(0)
    assert card.errors == []


def test_setup_card_sends_one_message_naming_remaining_items(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")
    view.locator("[data-testid=sp-item-remove][data-id='daily-summary']").click()

    view.locator("[data-testid=sp-setup]").click()
    _wait_for_messages(card.page, 1)
    messages = _ui_messages(card.page)
    assert len(messages) == 1

    text = messages[0]["content"]["text"]
    assert "Approved items: vault, automatic-saving, old-rules, agent-instructions, app-permission" in text
    assert "Removed items: daily-summary" in text
    assert "read_meta(file=\"agent-instructions\")" in text
    assert card.errors == []


def test_setup_card_test_loci_sends_its_own_message(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")

    view.locator("[data-testid=sp-test]").click()
    _wait_for_messages(card.page, 1)
    messages = _ui_messages(card.page)
    assert len(messages) == 1

    text = messages[0]["content"]["text"]
    assert "Test Loci" in text
    assert "test_loci" in text
    assert card.errors == []


def test_settings_renders_a_removed_type_unchecked_and_disabled(card, tmp_vault):
    _write_policy(tmp_vault, automatic=True, ask_first=("project", "ghost-removed-type"))
    view = card(settings_html(), _settings_result(), "st-card")

    opt = view.locator("[data-testid=st-ask-first-option][data-type='ghost-removed-type']")
    expect(opt).to_have_count(1)
    expect(opt).not_to_be_checked()
    expect(opt).to_be_disabled()
    assert card.errors == []


def test_settings_sends_only_ask_first_when_only_that_changed(card, tmp_vault):
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    view.locator("[data-testid=st-ask-first-option][data-type='document']").check()
    view.locator("[data-testid=st-save]").click()
    _wait_for_messages(card.page, 1)
    messages = _ui_messages(card.page)
    assert len(messages) == 1

    text = messages[0]["content"]["text"]
    assert "ask_first:" in text
    assert "automatic_saving:" not in text
    assert card.errors == []


def test_settings_sends_only_automatic_when_only_that_changed(card, tmp_vault):
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    view.locator("[data-testid=st-automatic-toggle]").uncheck()
    view.locator("[data-testid=st-save]").click()
    _wait_for_messages(card.page, 1)
    messages = _ui_messages(card.page)
    assert len(messages) == 1

    text = messages[0]["content"]["text"]
    assert "automatic_saving: false" in text
    assert "ask_first:" not in text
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


def test_setup_card_confirm_sends_the_confirmed_note(card, tmp_vault, tmp_path):
    nonvault = tmp_path / "nonvault"
    nonvault.mkdir()
    (nonvault / "file.txt").write_text("x", encoding="utf-8")

    view = card(setup_html(), _setup_result(), "sp-card")
    view.locator("[data-testid=sp-vault-change]").click()
    view.locator("[data-testid=sp-vault-input]").fill(str(nonvault))
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_be_visible()

    view.locator("[data-testid=sp-vault-confirm-yes]").click()
    _wait_for_messages(card.page, 1)
    messages = _ui_messages(card.page)
    assert len(messages) == 1

    text = messages[0]["content"]["text"]
    assert "Vault path:" in text
    assert "confirmed setting it up as a vault anyway" in text
    assert card.errors == []


def test_setup_card_cancel_reprompts_on_setup_and_sends_nothing(card, tmp_vault, tmp_path):
    nonvault = tmp_path / "nonvault"
    nonvault.mkdir()
    (nonvault / "file.txt").write_text("x", encoding="utf-8")

    view = card(setup_html(), _setup_result(), "sp-card")
    view.locator("[data-testid=sp-vault-change]").click()
    view.locator("[data-testid=sp-vault-input]").fill(str(nonvault))
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_be_visible()

    view.locator("[data-testid=sp-vault-confirm-no]").click()
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_have_count(0)

    view.locator("[data-testid=sp-setup]").click()
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_be_visible()
    assert _ui_messages(card.page) == []
    assert card.errors == []


def test_setup_card_removed_vault_after_confirm_still_sends_no_path(card, tmp_vault, tmp_path):
    nonvault = tmp_path / "nonvault"
    nonvault.mkdir()
    (nonvault / "file.txt").write_text("x", encoding="utf-8")

    view = card(setup_html(), _setup_result(), "sp-card")
    view.locator("[data-testid=sp-vault-change]").click()
    view.locator("[data-testid=sp-vault-input]").fill(str(nonvault))
    expect(view.locator("[data-testid=sp-vault-confirm]")).to_be_visible()

    view.locator("[data-testid=sp-item-remove][data-id='vault']").click()
    view.locator("[data-testid=sp-setup]").click()
    _wait_for_messages(card.page, 1)
    messages = _ui_messages(card.page)
    assert len(messages) == 1

    text = messages[0]["content"]["text"]
    assert "Vault path:" not in text
    assert "Removed items: vault" in text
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
    card.page.wait_for_function("window.calls.filter(c => c.name === 'setup_status').length >= 1")
    expect(view.locator("[data-testid=sp-rerun]")).to_be_enabled()

    view.locator("[data-testid=sp-rerun]").click()
    card.page.wait_for_function("window.calls.filter(c => c.name === 'setup_status').length >= 2")
    assert card.errors == []


def test_setup_card_removed_vault_sends_no_vault_path_line(card, tmp_vault):
    view = card(setup_html(), _setup_result(), "sp-card")

    view.locator("[data-testid=sp-item-remove][data-id='vault']").click()
    view.locator("[data-testid=sp-setup]").click()
    _wait_for_messages(card.page, 1)
    messages = _ui_messages(card.page)
    assert len(messages) == 1

    text = messages[0]["content"]["text"]
    assert "Vault path:" not in text
    assert card.errors == []


def test_settings_save_with_no_changes_sends_no_message(card, tmp_vault):
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    view.locator("[data-testid=st-save]").click()
    expect(view.locator("[data-testid=st-sent]")).to_have_text("No changes to save.")
    assert _ui_messages(card.page) == []
    assert card.errors == []


def test_settings_save_reenables_after_a_refused_message(card, tmp_vault):
    """Medium 1: a refused ui/message must not leave the Save button disabled.
    The card used to re-render (and thus re-enable) only on the "sent" outcome,
    so the "context"/"unconfirmed"/"false" paths stuck the button disabled."""
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    card.page.evaluate("window.refuse_message = true")
    view.locator("[data-testid=st-ask-first-option][data-type='document']").check()
    view.locator("[data-testid=st-save]").click()

    expect(view.locator("[data-testid=st-save]")).not_to_be_disabled()

    # With the host reachable again, a second save still sends the pending delta.
    card.page.evaluate("window.refuse_message = false")
    view.locator("[data-testid=st-ask-first-option][data-type='task']").check()
    view.locator("[data-testid=st-save]").click()
    _wait_for_messages(card.page, 1)
    assert len(_ui_messages(card.page)) == 1
    assert "ask_first:" in _ui_messages(card.page)[0]["content"]["text"]
    assert card.errors == []


def test_settings_save_resends_pending_ask_first_delta(card, tmp_vault):
    """Medium 2: a second save before the assistant applies the first must not
    drop the first change. The base only advances when a fresh setup_status read
    shows the desired value, so the delta stays pending and is re-sent."""
    _write_policy(tmp_vault, automatic=True, ask_first=("project",))
    view = card(settings_html(), _settings_result(), "st-card")

    view.locator("[data-testid=st-ask-first-option][data-type='entity']").check()
    view.locator("[data-testid=st-save]").click()
    _wait_for_messages(card.page, 1)

    view.locator("[data-testid=st-ask-first-option][data-type='task']").check()
    view.locator("[data-testid=st-save]").click()
    _wait_for_messages(card.page, 2)

    messages = _ui_messages(card.page)
    assert len(messages) == 2

    text = messages[1]["content"]["text"]
    for name in ("entity", "project", "task"):
        assert name in text, name
    assert card.errors == []
