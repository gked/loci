"""The update settings and the new-version notice in the built web app."""

import json

from playwright.sync_api import expect

UPDATE = {
    "update_check": True, "auto_update": False, "installed": "0.10.0", "running": "0.10.0",
    "latest": "0.11.0", "update_available": True, "restart_needed": False,
    "notes_url": "https://github.com/gked/loci/releases", "command": "uv tool upgrade loci-vault",
}


def _json(route, body):
    route.fulfill(status=200, content_type="application/json", body=json.dumps(body))


def test_the_review_page_announces_a_new_version(page, base_url):
    page.route("**/api/review?**", lambda route: _json(
        route, {"entries": [], "total": 0, "offset": 0, "limit": 5, "next_offset": None, "update": UPDATE}))
    page.goto(base_url)
    page.locator("[data-testid='rail-row'][data-rail-id='review']").click()
    notice = page.get_by_test_id("review-update")
    expect(notice).to_contain_text("0.11.0")
    expect(notice).to_contain_text("uv tool upgrade loci-vault")


def test_settings_shows_both_switches_with_install_off(page, base_url):
    page.route("**/api/update", lambda route: _json(route, UPDATE))
    page.goto(base_url)
    page.locator("[data-testid='rail-row'][data-rail-id='settings']").click()
    expect(page.get_by_test_id("settings-update-check")).to_be_checked()
    expect(page.get_by_test_id("settings-auto-update")).not_to_be_checked()


def test_clicking_a_switch_posts_the_change(page, base_url):
    posted = []

    def handle(route):
        if route.request.method == "POST":
            posted.append(route.request.post_data_json)
            return _json(route, {**UPDATE, "auto_update": True})
        _json(route, UPDATE)

    page.route("**/api/update", handle)
    page.goto(base_url)
    page.locator("[data-testid='rail-row'][data-rail-id='settings']").click()
    page.get_by_test_id("settings-auto-update").click()

    expect(page.get_by_test_id("settings-auto-update")).to_be_checked()
    assert posted == [{"auto_update": True}]
