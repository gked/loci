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
