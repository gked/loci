"""The View card (`src/loci/mcp_apps/show_note.html`) in Chromium behind a fake host."""
import json

import pytest
from playwright.sync_api import expect

from loci.mcp_apps import show_note_html

HOST = """<!doctype html><meta charset=utf-8>
<body style="margin:0"><iframe id="v" sandbox="allow-scripts" style="width:600px;border:0;height:40px"></iframe>
<script>
window.opened = []; window.refuse = false;
const f = document.getElementById("v"); f.srcdoc = __VIEW__;
const say = (m) => f.contentWindow.postMessage({jsonrpc: "2.0", ...m}, "*");
window.addEventListener("message", (e) => {
  const d = e.data;
  if (e.source !== f.contentWindow) return;
  if (d.method === "ui/initialize") say({id: d.id, result: {hostContext: {theme: "dark"}}});
  else if (d.method === "ui/notifications/initialized") say({method: "ui/notifications/tool-result", params: __RESULT__});
  else if (d.method === "ui/open-link") {
    window.opened.push(d.params.url);
    say(window.refuse ? {id: d.id, error: {message: "no"}} : {id: d.id, result: {}});
  } else if (d.method === "ui/notifications/size-changed") f.style.height = d.params.height + "px";
});
</script>"""

URL = "http://127.0.0.1:8765/#/node/abcd1234"


@pytest.fixture(scope="session")
def base_url():
    """The card needs neither the API nor vite."""
    return "about:blank"


@pytest.fixture
def card(browser, tmp_path):
    pages = []

    def open_card(data=None, meta=None):
        result = {
            "structuredContent": {"uid": "abcd1234", "title": "A <b>title</b>", "type": "document",
                                  "url": URL, **(data or {})},
            "_meta": {"loci/body": "Line one\n<img src=x onerror=alert(1)>", "loci/language": "en", **(meta or {})},
        }
        js = lambda x: json.dumps(x).replace("</", "<\\/")
        path = tmp_path / "host.html"
        path.write_text(HOST.replace("__VIEW__", js(show_note_html())).replace("__RESULT__", js(result)),
                        encoding="utf-8")
        page = browser.new_page()
        pages.append(page)
        page.goto(path.as_uri())
        view = page.frame_locator("#v")
        expect(view.locator("[data-testid=sn-view]")).to_be_visible()
        return page, view

    yield open_card
    for page in pages:
        page.close()


def _height(page):
    return page.evaluate("document.getElementById('v').getBoundingClientRect().height")


def test_starts_as_one_line_and_opens_on_view(card):
    page, view = card()
    detail = view.locator("[data-testid=sn-detail]")
    expect(detail).to_be_hidden()
    expect(view.locator("[data-testid=sn-title]")).to_have_text("A <b>title</b>")
    closed = _height(page)
    assert closed < 60

    button = view.locator("[data-testid=sn-view]")
    button.click()
    expect(detail).to_be_visible()
    expect(button).to_have_text("Hide")
    expect(view.locator("[data-testid=sn-body]")).to_have_text("Line one <img src=x onerror=alert(1)>")
    assert view.locator("img").count() == 0
    page.wait_for_function(f"document.getElementById('v').getBoundingClientRect().height > {closed + 30}")

    button.click()
    expect(detail).to_be_hidden()
    page.wait_for_function("document.getElementById('v').getBoundingClientRect().height < 60")


def test_markdown_is_rendered_and_its_links_go_through_the_host(card):
    page, view = card(meta={"loci/body": "## Idea\n\n- one\n\n[site](https://example.com/a)"})
    view.locator("[data-testid=sn-view]").click()
    body = view.locator("[data-testid=sn-body]")
    expect(body.locator("h2")).to_have_text("Idea")
    expect(body.locator("li")).to_have_text("one")
    body.locator("a").click()
    page.wait_for_function("window.opened.length === 1")
    assert page.evaluate("window.opened[0]") == "https://example.com/a"


def _deliver(page, params):
    page.evaluate("p => say({method: 'ui/notifications/tool-result', params: p})", params)


def test_a_result_sent_again_without_meta_keeps_the_body(card):
    page, view = card()
    view.locator("[data-testid=sn-view]").click()
    _deliver(page, {"structuredContent": {"uid": "abcd1234", "title": "Again"}})
    expect(view.locator("[data-testid=sn-title]")).to_have_text("Again")
    expect(view.locator("[data-testid=sn-body]")).to_contain_text("Line one")


def test_without_a_body_it_shows_where_the_note_is(card):
    page, view = card()
    _deliver(page, {"structuredContent": {"uid": "ffff0000", "title": "Bare", "path": "/v/bare.md"}})
    expect(view.locator("[data-testid=sn-link]")).to_have_text("/v/bare.md")
    expect(view.locator("[data-testid=sn-view]")).to_be_hidden()


@pytest.mark.parametrize("method, params", [
    ("tool-result", {"structuredContent": {"error": "No note"}}),
    ("tool-cancelled", {"reason": "stopped"}),
])
def test_an_error_or_a_cancelled_call_says_so(browser, tmp_path, method, params):
    js = lambda x: json.dumps(x).replace("</", "<\\/")
    host = HOST.replace('method: "ui/notifications/tool-result", params: __RESULT__',
                        f'method: "ui/notifications/{method}", params: __RESULT__')
    path = tmp_path / "host.html"
    path.write_text(host.replace("__VIEW__", js(show_note_html())).replace("__RESULT__", js(params)),
                    encoding="utf-8")
    page = browser.new_page()
    try:
        page.goto(path.as_uri())
        title = page.frame_locator("#v").locator("[data-testid=sn-title]")
        expect(title).to_have_text("The note could not be opened.")
    finally:
        page.close()


def test_long_runs_of_spaces_do_not_freeze_the_renderer(card):
    page, view = card(meta={"loci/body": "# a" + " " * 15000 + "x ##\n\na | b\n" + " " * 4000 + "x"})
    view.locator("[data-testid=sn-view]").click()   # would take minutes with a backtracking pattern
    expect(view.locator("[data-testid=sn-body] h1")).to_contain_text("x", timeout=5000)


def test_a_refused_link_in_the_body_is_shown_to_copy(card):
    page, view = card(meta={"loci/body": "[site](https://example.com/a)"})
    page.evaluate("window.refuse = true")
    view.locator("[data-testid=sn-view]").click()
    view.locator("[data-testid=sn-body] a").click()
    expect(view.locator("[data-testid=sn-link]")).to_have_text("https://example.com/a")


def test_open_in_loci_asks_the_host(card):
    page, view = card()
    view.locator("[data-testid=sn-view]").click()
    view.locator("[data-testid=sn-open]").click()
    page.wait_for_function("window.opened.length === 1")
    assert page.evaluate("window.opened[0]") == URL
    expect(view.locator("[data-testid=sn-link]")).to_be_hidden()


def test_a_refused_link_is_shown_to_copy(card):
    page, view = card()
    page.evaluate("window.refuse = true")
    view.locator("[data-testid=sn-view]").click()
    view.locator("[data-testid=sn-open]").click()
    expect(view.locator("[data-testid=sn-link]")).to_have_text(URL)


def test_no_open_button_without_a_link_and_russian_labels(card):
    page, view = card(data={"url": ""}, meta={"loci/language": "ru-RU", "loci/truncated": True})
    button = view.locator("[data-testid=sn-view]")
    expect(button).to_have_text("Показать")
    button.click()
    expect(view.locator("[data-testid=sn-open]")).to_be_hidden()
    expect(view.locator("[data-testid=sn-body]")).to_contain_text("сокращено")
