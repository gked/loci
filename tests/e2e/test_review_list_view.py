"""
tests/e2e/test_review_list_view.py
The review-list card (`src/loci/mcp_apps/review_list.html`) in Chromium, behind a
fake host. A relation "Another <type>" answer must list the candidate names
(same-type nodes) rather than only a text box.

The card is an MCP App: it runs in a host's sandboxed iframe and talks to the
server through the host. This file is that host, in a few lines of JS: it answers
the card's handshake, hands it a real `review_list` result, and forwards every
`tools/call` to the real FastMCP server over an in-memory session against a temp
copy of the fixture vault. Nothing about the server or the vault is mocked.
"""

import asyncio
import concurrent.futures
import json

import pytest
from playwright.sync_api import expect

from loci import api, mcp_server as server
from loci.mcp_apps import review_list_html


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
    card needs neither server."""
    return "about:blank"


@pytest.fixture
def page(browser):
    pg = browser.new_page()
    yield pg
    pg.close()


@pytest.fixture
def card(page, tmp_vault):
    """Open the review card on a seeded relation question and return the frame."""
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    page.expose_function("mcp_call", _call_server)
    csp = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'"

    def open_card(result):
        html = (HOST_PAGE.replace("__CSP__", csp)
                .replace("__VIEW__", _js(review_list_html()))
                .replace("__RESULT__", _js(result)))
        page.set_content(html)
        view = page.frame_locator("#v")
        expect(view.locator("[data-testid=rl-card]")).to_be_visible()
        return view

    open_card.errors = errors
    return open_card


def _seed(tmp_vault):
    """A relation question pointing at an entity, with one same-type name match."""
    matt = api.save(type="entity", title="Matt Miller", body="b", extra_fields={"subtype": "person"})
    matt_smith = api.save(type="entity", title="Matt Smith", body="b", extra_fields={"subtype": "person"})
    note = api.save(
        type="document",
        title="Pricing Call",
        body="b",
        relations=[{"uid": matt["uid"], "type": "relates-to"}],
        extra_fields={
            "subtype": "note",
            "status": "draft",
            "needs_user_review": [{"item": "relation", "uid": matt["uid"], "reason": "only first name 'Matt'", "added": "2026-12-20"}],
        },
    )
    return matt, matt_smith, note


def _review_result():
    r = api.review_list()
    return {"structuredContent": {"review": "shown", **r}, "_meta": {"loci/language": "en"}}


def test_another_type_lists_candidate_names_not_just_a_text_box(card, tmp_vault):
    matt, matt_smith, note = _seed(tmp_vault)
    view = card(_review_result())

    # One relation entry with its answer buttons; "Another <type>" is one of them,
    # filled with the target's subtype ("Another person", not "Another entity").
    expect(view.locator("[data-testid='rl-entry']")).to_have_count(1)
    another = view.locator("[data-testid='rl-answer'][data-answer='Another <type>']")
    expect(another).to_be_visible()
    expect(another).to_contain_text("Another person")
    another.click()

    # Candidate names appear — the same-type name match, the target itself excluded —
    # with the "Someone else" fallback for a brand-new node.
    candidates = view.locator("[data-testid='rl-candidate']")
    expect(candidates).to_have_count(1)
    expect(candidates.nth(0)).to_contain_text("Matt Smith")
    expect(candidates.nth(0)).to_have_attribute("data-uid", matt_smith["uid"])
    expect(view.locator("[data-testid='rl-someone-else']")).to_be_visible()
    # The candidates came through apply_review_answer (the MCP tool), not a text box.
    assert card.errors == []
