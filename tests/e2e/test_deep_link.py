"""A note has an address, `#/node/<uid>`: chats link straight to it."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.fixture_bound

UID = "bbb00001"
DETAIL = "[data-testid='node-detail']"


def test_link_opens_the_note(app_page, base_url):
    app_page.goto(f"{base_url}/#/node/{UID}")
    app_page.reload()  # a cold load, as a click in a chat is
    expect(app_page.locator(DETAIL)).to_have_attribute("data-uid", UID)
    expect(app_page).to_have_url(f"{base_url}/#/node/{UID}")


def test_address_follows_the_screen_and_back_works(app_page, base_url):
    app_page.locator(f"[data-testid='node-row'][data-uid='{UID}']").click()
    expect(app_page).to_have_url(f"{base_url}/#/node/{UID}")
    app_page.go_back()
    expect(app_page.locator(DETAIL)).to_have_count(0)
    expect(app_page.locator("[data-testid='node-row']").first).to_be_visible()
    app_page.go_forward()
    expect(app_page.locator(DETAIL)).to_have_attribute("data-uid", UID)
    app_page.keyboard.press("Escape")
    expect(app_page).to_have_url(f"{base_url}/")


def test_link_pasted_into_an_open_app(app_page):
    app_page.evaluate(f"location.hash = '#/node/{UID}'")
    expect(app_page.locator(DETAIL)).to_have_attribute("data-uid", UID)


def test_link_to_a_missing_note_says_so(app_page, base_url):
    app_page.goto(f"{base_url}/#/node/deadbeef")
    missing = app_page.locator("[data-testid='node-detail-missing']")
    expect(missing).to_contain_text("deadbeef")
    missing.get_by_role("button").click()
    expect(app_page).to_have_url(f"{base_url}/")


GRAPH_TITLE = "topologia · locorum chartæ"
MISSING = "[data-testid='node-detail-missing']"
ROW = f"[data-testid='node-row'][data-uid='{UID}']"


def _node_request(url):
    return url.split("?")[0].endswith(f"/api/nodes/{UID}")


def _follow_link(page):
    page.evaluate(f"location.hash = '#/node/{UID}'")


def test_footnote_and_anchor_links_keep_the_note_open(app_page, base_url):
    def serve(route):
        data = route.fetch().json()
        data["body"] = "Claim.[^1] See [above](#nowhere).\n\n[^1]: Source."
        route.fulfill(json=data)

    app_page.route(_node_request, serve)
    app_page.locator(ROW).click()
    body = app_page.locator("[data-testid='node-body']")
    for name in ("1", "above"):
        body.get_by_role("link", name=name, exact=True).click()
        expect(app_page.locator(DETAIL)).to_have_attribute("data-uid", UID)
        expect(app_page).to_have_url(f"{base_url}/#/node/{UID}")


def test_other_hashes_are_left_alone(app_page, base_url):
    app_page.keyboard.press("g")
    app_page.evaluate("location.hash = '#x'")
    expect(app_page.get_by_text(GRAPH_TITLE)).to_be_visible()
    expect(app_page).to_have_url(f"{base_url}/#x")


def test_back_to_a_screen_with_a_foreign_hash_leaves_the_note(app_page, base_url):
    app_page.goto("about:blank")
    app_page.goto(f"{base_url}/#x")
    app_page.locator(ROW).click()
    expect(app_page.locator(DETAIL)).to_be_visible()
    app_page.go_back()
    expect(app_page.locator(ROW)).to_be_visible()


def test_browser_back_returns_to_the_screen_the_note_came_from(app_page):
    app_page.keyboard.press("g")
    expect(app_page.get_by_text(GRAPH_TITLE)).to_be_visible()
    _follow_link(app_page)
    expect(app_page.locator(DETAIL)).to_be_visible()
    app_page.go_back()
    expect(app_page.get_by_text(GRAPH_TITLE)).to_be_visible()


def test_a_bad_address_adds_no_history_step(app_page, base_url):
    app_page.goto("about:blank")
    app_page.goto(f"{base_url}/#/node/no%20such")
    expect(app_page).to_have_url(f"{base_url}/")
    app_page.go_back()
    expect(app_page).to_have_url("about:blank")


def test_query_string_survives(app_page, base_url):
    app_page.goto(f"{base_url}/?x=1")
    app_page.locator(ROW).click()
    expect(app_page).to_have_url(f"{base_url}/?x=1#/node/{UID}")


def test_a_pasted_link_closes_the_palette(app_page):
    app_page.keyboard.press("ControlOrMeta+k")
    expect(app_page.locator("[data-testid='palette-result']").first).to_be_visible()
    _follow_link(app_page)
    expect(app_page.locator("[data-testid='palette-result']")).to_have_count(0)


def test_loading_is_not_reported_as_missing(app_page):
    held = []
    app_page.route(_node_request, lambda route: held.append(route))
    _follow_link(app_page)
    expect(app_page.locator("[data-testid='node-detail-empty']")).to_be_visible()
    expect(app_page.locator(MISSING)).to_have_count(0)
    for _ in range(100):
        if held:
            break
        app_page.wait_for_timeout(50)
    held[0].continue_()
    expect(app_page.locator(DETAIL)).to_be_visible()


def test_one_server_error_is_retried(app_page):
    calls = []

    def flaky(route):
        calls.append(1)
        if len(calls) == 1:
            route.fulfill(status=500)
        else:
            route.continue_()

    app_page.route(_node_request, flaky)
    _follow_link(app_page)
    expect(app_page.locator(DETAIL)).to_be_visible(timeout=10_000)


def test_a_server_error_stops_retrying_and_is_not_called_missing(app_page):
    calls = []

    def broken(route):
        calls.append(1)
        route.fulfill(status=500)

    app_page.clock.install()
    app_page.reload()
    app_page.route(_node_request, broken)
    _follow_link(app_page)
    # Step the page's clock through the retry back-off; the short real wait lets
    # each request reach the handler.
    for _ in range(100):
        if len(calls) >= 4:
            break
        app_page.clock.run_for(1_000)
        app_page.wait_for_timeout(20)
    app_page.clock.run_for(60_000)
    app_page.wait_for_timeout(100)
    assert len(calls) == 4
    expect(app_page.locator(MISSING)).to_have_count(0)


def test_back_restores_the_rail_row_with_its_screen(app_page):
    task = app_page.locator("[data-testid='node-row'][data-uid='aaa00001']")
    app_page.locator("[data-testid='type-filter'][data-type='task']").click()
    expect(task).to_be_visible()
    count = app_page.locator("[data-testid='node-row']").count()
    task.click()
    expect(app_page.locator(DETAIL)).to_be_visible()
    app_page.get_by_role("button", name="▸ document").click()
    app_page.locator("[data-testid='subtype-filter'][data-subtype='spec']").click()
    app_page.locator("[data-testid='node-row']").first.click()
    expect(app_page.locator(DETAIL)).to_be_visible()
    app_page.go_back()   # document · spec
    app_page.go_back()   # the task note
    app_page.go_back()   # the task list
    expect(app_page.locator("[data-testid='node-row']")).to_have_count(count)


def test_back_across_two_screens_shows_the_target_and_closes_the_palette(app_page):
    app_page.locator(ROW).click()
    expect(app_page.locator(DETAIL)).to_be_visible()
    app_page.keyboard.press("g")
    expect(app_page.get_by_text(GRAPH_TITLE)).to_be_visible()
    app_page.keyboard.press("ControlOrMeta+k")
    palette = app_page.locator("[data-testid='palette-result']")
    expect(palette.first).to_be_visible()
    app_page.evaluate("history.go(-2)")
    expect(app_page.locator(ROW)).to_be_visible()
    expect(palette).to_have_count(0)
