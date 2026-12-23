"""
tests/e2e/test_source_url_link.py
The frontmatter grid renders `source_url` as a clickable external link.

A bookmark's source_url is the URL it points at, so NodeDetail renders it as an
<a href target="_blank" rel="noreferrer noopener"> instead of plain text. This
drives the real UI in Chromium and asserts on the rendered anchor.
"""

import pytest
from playwright.sync_api import expect

import vault_facts as vf

# Opens a fixture node by uid, so it cannot pass against a deployment.
pytestmark = pytest.mark.fixture_bound

UID = vf.BOOKMARK_UID
URL = vf.BOOKMARK_SOURCE_URL


def test_source_url_renders_as_an_external_link(app_page):
    app_page.locator(f"[data-testid='node-row'][data-uid='{UID}']").click()
    expect(app_page.locator("[data-testid='node-detail']")).to_have_attribute(
        "data-uid", UID
    )

    link = app_page.locator("[data-testid='fm-value'][data-field='source_url'] a")
    expect(link).to_have_count(1)
    expect(link).to_have_attribute("href", URL)
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("rel", "noreferrer noopener")
    expect(link).to_have_text(URL)
