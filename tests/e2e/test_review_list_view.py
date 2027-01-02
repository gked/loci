"""
tests/e2e/test_review_list_view.py
The review-list card (`src/loci/mcp_apps/review_list.html`) in Chromium, behind a
fake host. A relation "Another <type>" answer must list the candidate names
(same-type nodes) rather than only a text box; a simple answer must be applied
through `apply_review_answer` (not `ui/message`, which a Desktop host ignores);
an edit answer must be copied to the clipboard for the assistant instead.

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
def card(page, tmp_vault, tmp_path):
    """Open the review card on a seeded review result and return the frame.

    The host is served from a `file://` URL rather than `set_content`'s
    `about:blank`, so the page is a secure context and `navigator.clipboard` is
    available — the edit-answer tests read back what the card copied."""
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: m.type == "error" and errors.append(m.text))
    page.expose_function("mcp_call", _call_server)
    csp = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'"

    def open_card(result):
        html = (HOST_PAGE.replace("__CSP__", csp)
                .replace("__VIEW__", _js(review_list_html()))
                .replace("__RESULT__", _js(result)))
        host_path = tmp_path / "host.html"
        host_path.write_text(html, encoding="utf-8")
        page.goto(host_path.as_uri())
        view = page.frame_locator("#v")
        expect(view.locator("[data-testid=rl-card]")).to_be_visible()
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


def _seed_task(tmp_vault):
    """A task question ("user said 'maybe'") whose "Edit" answer opens the free-form box."""
    note = api.save(
        type="task",
        title="Send the plan",
        body="b",
        relations=[],
        extra_fields={
            "status": "todo",
            "subtype": "chore",
            "needs_user_review": [{"item": "task", "reason": "user said 'maybe'", "added": "2026-12-19"}],
        },
    )
    return note


def _seed_node(tmp_vault):
    """A node question (a note the agent was unsure about) whose "Change type"
    answer opens the free-form box."""
    note = api.save(
        type="document",
        title="Ambiguous Note",
        body="b",
        relations=[],
        extra_fields={
            "subtype": "note",
            "status": "draft",
            "needs_user_review": [{"item": "node", "reason": "user was away", "added": "2026-12-18"}],
        },
    )
    return note


def _review_result(language="en"):
    r = api.review_list()
    return {"structuredContent": {"review": "shown", **r}, "_meta": {"loci/language": language}}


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


def test_simple_answer_applies_directly_without_messaging_the_model(card, tmp_vault):
    matt, matt_smith, note = _seed(tmp_vault)
    view = card(_review_result())

    view.locator("[data-testid='rl-answer'][data-answer='Yes']").click()
    _wait_for_call(card.page, "apply_review_answer")

    args = _calls(card.page, "apply_review_answer")[0]["arguments"]
    assert args["user_confirmed"] is True
    assert args["answer"] == "Yes"
    assert args["kind"] == "relation"
    assert args["target_uid"] == matt["uid"]
    assert args["note_uids"] == [note["uid"]]
    assert args["reason"] == "only first name 'Matt'"
    assert "extra" not in args
    # The card applied the answer through tools/call; no ui/message reached the model.
    assert _ui_messages(card.page) == []
    expect(view.locator("[data-testid=rl-sent]")).to_have_text("Resolved")
    assert card.errors == []


def test_edit_answer_copies_to_clipboard_instead_of_messaging_the_model(card, tmp_vault):
    _seed_task(tmp_vault)
    card.page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    view = card(_review_result())

    freeform_input = view.locator("[data-testid='rl-freeform-input']")
    submit = view.locator("[data-testid='rl-freeform-submit']")
    # The free-form is hidden until an edit answer is chosen, so a user cannot
    # type into a box whose Send button is still disabled.
    expect(freeform_input).to_be_hidden()
    expect(submit).to_be_hidden()

    view.locator("[data-testid='rl-answer'][data-answer='Edit']").click()
    expect(freeform_input).to_be_visible()
    expect(submit).to_be_visible()
    # Arming reveals the box but leaves Send disabled until there is text.
    expect(submit).to_be_disabled()

    freeform_input.fill("make it clearer")
    expect(submit).to_be_enabled()
    submit.click()

    expect(view.locator("[data-testid=rl-sent]")).to_contain_text(
        "Copied — paste it in the chat and press Enter.")
    text = _clipboard_text(card.page)
    assert "A review-card answer arrived" in text
    assert "make it clearer" in text
    assert 'kind: "task"' in text
    assert "Apply the answer once with apply_review_answer" in text
    # The edit needs the assistant's reasoning: it is copied, not applied by the card.
    assert _calls(card.page, "apply_review_answer") == []
    assert _ui_messages(card.page) == []
    # The entry stays armed (not disabled) so the user can retry.
    expect(submit).to_be_enabled()
    assert card.errors == []


def test_freeform_hidden_until_change_type_arms_it(card, tmp_vault):
    _seed_node(tmp_vault)
    view = card(_review_result())

    freeform_input = view.locator("[data-testid='rl-freeform-input']")
    submit = view.locator("[data-testid='rl-freeform-submit']")
    expect(freeform_input).to_be_hidden()

    view.locator("[data-testid='rl-answer'][data-answer='Change type']").click()
    expect(freeform_input).to_be_visible()
    expect(submit).to_be_disabled()
    freeform_input.fill("article")
    expect(submit).to_be_enabled()
    assert card.errors == []


def test_someone_else_arms_the_freeform(card, tmp_vault):
    _seed(tmp_vault)
    view = card(_review_result())

    freeform_input = view.locator("[data-testid='rl-freeform-input']")
    expect(freeform_input).to_be_hidden()

    view.locator("[data-testid='rl-answer'][data-answer='Another <type>']").click()
    someone_else = view.locator("[data-testid='rl-someone-else']")
    expect(someone_else).to_be_visible()
    # The candidate picker itself does not reveal the free-form.
    expect(freeform_input).to_be_hidden()

    someone_else.click()
    expect(freeform_input).to_be_visible()
    assert card.errors == []


def _seed_archive_candidate(tmp_vault):
    """A done task last changed 200 days ago: review_list derives an archive entry."""
    from datetime import datetime, timedelta, timezone

    from loci.tools.frontmatter import load_frontmatter
    from loci.tools.write_file import serialize_frontmatter

    note = api.save(
        type="task",
        title="Old finished task",
        body="b",
        relations=[],
        extra_fields={"status": "done", "subtype": "chore"},
    )
    path = api._resolve_vault_path(note["uid"])
    fm, body = load_frontmatter(path.read_text(encoding="utf-8"))
    fm["updated_at"] = (datetime.now(timezone.utc) - timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%SZ")
    path.write_text(serialize_frontmatter(fm) + "\n" + body.lstrip("\n"), encoding="utf-8")
    return note


def test_archive_entry_renders_and_its_archive_answer_applies(card, tmp_vault):
    note = _seed_archive_candidate(tmp_vault)
    view = card(_review_result())

    entry = view.locator("[data-testid='rl-entry'][data-kind='archive']")
    expect(entry).to_have_count(1)
    expect(entry.locator("[data-testid='rl-question']")).to_contain_text("Archive this completed item?")
    expect(entry.locator("[data-testid='rl-kind']")).to_have_text("archive")

    entry.locator("[data-testid='rl-answer'][data-answer='Archive']").click()
    _wait_for_call(card.page, "apply_review_answer")

    args = _calls(card.page, "apply_review_answer")[0]["arguments"]
    assert args["kind"] == "archive"
    assert args["answer"] == "Archive"
    assert args["note_uids"] == [note["uid"]]
    expect(entry.locator("[data-testid=rl-sent]")).to_have_text("Resolved")
    assert api.get(note["uid"]).startswith("---")      # still readable
    assert "state: archived" in api.get(note["uid"])
    assert card.errors == []


def test_archive_entry_keep_writes_nothing_and_says_so(card, tmp_vault):
    note = _seed_archive_candidate(tmp_vault)
    before = api.get(note["uid"])
    view = card(_review_result())

    entry = view.locator("[data-testid='rl-entry'][data-kind='archive']")
    entry.locator("[data-testid='rl-answer'][data-answer='Keep']").click()
    _wait_for_call(card.page, "apply_review_answer")

    expect(entry.locator("[data-testid=rl-sent]")).to_have_text("Kept — stays on the review list")
    assert api.get(note["uid"]) == before
    # Keep leaves the entry answerable in the same card: Archive can follow.
    archive_button = entry.locator("[data-testid='rl-answer'][data-answer='Archive']")
    expect(archive_button).to_be_enabled()
    archive_button.click()
    _wait_for_call(card.page, "apply_review_answer", 2)
    calls = _calls(card.page, "apply_review_answer")
    assert calls[1]["arguments"]["kind"] == "archive"
    assert calls[1]["arguments"]["answer"] == "Archive"
    expect(entry.locator("[data-testid=rl-sent]")).to_have_text("Resolved")
    assert "state: archived" in api.get(note["uid"])
    assert card.errors == []


def test_archive_reason_is_translated_in_the_russian_card(card, tmp_vault):
    _seed_archive_candidate(tmp_vault)
    view = card(_review_result(language="ru-RU"))

    entry = view.locator("[data-testid='rl-entry'][data-kind='archive']")
    expect(entry.locator("[data-testid='rl-question']")).to_contain_text("Архивировать завершённый элемент?")
    expect(entry.locator("[data-testid='rl-kind']")).to_have_text("архив")
    reason = entry.locator("[data-testid='rl-reason']")
    expect(reason).to_contain_text("Готово ")
    expect(reason).to_contain_text("дн. назад")
    expect(entry.locator("[data-testid='rl-answer'][data-answer='Archive']")).to_contain_text("Архивировать")
    expect(entry.locator("[data-testid='rl-answer'][data-answer='Keep']")).to_contain_text("Оставить")
    assert card.errors == []
