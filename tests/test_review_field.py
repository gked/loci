"""
tests/test_review_field.py
Tests for the needs_user_review review field: the linter shape check, the
find_nodes needs_review filter, the neighbors needs_review edge flag, the
resolve_review_item resolver, the patch_vault drop guard, and write/patch
round-trip.
"""

import json

import networkx as nx
import pytest
import yaml
from datetime import date
from pathlib import Path

from loci import api
from loci.tools import nx_graph as g
from loci.tools import vault_history
from loci.tools.frontmatter import load_frontmatter
from loci.tools.type_registry import TypeRegistry, REFERENCES_DIR
from loci.tools.vault_linter import lint_file


# ---------------------------------------------------------------------------
# Linter shape
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def registry():
    return TypeRegistry.load(REFERENCES_DIR / "ontology.yaml")


def _valid_task(uid: str = "aabb1122") -> dict:
    return {
        "uid": uid,
        "type": "task",
        "title": "Do something",
        "author": "self",
        "state": "active",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "archived_at": None,
        "tags": ["test"],
        "domains": ["technology-engineering"],
        "summary": "A test task.",
        "relations": [],
        "references": [],
        "status": "todo",
        "subtype": "feature",
    }


def _write(tmp_path: Path, name: str, fm: dict) -> Path:
    p = tmp_path / name
    p.write_text(
        "---\n" + yaml.dump(fm, allow_unicode=True) + "---\n\nbody",
        encoding="utf-8",
    )
    return p


def _item(item="relation", uid="deadbeef", reason="why", added="2026-12-23") -> dict:
    d = {"item": item, "reason": reason, "added": added}
    if uid is not None:
        d["uid"] = uid
    return d


def _codes(issues) -> set[str]:
    return {i.code for i in issues}


def _review_issues(issues):
    return [i for i in issues if i.code.startswith(("invalid-review", "missing-review"))]


