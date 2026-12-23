"""
tests/e2e/test_corners.py
The decorative `.corner` annotations must never paint over interactive or
readable content: the NodeDetail toolbar and the VaultIndex list's last row.

Each corner carries `data-testid="corner"` and a `data-corner` position
(`tl`/`tr`/`bl`/`br`), so a spec can measure its bounding box against the
control it would otherwise overlap.
"""

import pytest
from playwright.sync_api import expect

import vault_facts as vf

# These specs open a fixture node by uid and read fixture rows, so they cannot
# run against a deployment. See README "Running against a deployment".
pytestmark = pytest.mark.fixture_bound

OPEN_UID = "bbb00001"


def _box(locator) -> dict:
    """The border box of an element, failing loudly when it has none."""
    box = locator.bounding_box()
    assert box is not None, f"{locator} has no bounding box"
    return box


def _intersects(a: dict, b: dict) -> bool:
    """True when two axis-aligned boxes share any area (touching is not overlap)."""
    return not (
        a["x"] + a["width"] <= b["x"]
        or b["x"] + b["width"] <= a["x"]
        or a["y"] + a["height"] <= b["y"]
        or b["y"] + b["height"] <= a["y"]
    )


def _corner_boxes(page) -> list[tuple[str, dict]]:
    """Every rendered corner as a (position, box) pair, in DOM order."""
    corners = page.locator("[data-testid='corner']")
    return [
        (corners.nth(i).get_attribute("data-corner"), _box(corners.nth(i)))
        for i in range(corners.count())
    ]


def test_node_detail_corners_do_not_cover_the_toolbar(app_page):
    """Top corners are dropped in NodeDetail; no corner may overlap the toolbar.

    The tl/tr corners used to repeat `genus · <type>` / `indicium · <uid>` over
    the "← back" / "traverse" buttons. NodeDetail now renders only the bottom
    two (`natum` / `renovatum`), so nothing sits on the toolbar strip.
    """
    app_page.locator(f"[data-testid='node-row'][data-uid='{OPEN_UID}']").click()
    detail = app_page.locator("[data-testid='node-detail']")
    expect(detail).to_be_visible()
    expect(detail).to_have_attribute("data-uid", OPEN_UID)

    # The toolbar has no testid of its own; it is the strip holding node-back.
    toolbar_box = app_page.locator("[data-testid='node-back']").evaluate(
        """el => {
            const r = el.parentElement.getBoundingClientRect();
            return { x: r.x, y: r.y, width: r.width, height: r.height };
        }"""
    )

    corners = _corner_boxes(app_page)
    assert {pos for pos, _ in corners} == {"bl", "br"}, (
        "NodeDetail should render only the bottom corners; found "
        + ", ".join(sorted(pos for pos, _ in corners))
    )
    for pos, box in corners:
        assert not _intersects(box, toolbar_box), (
            f"corner {pos} overlaps the NodeDetail toolbar"
        )


def test_vault_index_corners_do_not_cover_the_last_row(app_page):
    """The bottom corners must clear the last list row when scrolled to the end."""
    index = app_page.locator("[data-testid='vault-index']")
    expect(index).to_be_visible()

    rows = app_page.locator("[data-testid='node-row']")
    expect(rows.first).to_be_visible()
    last = rows.last

    # Scroll the list to the bottom so the last row rests at its final spot.
    # The node rows' direct parent is the scrolling list container.
    last.evaluate("el => { el.parentElement.scrollTop = el.parentElement.scrollHeight; }")
    app_page.wait_for_timeout(50)

    last_box = _box(last)
    for pos, box in _corner_boxes(app_page):
        assert not _intersects(box, last_box), (
            f"corner {pos} overlaps the last list row"
        )
