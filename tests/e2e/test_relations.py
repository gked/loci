"""
tests/e2e/test_relations.py
The node detail's relations rail: inbound belongs-to items for a topic.
"""
import pytest
from playwright.sync_api import expect

import vault_facts as vf


# Opens fixture nodes by uid, so this cannot pass against a deployment.
pytestmark = pytest.mark.fixture_bound


def _open(page, uid):
    page.locator(f"[data-testid='node-row'][data-uid='{uid}']").click()
    detail = page.locator("[data-testid='node-detail']")
    expect(detail).to_have_attribute("data-uid", uid)
    return detail


def test_topic_detail_lists_inbound_belongs_to_items(app_page):
    """The reverse lookup the relations rail relies on: a topic with no outgoing
    edges still lists the items that point belongs-to at it."""
    _open(app_page, vf.TOPIC_WITH_MEMBERS_UID)

    expect(app_page.locator("[data-testid='node-inbound']")).to_be_visible()
    items = app_page.locator("[data-testid='node-inbound-item']")
    expect(items).to_have_count(len(vf.MEMBER_TASK_UIDS))

    for uid, title in zip(vf.MEMBER_TASK_UIDS, vf.MEMBER_TASK_TITLES, strict=True):
        item = app_page.locator(f"[data-testid='node-inbound-item'][data-uid='{uid}']")
        expect(item).to_have_attribute("data-rel-type", "belongs-to")
        expect(item).to_contain_text(title)


def test_topic_without_inbound_edges_has_no_section(app_page):
    """A node with an outbound edge but no inbound ones renders no stray inbound
    section. The outbound item proves the neighbors query actually resolved."""
    _open(app_page, vf.GHOST_PARENT_UID)
    expect(app_page.locator("[data-testid='node-outbound-item']")).to_have_count(1)
    expect(app_page.locator("[data-testid='node-inbound']")).to_have_count(0)