def test_review_field_valid_relation_item(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = [_item(item="relation", uid="deadbeef")]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122", "deadbeef"}, registry)
    assert _review_issues(issues) == []


def test_review_field_valid_task_item_without_uid(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = [_item(item="task", uid=None)]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122", "deadbeef"}, registry)
    assert _review_issues(issues) == []


def test_review_field_absent_is_not_an_issue(tmp_path, registry):
    issues = lint_file(_write(tmp_path, "f.md", _valid_task()), {"aabb1122"}, registry)
    assert _review_issues(issues) == []


def test_review_field_not_a_list_is_error(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = "relation: deadbeef"
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122"}, registry)
    assert "invalid-review-field" in _codes(issues)


def test_review_field_non_mapping_item_is_error(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = ["not-a-mapping"]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122"}, registry)
    assert "invalid-review-item" in _codes(issues)


def test_review_field_invalid_item_value_is_error(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = [_item(item="bogus", uid=None)]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122"}, registry)
    assert "invalid-review-kind" in _codes(issues)


def test_review_field_relation_missing_uid_is_error(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = [{"item": "relation", "reason": "why", "added": "2026-12-23"}]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122"}, registry)
    assert "invalid-review-uid" in _codes(issues)


def test_review_field_duplicate_missing_uid_is_error(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = [{"item": "duplicate", "reason": "why", "added": "2026-12-23"}]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122"}, registry)
    assert "invalid-review-uid" in _codes(issues)


def test_review_field_relation_invalid_uid_is_error(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = [_item(item="relation", uid="xyz")]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122"}, registry)
    assert "invalid-review-uid" in _codes(issues)


def test_review_field_missing_reason_is_warning(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = [{"item": "task", "added": "2026-12-23"}]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122"}, registry)
    assert "missing-review-reason" in _codes(issues)
    issue = next(i for i in issues if i.code == "missing-review-reason")
    assert issue.severity == "warning"


def test_review_field_missing_added_is_warning(tmp_path, registry):
    fm = _valid_task()
    fm["needs_user_review"] = [{"item": "task", "reason": "why"}]
    issues = lint_file(_write(tmp_path, "f.md", fm), {"aabb1122"}, registry)
    assert "missing-review-added" in _codes(issues)
    issue = next(i for i in issues if i.code == "missing-review-added")
    assert issue.severity == "warning"


# ---------------------------------------------------------------------------
# find needs_review filter
# ---------------------------------------------------------------------------

def _node(title, needs=None, **overrides) -> dict:
    base = dict(
        type="document", title=title, tags=[], domains=[], summary="",
        language="", aliases=[], path="", state="active", status="",
        subtype="", due_date="", created_at="", updated_at="",
        has_asset=False, has_asset_schemes=[], needs_user_review=[],
    )
    base.update(overrides)
    if needs is not None:
        base["needs_user_review"] = needs
    return base


def test_find_needs_review_true_returns_only_nonempty(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("r001", **_node("Needs Review", needs=[{"item": "task"}]))
    dg.add_node("r002", **_node("Empty", needs=[]))
    dg.add_node("r003", **_node("Absent"))
    monkeypatch.setattr(g, "_graph", dg)
    assert [r["uid"] for r in g.find(needs_review=True)] == ["r001"]


def test_find_needs_review_false_returns_only_empty_or_absent(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("r001", **_node("Needs Review", needs=[{"item": "task"}]))
    dg.add_node("r002", **_node("Empty", needs=[]))
    dg.add_node("r003", **_node("Absent"))
    monkeypatch.setattr(g, "_graph", dg)
    assert {r["uid"] for r in g.find(needs_review=False)} == {"r002", "r003"}


def test_find_needs_review_none_returns_all(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("r001", **_node("Needs Review", needs=[{"item": "task"}]))
    dg.add_node("r002", **_node("Empty", needs=[]))
    monkeypatch.setattr(g, "_graph", dg)
    assert {r["uid"] for r in g.find(needs_review=None)} == {"r001", "r002"}


def test_find_needs_review_treats_malformed_value_as_empty(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("r001", **_node("Bad bool", needs=True))
    dg.add_node("r002", **_node("Bad string", needs="relation: x"))
    dg.add_node("r003", **_node("Good", needs=[{"item": "task"}]))
    monkeypatch.setattr(g, "_graph", dg)
    assert [r["uid"] for r in g.find(needs_review=True)] == ["r003"]
    assert {r["uid"] for r in g.find(needs_review=False)} == {"r001", "r002"}


# ---------------------------------------------------------------------------
# neighbors needs_review edge flag
# ---------------------------------------------------------------------------

def test_neighbors_outgoing_edge_flagged_when_relation_item_matches(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("n001", **_node("From", needs=[{"item": "relation", "uid": "n002"}]))
    dg.add_node("n002", **_node("To"))
    dg.add_edge("n001", "n002", rel_type="relates-to")
    monkeypatch.setattr(g, "_graph", dg)
    out = [r for r in g.neighbors("n001") if r["direction"] == "out"]
    assert len(out) == 1
    assert out[0]["uid"] == "n002"
    assert out[0]["needs_review"] is True


def test_neighbors_outgoing_edge_not_flagged_when_item_does_not_match(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("n001", **_node("From", needs=[{"item": "relation", "uid": "zzzz9999"}]))
    dg.add_node("n002", **_node("To"))
    dg.add_edge("n001", "n002", rel_type="relates-to")
    monkeypatch.setattr(g, "_graph", dg)
    out = [r for r in g.neighbors("n001") if r["direction"] == "out"]
    assert out[0]["needs_review"] is False


def test_neighbors_incoming_edge_flagged_when_relation_item_matches(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("n001", **_node("From", needs=[{"item": "relation", "uid": "n002"}]))
    dg.add_node("n002", **_node("To"))
    dg.add_edge("n001", "n002", rel_type="relates-to")
    monkeypatch.setattr(g, "_graph", dg)
    incoming = [r for r in g.neighbors("n002") if r["direction"] == "in"]
    assert incoming[0]["uid"] == "n001"
    assert incoming[0]["needs_review"] is True


def test_neighbors_ignores_non_relation_review_items(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("n001", **_node("From", needs=[{"item": "task", "uid": "n002"}]))
    dg.add_node("n002", **_node("To"))
    dg.add_edge("n001", "n002", rel_type="relates-to")
    monkeypatch.setattr(g, "_graph", dg)
    out = [r for r in g.neighbors("n001") if r["direction"] == "out"]
    assert out[0]["needs_review"] is False


def test_neighbors_needs_review_false_when_no_review_field(monkeypatch):
    dg = nx.DiGraph()
    dg.add_node("n001", **_node("From"))
    dg.add_node("n002", **_node("To"))
    dg.add_edge("n001", "n002", rel_type="relates-to")
    monkeypatch.setattr(g, "_graph", dg)
    out = [r for r in g.neighbors("n001") if r["direction"] == "out"]
    assert out[0]["needs_review"] is False


def test_neighbors_needs_review_bool_does_not_raise(monkeypatch):
    # A hand-edited note whose needs_user_review is a bare bool must not crash
    # the review-item scan; the edge is simply not flagged.
    dg = nx.DiGraph()
    dg.add_node("n001", **_node("From", needs=True))
    dg.add_node("n002", **_node("To"))
    dg.add_edge("n001", "n002", rel_type="relates-to")
    monkeypatch.setattr(g, "_graph", dg)
    out = [r for r in g.neighbors("n001") if r["direction"] == "out"]
    assert out[0]["needs_review"] is False


# ---------------------------------------------------------------------------
# resolve_review_item, patch guard, and write/patch round-trip
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def history_on(monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")
    vault_history.set_source("api")
    vault_history._stat_cache.clear()
    vault_history._last_error.clear()
    vault_history._last_walk.clear()
    yield
    vault_history.set_source("api")


def _save_with_review(items):
    return api.save(
        type="task",
        title="Review me",
        body="body",
        extra_fields={"status": "todo", "subtype": "feature",
                      "needs_user_review": items},
    )


def _review_on_disk(path):
    fm, _ = load_frontmatter(Path(path).read_text(encoding="utf-8"))
    return fm.get("needs_user_review")


def _two_items():
    return [
        {"item": "relation", "uid": "deadbeef", "reason": "accept?", "added": "2026-12-23"},
        {"item": "task", "reason": "finish it", "added": "2026-12-23"},
    ]


def test_save_round_trips_needs_user_review(tmp_vault):
    saved = _save_with_review(_two_items())
    items = _review_on_disk(saved["path"])
    assert [i["item"] for i in items] == ["relation", "task"]
    assert items[0]["uid"] == "deadbeef"
    assert items[0]["reason"] == "accept?"


@pytest.mark.parametrize(
    "bad",
    [
        True,
        ["task"],
        {"item": "task", "reason": "why", "added": "2026-12-23"},
    ],
    ids=["bool", "list-of-strings", "single-mapping"],
)
def test_save_refuses_malformed_needs_user_review(tmp_vault, bad):
    with pytest.raises(ValueError, match="must be a list"):
        api.save(
            type="task",
            title="Bad review",
            body="body",
            extra_fields={"status": "todo", "subtype": "feature",
                          "needs_user_review": bad},
        )


def test_patch_round_trips_needs_user_review(tmp_vault):
    saved = api.save(
        type="task", title="Review me", body="body",
        extra_fields={"status": "todo", "subtype": "feature"},
    )
    api.patch(saved["uid"], {"needs_user_review": [{"item": "task", "reason": "why", "added": "2026-12-23"}]})
    items = _review_on_disk(saved["path"])
    assert [i["item"] for i in items] == ["task"]
    assert items[0]["reason"] == "why"


def test_resolve_review_item_happy_path(tmp_vault):
    saved = _save_with_review(_two_items())
    out = api.resolve_review_item(saved["uid"], _two_items()[0], user_confirmed=True)
    assert out["remaining"] == 1
    assert out["removed"]["item"] == "relation"
    assert out["removed"]["uid"] == "deadbeef"
    assert [i["item"] for i in _review_on_disk(saved["path"])] == ["task"]
    assert "commit" in out


def test_resolve_review_item_refuses_without_confirmation(tmp_vault):
    saved = _save_with_review(_two_items())
    before = Path(saved["path"]).read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="Ask the user first"):
        api.resolve_review_item(saved["uid"], _two_items()[0])
    assert Path(saved["path"]).read_text(encoding="utf-8") == before


def test_resolve_review_item_no_match_refuses(tmp_vault):
    saved = _save_with_review(_two_items())
    before = Path(saved["path"]).read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="No stored review item matches"):
        api.resolve_review_item(
            saved["uid"],
            {"item": "node", "reason": "r", "added": "2026-12-23"},
            user_confirmed=True,
        )
    assert Path(saved["path"]).read_text(encoding="utf-8") == before


def test_resolve_review_item_removes_field_when_empty(tmp_vault):
    item = {"item": "task", "reason": "only one", "added": "2026-12-23"}
    saved = _save_with_review([item])
    out = api.resolve_review_item(saved["uid"], item, user_confirmed=True)
    assert out["remaining"] == 0
    fm, _ = load_frontmatter(Path(saved["path"]).read_text(encoding="utf-8"))
    assert "needs_user_review" not in fm


def test_resolve_review_item_records_one_commit(tmp_vault):
    saved = _save_with_review(_two_items())
    before = vault_history.history(tmp_vault, saved["path"])
    out = api.resolve_review_item(saved["uid"], _two_items()[0], user_confirmed=True)
    after = vault_history.history(tmp_vault, saved["path"])
    assert len(after) == len(before) + 1
    assert after[0]["subject"].startswith("Resolve review item")
    assert out["commit"]


def test_resolve_review_item_mcp_tool(tmp_vault):
    from loci import mcp_server
    saved = _save_with_review(_two_items())
    refused = mcp_server.resolve_review_item(saved["uid"], _two_items()[0])
    assert "Ask the user first" in refused["error"]
    assert len(_review_on_disk(saved["path"])) == 2

    done = mcp_server.resolve_review_item(saved["uid"], _two_items()[0], user_confirmed=True)
    assert done["remaining"] == 1
    assert len(_review_on_disk(saved["path"])) == 1


def test_resolve_by_value_is_position_independent(tmp_vault):
    # A list of [task, node, relation/deadbeef]. Resolving the node item after the
    # task item must remove the right item each time — by value, not by position.
    saved = _save_with_review([
        {"item": "task", "reason": "do it", "added": "2026-12-23"},
        {"item": "node", "reason": "review", "added": "2026-12-23"},
        {"item": "relation", "uid": "deadbeef", "reason": "accept?", "added": "2026-12-23"},
    ])
    out = api.resolve_review_item(
        saved["uid"], {"item": "task", "reason": "do it", "added": "2026-12-23"},
        user_confirmed=True,
    )
    assert out["removed"]["item"] == "task"
    assert [i["item"] for i in _review_on_disk(saved["path"])] == ["node", "relation"]

    out = api.resolve_review_item(
        saved["uid"], {"item": "node", "reason": "review", "added": "2026-12-23"},
        user_confirmed=True,
    )
    assert out["removed"]["item"] == "node"
    assert [i["item"] for i in _review_on_disk(saved["path"])] == ["relation"]


def test_resolve_refuses_when_stored_value_not_a_list(tmp_vault):
    p = tmp_vault / "non-list-review.md"
    fm = _valid_task(uid="b0b0b0b0")
    fm["needs_user_review"] = "relation: deadbeef"
    p.write_text("---\n" + yaml.dump(fm, allow_unicode=True) + "---\n\nbody", encoding="utf-8")
    before = p.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="not a list"):
        api.resolve_review_item(
            str(p),
            {"item": "relation", "uid": "deadbeef", "reason": "why", "added": "2026-12-23"},
            user_confirmed=True,
        )
    assert p.read_text(encoding="utf-8") == before


def test_patch_refuses_to_drop_review_items(tmp_vault):
    saved = _save_with_review(_two_items())
    with pytest.raises(ValueError, match="resolve_review_item"):
        api.patch(saved["uid"], {"needs_user_review": [{"item": "task", "reason": "x", "added": "2026-12-23"}]})
    assert len(_review_on_disk(saved["path"])) == 2


def test_patch_refuses_to_empty_review_list(tmp_vault):
    saved = _save_with_review(_two_items())
    with pytest.raises(ValueError, match="resolve_review_item"):
        api.patch(saved["uid"], {"needs_user_review": []})
    assert len(_review_on_disk(saved["path"])) == 2


def test_patch_none_review_value_refuses_to_drop(tmp_vault):
    # needs_user_review=None passes the shape check (None is allowed), but it
    # would drop every current item, so the drop guard must refuse it with the
    # drop message — not crash iterating None.
    saved = _save_with_review(_two_items())
    with pytest.raises(ValueError, match="resolve_review_item"):
        api.patch(saved["uid"], {"needs_user_review": None})
    assert len(_review_on_disk(saved["path"])) == 2


def test_patch_none_review_value_on_empty_note_does_not_raise(tmp_vault):
    saved = api.save(
        type="task", title="Review me", body="body",
        extra_fields={"status": "todo", "subtype": "feature"},
    )
    api.patch(saved["uid"], {"needs_user_review": None})


def test_patch_refuses_single_mapping_review_value(tmp_vault):
    saved = api.save(
        type="task", title="Review me", body="body",
        extra_fields={"status": "todo", "subtype": "feature"},
    )
    before = Path(saved["path"]).read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="must be a list"):
        api.patch(saved["uid"], {"needs_user_review": {"item": "task", "reason": "why", "added": "2026-12-23"}})
    assert Path(saved["path"]).read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "bad",
    [
        "relation: deadbeef",
        True,
    ],
    ids=["string", "bool"],
)
def test_patch_repairs_malformed_current_value(tmp_vault, bad):
    # A note whose stored needs_user_review is already a non-mapping (a string or
    # a bool) can still be repaired: the drop guard skips a value with no mappings
    # and the patch replaces it. A stored single mapping is protected instead of
    # repaired (see test_patch_protects_single_mapping_stored_value).
    p = tmp_vault / "malformed-review.md"
    fm = _valid_task(uid="d00df00d")
    fm["needs_user_review"] = bad
    p.write_text("---\n" + yaml.dump(fm, allow_unicode=True) + "---\n\nbody", encoding="utf-8")
    replacement = [{"item": "task", "reason": "fixed", "added": "2026-12-24"}]
    api.patch(str(p), {"needs_user_review": replacement})
    assert _review_on_disk(str(p)) == replacement


def test_patch_guard_ignores_time_and_timezone_in_added(tmp_vault):
    # Stored `added` carries a Z suffix; the sent value carries a +00:00 offset.
    # Both are the same date, so this is not a removal and must not be refused.
    p = tmp_vault / "timezone-added.md"
    fm = _valid_task(uid="c0ffee00")
    fm["needs_user_review"] = [{"item": "task", "reason": "finish", "added": "2026-12-23T10:00:00Z"}]
    p.write_text("---\n" + yaml.dump(fm, allow_unicode=True) + "---\n\nbody", encoding="utf-8")
    api.patch(
        str(p),
        {"needs_user_review": [{"item": "task", "reason": "finish", "added": "2026-12-23T10:00:00+00:00"}]},
    )
    assert len(_review_on_disk(str(p))) == 1


def test_patch_allows_adding_and_untouched_fields(tmp_vault):
    saved = _save_with_review(_two_items())
    # A patch that does not touch the list is unaffected.
    api.patch(saved["uid"], {"summary": "updated"})
    assert len(_review_on_disk(saved["path"])) == 2
    # Adding an item is allowed — only dropping is refused.
    api.patch(saved["uid"], {"needs_user_review": _two_items() + [{"item": "node", "reason": "r", "added": "2026-12-23"}]})
    assert len(_review_on_disk(saved["path"])) == 3


# ---------------------------------------------------------------------------
# Regression: value matching, multiset guard, and JSON-safe resolve
# ---------------------------------------------------------------------------

def test_save_then_find_reflects_review_after_resolve(tmp_vault):
    g.get(tmp_vault)  # build the graph so save's incremental index_node applies
    saved = api.save(
        type="task",
        title="Review me",
        body="body",
        extra_fields={
            "status": "todo",
            "subtype": "feature",
            "needs_user_review": [{"item": "task", "reason": "finish it", "added": "2026-12-23"}],
        },
    )
    assert saved["uid"] in {r["uid"] for r in g.find(needs_review=True)}
    api.resolve_review_item(
        saved["uid"],
        {"item": "task", "reason": "finish it", "added": "2026-12-23"},
        user_confirmed=True,
    )
    assert saved["uid"] not in {r["uid"] for r in g.find(needs_review=True)}


def test_patch_refuses_same_length_replacement(tmp_vault):
    saved = _save_with_review(_two_items())
    # Same length as the current list, but it drops the relation item and adds a
    # node item — a length check would let this through, the multiset check refuses it.
    proposed = [
        {"item": "task", "reason": "finish it", "added": "2026-12-23"},
        {"item": "node", "reason": "r", "added": "2026-12-23"},
    ]
    with pytest.raises(ValueError, match="resolve_review_item"):
        api.patch(saved["uid"], {"needs_user_review": proposed})
    assert len(_review_on_disk(saved["path"])) == 2


def test_resolve_review_item_returns_json_safe_output(tmp_vault):
    p = tmp_vault / "hand-written.md"
    fm = _valid_task(uid="feedface")
    fm["needs_user_review"] = [{"item": "task", "reason": "why", "added": date(2026, 12, 23)}]
    p.write_text("---\n" + yaml.dump(fm, allow_unicode=True) + "---\n\nbody", encoding="utf-8")
    # Pass `added` as a string; the stored value is a parsed date. Value matching
    # must treat both as the same date-only key.
    out = api.resolve_review_item(
        str(p), {"item": "task", "reason": "why", "added": "2026-12-23"}, user_confirmed=True
    )
    json.dumps(out)  # must not raise
    assert isinstance(out["removed"]["added"], str)
    assert out["removed"]["added"] == "2026-12-23"


# ---------------------------------------------------------------------------
# Regression: drop guard protects mappings in stray lists and single mappings
# ---------------------------------------------------------------------------

def test_patch_protects_valid_items_among_stray_elements(tmp_vault):
    # A stored list with a valid mapping plus a stray string: the drop guard must
    # protect the valid mapping (refusing an empty patch) while still allowing a
    # patch that keeps the mapping and drops only the stray.
    valid = _item(item="relation", uid="deadbeef", reason="accept?", added="2026-12-23")
    p = tmp_vault / "stray-list-review.md"
    fm = _valid_task(uid="5e5e5e5e")
    fm["needs_user_review"] = [valid, "stray"]
    p.write_text("---\n" + yaml.dump(fm, allow_unicode=True) + "---\n\nbody", encoding="utf-8")

    with pytest.raises(ValueError, match="resolve_review_item"):
        api.patch(str(p), {"needs_user_review": []})
    assert _review_on_disk(str(p)) == [valid, "stray"]

    api.patch(str(p), {"needs_user_review": [valid]})
    assert _review_on_disk(str(p)) == [valid]


def test_patch_protects_single_mapping_stored_value(tmp_vault):
    # A stored single mapping (not a list) still represents one review item to
    # protect: patching to [] must refuse, not silently drop it.
    valid = _item(item="task", uid=None, reason="finish", added="2026-12-23")
    p = tmp_vault / "single-mapping-review.md"
    fm = _valid_task(uid="abababab")
    fm["needs_user_review"] = valid
    p.write_text("---\n" + yaml.dump(fm, allow_unicode=True) + "---\n\nbody", encoding="utf-8")
    with pytest.raises(ValueError, match="resolve_review_item"):
        api.patch(str(p), {"needs_user_review": []})
    assert _review_on_disk(str(p)) == valid


def test_review_item_key_stringifies_list_item_value():
    # A list `item` value must not make the key tuple unhashable; stringify it
    # as `reason` already is.
    key = api._review_item_key({"item": ["task"], "reason": "x", "added": "2026-12-23"})
    assert key[0] == "['task']"
    hash(key)  # must not raise TypeError


def test_propose_save_reports_malformed_review_shape(tmp_vault):
    out = api.propose_save(
        type="document",
        title="Review draft",
        body="body",
        extra_fields={"subtype": "note", "status": "evergreen", "needs_user_review": True},
    )
    assert any("must be a list" in e for e in out["errors"])
