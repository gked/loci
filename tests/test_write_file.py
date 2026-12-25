"""
tests/test_write_file.py
Tests for tools/write_file.py: frontmatter serialization, write_item,
patch_item, and check_duplicate.
"""

import yaml
import os
import pytest
from pathlib import Path
from datetime import datetime, timezone

from loci.tools.write_file import (
    serialize_frontmatter,
    write_item,
    patch_item,
    check_duplicate,
    url_duplicate,
    title_duplicates,
    find_uid,
    validate_required_fields,
)
from loci.tools.type_registry import TypeRegistry, REFERENCES_DIR
from loci.tools.frontmatter import split_frontmatter


# ---------------------------------------------------------------------------
# serialize_frontmatter
# ---------------------------------------------------------------------------

def test_serialize_frontmatter_produces_yaml_block():
    result = serialize_frontmatter({"uid": "abc12345", "type": "document", "title": "T"})
    assert result.startswith("---\n")
    assert result.endswith("---\n")
    parsed = yaml.safe_load(result.strip("---\n"))
    assert parsed == {"uid": "abc12345", "type": "document", "title": "T"}


def test_serialize_frontmatter_unicode():
    result = serialize_frontmatter({"title": "Привет мир"})
    assert "Привет мир" in result


# ---------------------------------------------------------------------------
# write_item
# ---------------------------------------------------------------------------

def test_write_item_creates_file(tmp_vault):
    result = write_item(
        type="document",
        title="Hello World",
        body="Some body text.",
        extra_fields={"status": "draft", "subtype": "note"},
        skip_duplicate_check=True,
    )
    assert result["type"] == "document"
    assert result["title"] == "Hello World"
    p = Path(result["path"])
    assert p.exists()
    raw = p.read_text(encoding="utf-8")
    assert raw.startswith("---\n")
    assert "Hello World" in raw


def test_write_item_frontmatter_fields(tmp_vault):
    result = write_item(
        type="task",
        title="My Task",
        body="Do something.",
        tags=["python", "testing"],
        domains=["engineering"],
        summary="A test task.",
        extra_fields={"status": "todo", "subtype": "feature"},
        skip_duplicate_check=True,
    )
    raw = Path(result["path"]).read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert fm["type"] == "task"
    assert fm["tags"] == ["python", "testing"]
    assert fm["domains"] == ["engineering"]
    assert fm["summary"] == "A test task."
    assert len(fm["uid"]) == 8


def test_write_item_body_follows_frontmatter(tmp_vault):
    result = write_item(
        type="document",
        title="Body Test",
        body="This is the body.",
        extra_fields={"status": "draft", "subtype": "note"},
        skip_duplicate_check=True,
    )
    raw = Path(result["path"]).read_text(encoding="utf-8")
    body_part = raw.split("---", 2)[2]
    assert "This is the body." in body_part


def test_write_item_extra_fields_merged(tmp_vault):
    result = write_item(
        type="document",
        title="Asset Doc",
        body="",
        extra_fields={"status": "draft", "subtype": "note", "has_asset": True, "uid": "f1aed001"},
        skip_duplicate_check=True,
    )
    raw = Path(result["path"]).read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert fm["has_asset"] is True
    assert fm["uid"] == "f1aed001"


def test_write_item_invalid_type_raises(tmp_vault):
    with pytest.raises(ValueError, match="Unknown type"):
        write_item(type="banana", title="T", body="", skip_duplicate_check=True)


def test_write_item_skill_inherits_procedure_steps(tmp_vault):
    result = write_item(
        type="skill",
        title="Triage the inbox",
        body="Steps in the body.",
        extra_fields={"steps": ["Scan", "Sort"], "triggers": ["triage my inbox"]},
        skip_duplicate_check=True,
    )
    fm, _ = split_frontmatter(Path(result["path"]).read_text(encoding="utf-8"))
    fm = yaml.safe_load(fm)
    assert fm["type"] == "skill"
    assert fm["steps"] == ["Scan", "Sort"]
    assert fm["triggers"] == ["triage my inbox"]


def test_write_item_skill_without_steps_is_rejected(tmp_vault):
    result = write_item(type="skill", title="No steps", body="", skip_duplicate_check=True)
    assert any("steps" in e for e in result["errors"])
    assert "uid" not in result


def test_skill_node_lints_clean_on_a_fresh_vault(tmp_vault):
    from loci.tools.vault_linter import lint_vault
    write_item(
        type="skill",
        title="Triage the inbox",
        body="",
        extra_fields={"steps": ["Scan", "Sort"]},
        skip_duplicate_check=True,
    )
    result = lint_vault(tmp_vault)
    assert [e for e in result["errors"] if "Triage" in str(e)] == []


def test_write_item_sets_state_active(tmp_vault):
    result = write_item(
        type="document",
        title="State Test",
        body="",
        extra_fields={"status": "draft", "subtype": "note"},
        skip_duplicate_check=True,
    )
    raw = Path(result["path"]).read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert fm["state"] == "active"


# ---------------------------------------------------------------------------
# patch_item
# ---------------------------------------------------------------------------

def _make_vault_file(tmp_vault: Path, uid: str = "test0001") -> Path:
    """Write a minimal vault file and return its path."""
    p = tmp_vault / f"{uid}-test-note.md"
    fm = {
        "uid": uid,
        "type": "document",
        "title": "Original Title",
        "tags": ["old-tag"],
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    p.write_text("---\n" + yaml.dump(fm) + "---\n\nOriginal body.", encoding="utf-8")
    return p


def test_patch_item_merges_updates(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"tags": ["new-tag"], "status": "done"})
    raw = p.read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert fm["tags"] == ["new-tag"]
    assert fm["status"] == "done"
    assert fm["uid"] == "test0001"  # original field preserved
    assert result["uid"] == "test0001"


def test_patch_item_drops_a_blank_tag_item_instead_of_writing_none(tmp_vault):
    # `tags:\n  - rust\n  -` by hand loads as ["rust", None]; an unrelated
    # patch must not persist a literal tag "None".
    p = _make_vault_file(tmp_vault)
    raw = p.read_text(encoding="utf-8")
    raw = raw.replace("tags:\n- old-tag\n", "tags:\n- rust\n-\n")
    assert "- rust\n-\n" in raw
    p.write_text(raw, encoding="utf-8")
    patch_item(str(p), {"status": "done"})
    fm = yaml.safe_load(p.read_text(encoding="utf-8").split("---", 2)[1])
    assert fm["tags"] == ["rust"]


def test_patch_item_bumps_updated_at(tmp_vault):
    p = _make_vault_file(tmp_vault)
    # Truncate to seconds to match strftime("%Y-%m-%dT%H:%M:%SZ") precision
    before = datetime.now(timezone.utc).replace(microsecond=0)
    patch_item(str(p), {"title": "Updated"})
    raw = p.read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    updated = datetime.fromisoformat(fm["updated_at"].replace("Z", "+00:00"))
    assert updated >= before


def test_patch_item_preserves_body_by_default(tmp_vault):
    p = _make_vault_file(tmp_vault)
    patch_item(str(p), {"title": "Changed"})
    raw = p.read_text(encoding="utf-8")
    assert "Original body." in raw


def test_patch_item_replaces_body_when_provided(tmp_vault):
    p = _make_vault_file(tmp_vault)
    patch_item(str(p), {}, body="New body content.")
    raw = p.read_text(encoding="utf-8")
    assert "New body content." in raw
    assert "Original body." not in raw


def test_patch_item_file_without_frontmatter_delimiter(tmp_vault):
    """patch_item on a file that doesn't start with --- treats whole content as body."""
    p = tmp_vault / "plain.md"
    p.write_text("Just plain text body.\n", encoding="utf-8")
    result = patch_item(str(p), {"title": "New Title"})
    assert result["title"] == "New Title"
    raw = p.read_text(encoding="utf-8")
    assert "Just plain text body." in raw


def test_patch_item_incomplete_frontmatter_delimiter(tmp_vault):
    """patch_item on a file with opening --- but no closing --- treats whole content as body."""
    p = tmp_vault / "bad-fm.md"
    p.write_text("---\nno closing delimiter content\n", encoding="utf-8")
    result = patch_item(str(p), {"title": "Patched"})
    assert result["title"] == "Patched"


def test_patch_item_missing_file_raises(tmp_vault):
    with pytest.raises(FileNotFoundError):
        patch_item(str(tmp_vault / "nonexistent.md"), {})


def test_patch_item_returns_metadata(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"title": "New Title"})
    assert result["uid"] == "test0001"
    assert result["title"] == "New Title"
    assert result["type"] == "document"
    assert result["path"] == str(p)


def test_patch_item_datetime_strings_preserved(tmp_vault):
    """yaml.safe_load parses bare datetime values as Python datetime objects;
    patch_item must convert them back to ISO strings before writing."""
    p = tmp_vault / "datetime-test.md"
    # Write timestamps without quotes so yaml.safe_load will parse them as datetime objects
    p.write_text(
        "---\nuid: dt000001\ntype: document\ntitle: DT Test\n"
        "created_at: 2026-01-01T00:00:00Z\nupdated_at: 2026-01-01T00:00:00Z\n---\n\nBody.",
        encoding="utf-8",
    )
    patch_item(str(p), {"title": "Patched"})
    raw = p.read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert isinstance(fm["created_at"], str), "created_at should be a string, not a datetime object"
    assert fm["created_at"] == "2026-01-01T00:00:00Z"


# ---------------------------------------------------------------------------
# check_duplicate
# ---------------------------------------------------------------------------

def test_check_duplicate_matches_title_case_insensitively(tmp_vault):
    # The fixture vault has "Testing Strategies"
    match = check_duplicate(tmp_vault, "testing strategies")
    assert match is not None
    assert "testing-strategies" in match.name


def test_check_duplicate_does_not_compare_slugs(tmp_vault):
    # Slugs are truncated at 60 chars, so two titles that differ only past the
    # cut-off share one. That is a filename collision for free_filename to
    # handle, not a duplicate item — api.save refuses on a hit.
    stem = "Meeting notes: Q3 planning session with the platform team"
    write_item(type="document", title=f"{stem} — 2026-09-01", body="", extra_fields={"status": "draft", "subtype": "note"}, skip_duplicate_check=True)
    assert check_duplicate(tmp_vault, f"{stem} — 2026-09-08") is None


def test_check_duplicate_ignores_skill_overlays(tmp_vault):
    """An overlay is prose the user wrote through write_skill, and one that
    happens to open with a frontmatter block would otherwise refuse a
    legitimate save, pointing at vault/skills/loci-save.md as the duplicate."""
    overlay = tmp_vault / "skills" / "loci-save.md"
    overlay.parent.mkdir(exist_ok=True)
    overlay.write_text(
        "---\ntitle: Ask First Policy\n---\n\n- always ask first\n", encoding="utf-8"
    )

    assert check_duplicate(tmp_vault, "Ask First Policy") is None


def test_find_uid_ignores_skill_overlays(tmp_vault):
    overlay = tmp_vault / "skills" / "loci-save.md"
    overlay.parent.mkdir(exist_ok=True)
    overlay.write_text("---\nuid: 0ver1ay0\n---\n", encoding="utf-8")

    assert find_uid(tmp_vault, "0ver1ay0") is None


def test_check_duplicate_matches_source_url(tmp_vault):
    p = tmp_vault / "bookmark-test.md"
    p.write_text(
        "---\nuid: bkm00001\ntype: bookmark\ntitle: Example\n"
        "source_url: https://example.com/article\n---\n\nBody.",
        encoding="utf-8",
    )
    match = check_duplicate(tmp_vault, "something new", url="https://example.com/article")
    assert match is not None
    assert match.name == "bookmark-test.md"
    # A trailing slash is the same page.
    assert check_duplicate(tmp_vault, "something new", url="https://example.com/article/") == p


def test_check_duplicate_url_is_equality_not_substring(tmp_vault):
    # An article citing a longer URL in its body, or carrying a longer
    # source_url, is not a duplicate of the shorter URL. api.save refuses on a
    # hit, so a substring rule turned every prefix into a false "already exists".
    p = tmp_vault / "article-test.md"
    p.write_text(
        "---\nuid: art00001\ntype: article\ntitle: Regex Notes\n"
        "source_url: https://docs.python.org/3/library/re.html\n---\n\n"
        "See https://docs.python.org/3/ for the rest.",
        encoding="utf-8",
    )
    assert check_duplicate(tmp_vault, "Python Docs", url="https://docs.python.org/3/") is None
    assert check_duplicate(tmp_vault, "Python Docs", url="https://docs.python.org/3/library/re.html") == p


def test_check_duplicate_sees_an_in_place_edit_the_graph_index_missed(tmp_vault, monkeypatch):
    # The graph index can be stale: an edit that no timestamp betrays (Windows,
    # mtime restored) leaves it as it was. The gate refuses saves, so it must read
    # the disk, not the index. The staleness check is frozen here to make the index
    # stale whatever the platform; nx_graph sees an ordinary in-place edit itself.
    from loci.tools import nx_graph
    p = tmp_vault / "weekly-sync.md"
    p.write_text("---\nuid: doc00099\ntype: document\ntitle: Weekly sync\n---\n\nBody.", encoding="utf-8")
    nx_graph.get(tmp_vault)
    frozen = nx_graph._vault_dir_mtime(tmp_vault)
    monkeypatch.setattr(nx_graph, "_vault_dir_mtime", lambda root: frozen)
    p.write_text("---\nuid: doc00099\ntype: document\ntitle: Weekly sync — Q3\n---\n\nBody.", encoding="utf-8")
    assert nx_graph.get(tmp_vault).nodes["doc00099"]["title"] == "Weekly sync", "precondition: index is stale"
    assert check_duplicate(tmp_vault, "Weekly sync") is None
    assert check_duplicate(tmp_vault, "Weekly sync — Q3") == p


def test_check_duplicate_returns_none_when_no_match(tmp_vault):
    match = check_duplicate(tmp_vault, "totally unique xyzzy12345")
    assert match is None


def test_check_duplicate_does_not_match_a_substring(tmp_vault):
    # The fixture vault has "Build test suite"; a save titled "Test" is not a
    # duplicate of it. api.save refuses on a hit, so a substring rule would
    # block every short title that appears inside a longer one.
    assert check_duplicate(tmp_vault, "Test") is None
    assert check_duplicate(tmp_vault, "suite") is None


def test_check_duplicate_matches_frontmatter_title_regardless_of_filename(tmp_vault):
    p = tmp_vault / "some-unrelated-filename.md"
    p.write_text(
        "---\nuid: ttl00001\ntype: document\ntitle: Quarterly   Review\n---\n\nBody.",
        encoding="utf-8",
    )
    match = check_duplicate(tmp_vault, "quarterly review")
    assert match == p


def test_url_duplicate_matches_source_url_and_ignores_a_title(tmp_vault):
    p = tmp_vault / "bookmark-test.md"
    p.write_text(
        "---\nuid: bkm00001\ntype: bookmark\ntitle: Example\n"
        "source_url: https://example.com/article\n---\n\nBody.",
        encoding="utf-8",
    )
    assert url_duplicate(tmp_vault, "https://example.com/article") == p
    # url_duplicate compares source_url alone: a matching title is not enough.
    assert url_duplicate(tmp_vault, "Example") is None


def test_url_duplicate_is_trailing_slash_insensitive(tmp_vault):
    p = tmp_vault / "bookmark-test.md"
    p.write_text(
        "---\nuid: bkm00001\ntype: bookmark\ntitle: Example\n"
        "source_url: https://example.com/article\n---\n\nBody.",
        encoding="utf-8",
    )
    assert url_duplicate(tmp_vault, "https://example.com/article/") == p
    assert url_duplicate(tmp_vault, None) is None


def test_title_duplicates_returns_every_title_match_but_not_a_url_match(tmp_vault):
    a = tmp_vault / "a.md"
    a.write_text("---\nuid: a0000001\ntype: document\ntitle: Duplicate Me\n---\n\nBody.", encoding="utf-8")
    b = tmp_vault / "b.md"
    b.write_text("---\nuid: b0000002\ntype: document\ntitle: duplicate me\n---\n\nBody.", encoding="utf-8")
    # A node that matches only on source_url is not a title similarity.
    c = tmp_vault / "c.md"
    c.write_text(
        "---\nuid: c0000003\ntype: bookmark\ntitle: Something else\n"
        "source_url: https://example.com/other\n---\n\nBody.",
        encoding="utf-8",
    )
    matches = title_duplicates(tmp_vault, "Duplicate Me")
    assert {m.name for m in matches} == {"a.md", "b.md"}


# ---------------------------------------------------------------------------
# resolve_vault_root — error path
# ---------------------------------------------------------------------------

def test_resolve_vault_root_raises_when_no_config(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "nonexistent.yml"))
    from loci.tools.write_file import resolve_vault_root
    with pytest.raises(RuntimeError, match="set_vault_root"):
        resolve_vault_root()


# ---------------------------------------------------------------------------
# write_item — interactive duplicate check
# ---------------------------------------------------------------------------

def test_write_item_source_url_used_for_duplicate_check(tmp_vault, monkeypatch):
    """write_item checks extra_fields.source_url against existing nodes."""
    # First write a bookmark carrying the URL so check_duplicate can find it by URL
    existing = tmp_vault / "bkm-existing.md"
    existing.write_text(
        "---\nuid: bkm00099\ntype: bookmark\ntitle: Old Bookmark\n"
        "source_url: https://example.com/ref-test\n---\n\nBody.",
        encoding="utf-8",
    )
    monkeypatch.setattr("builtins.input", lambda: "n")
    result = write_item(
        type="bookmark",
        title="New Bookmark Different Title",
        body="",
        extra_fields={"source_url": "https://example.com/ref-test"},
    )
    # URL match found → user typed "n" → write aborted
    assert result == {}


def test_write_item_references_url_is_not_a_duplicate(tmp_vault, monkeypatch):
    # Citing a bookmarked page is not saving it twice: only source_url is
    # compared, never references[].url.
    existing = tmp_vault / "bkm-existing.md"
    existing.write_text(
        "---\nuid: bkm00099\ntype: bookmark\ntitle: Old Bookmark\n"
        "source_url: https://example.com/ref-test\n---\n\nBody.",
        encoding="utf-8",
    )
    monkeypatch.setattr("builtins.input", lambda: (_ for _ in ()).throw(AssertionError("prompted")))
    result = write_item(
        type="document",
        title="Notes citing the bookmark",
        body="",
        extra_fields={"status": "draft", "subtype": "note"},
        references=[{"url": "https://example.com/ref-test", "title": "Example", "source_type": "web"}],
    )
    assert "uid" in result


def test_write_item_duplicate_check_aborted(tmp_vault, monkeypatch):
    # Create a file that will be detected as a duplicate
    write_item(type="document", title="Duplicate Title", body="", extra_fields={"status": "draft", "subtype": "note"}, skip_duplicate_check=True)
    monkeypatch.setattr("builtins.input", lambda: "n")
    result = write_item(type="document", title="Duplicate Title", body="", extra_fields={"status": "draft", "subtype": "note"})
    assert result == {}


def test_write_item_duplicate_check_confirmed(tmp_vault, monkeypatch):
    write_item(type="document", title="Dup Confirmed", body="", extra_fields={"status": "draft", "subtype": "note"}, skip_duplicate_check=True)
    monkeypatch.setattr("builtins.input", lambda: "y")
    result = write_item(type="document", title="Dup Confirmed", body="", extra_fields={"status": "draft", "subtype": "note"})
    assert result.get("uid") is not None


def test_write_item_same_title_twice_keeps_both_files(tmp_vault):
    # The filename comes from the title, so a second node with the same title
    # used to land on the first node's path and replace it.
    first = write_item(type="document", title="Meeting Notes", body="one", extra_fields={"status": "draft", "subtype": "note"}, skip_duplicate_check=True)
    second = write_item(type="document", title="Meeting Notes", body="two", extra_fields={"status": "draft", "subtype": "note"}, skip_duplicate_check=True)
    third = write_item(type="document", title="Meeting Notes", body="three", extra_fields={"status": "draft", "subtype": "note"}, skip_duplicate_check=True)
    assert Path(first["path"]).name == "meeting-notes.md"
    assert Path(second["path"]).name == "meeting-notes-2.md"
    assert Path(third["path"]).name == "meeting-notes-3.md"
    assert first["uid"] in Path(first["path"]).read_text(encoding="utf-8")
    assert "one" in Path(first["path"]).read_text(encoding="utf-8")


def test_free_filename_skips_taken_names(tmp_vault):
    from loci.tools.write_file import free_filename
    assert free_filename(tmp_vault, "Brand New Title") == "brand-new-title.md"
    (tmp_vault / "brand-new-title.md").write_text("x", encoding="utf-8")
    (tmp_vault / "brand-new-title-2.md").write_text("x", encoding="utf-8")
    assert free_filename(tmp_vault, "Brand New Title") == "brand-new-title-3.md"


# ---------------------------------------------------------------------------
# validate_required_fields
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def registry():
    return TypeRegistry.load(REFERENCES_DIR / "ontology.yaml")


def test_validate_required_fields_valid_task(registry):
    type_def = registry.get("task")
    errors = validate_required_fields(type_def, {"status": "todo", "subtype": "feature"})
    assert errors == []


def test_validate_required_fields_missing_required(registry):
    type_def = registry.get("task")
    errors = validate_required_fields(type_def, {})
    assert any("status" in e for e in errors)


def test_validate_required_fields_null_required(registry):
    type_def = registry.get("task")
    errors = validate_required_fields(type_def, {"status": None})
    assert any("status" in e for e in errors)


def test_validate_required_fields_invalid_enum(registry):
    type_def = registry.get("task")
    errors = validate_required_fields(type_def, {"status": "blocked"})
    assert any("blocked" in e for e in errors)
    assert any("status" in e for e in errors)


def test_validate_required_fields_valid_enum_duplicate(registry):
    type_def = registry.get("task")
    errors = validate_required_fields(type_def, {"status": "duplicate", "subtype": "feature"})
    assert errors == []


def test_validate_required_fields_invalid_optional_enum(registry):
    type_def = registry.get("task")
    errors = validate_required_fields(type_def, {"status": "todo", "subtype": "feature", "priority": "critical"})
    assert any("priority" in e for e in errors)
    assert any("critical" in e for e in errors)


def test_validate_required_fields_valid_optional_enum(registry):
    type_def = registry.get("task")
    errors = validate_required_fields(type_def, {"status": "todo", "subtype": "feature", "priority": "high"})
    assert errors == []


def test_validate_required_fields_entity_missing_subtype(registry):
    type_def = registry.get("entity")
    errors = validate_required_fields(type_def, {})
    assert any("subtype" in e for e in errors)


def test_validate_required_fields_entity_invalid_subtype(registry):
    type_def = registry.get("entity")
    errors = validate_required_fields(type_def, {"subtype": "robot"})
    assert any("subtype" in e for e in errors)


def test_validate_required_fields_no_type_specific_fields(registry):
    """document has status as required; empty extra_fields triggers an error."""
    type_def = registry.get("document")
    errors = validate_required_fields(type_def, {})
    assert any("status" in e for e in errors)


# ---------------------------------------------------------------------------
# write_item — required field validation integration
# ---------------------------------------------------------------------------

def test_write_item_returns_errors_when_required_field_missing(tmp_vault):
    result = write_item(
        type="task",
        title="Missing Status",
        body="",
        skip_duplicate_check=True,
        # no extra_fields → status missing
    )
    assert "errors" in result
    assert any("status" in e for e in result["errors"])


def test_write_item_returns_errors_for_invalid_enum(tmp_vault):
    result = write_item(
        type="task",
        title="Bad Status",
        body="",
        extra_fields={"status": "blocked"},
        skip_duplicate_check=True,
    )
    assert "errors" in result
    assert any("blocked" in e for e in result["errors"])


def test_write_item_book_invalid_genre_blocked(tmp_vault):
    result = write_item(
        type="asset",
        title="Bad Genre Book",
        body="",
        extra_fields={"subtype": "book", "genre": "cooking"},
        skip_duplicate_check=True,
    )
    assert "errors" in result
    assert any("genre" in e for e in result["errors"])


def test_write_item_book_valid_genre_succeeds(tmp_vault):
    result = write_item(
        type="asset",
        title="Good Genre Book",
        body="",
        extra_fields={"subtype": "book", "genre": "technology-computing"},
        skip_duplicate_check=True,
    )
    assert "errors" not in result
    assert result.get("uid") is not None


def test_write_item_non_book_asset_genre_not_validated(tmp_vault):
    result = write_item(
        type="asset",
        title="Video With Genre",
        body="",
        extra_fields={"subtype": "video", "genre": "cooking"},
        skip_duplicate_check=True,
    )
    assert "errors" not in result


def test_write_item_succeeds_with_valid_required_fields(tmp_vault):
    result = write_item(
        type="task",
        title="Valid Task",
        body="",
        extra_fields={"status": "todo", "subtype": "feature"},
        skip_duplicate_check=True,
    )
    assert "errors" not in result
    assert result.get("uid") is not None


def test_write_item_no_file_written_on_validation_error(tmp_vault):
    before = list(tmp_vault.glob("*.md"))
    write_item(
        type="task",
        title="Should Not Write",
        body="",
        skip_duplicate_check=True,
    )
    after = list(tmp_vault.glob("*.md"))
    assert len(after) == len(before)


# ---------------------------------------------------------------------------
# write_item — relation type validation
# ---------------------------------------------------------------------------

def test_write_item_blocked_by_unknown_relation_type(tmp_vault):
    result = write_item(
        type="document",
        title="Doc with Bad Relation",
        body="",
        extra_fields={"status": "draft", "subtype": "note"},
        relations=[{"uid": "deadbeef", "type": "invented-type"}],
        skip_duplicate_check=True,
    )
    assert "errors" in result
    assert any("invented-type" in e for e in result["errors"])


def test_write_item_no_file_written_on_bad_relation_type(tmp_vault):
    before = list(tmp_vault.glob("*.md"))
    write_item(
        type="document",
        title="Bad Relation Doc",
        body="",
        extra_fields={"status": "draft", "subtype": "note"},
        relations=[{"uid": "deadbeef", "type": "invented-type"}],
        skip_duplicate_check=True,
    )
    after = list(tmp_vault.glob("*.md"))
    assert len(after) == len(before)


def test_write_item_succeeds_with_valid_relation_type(tmp_vault):
    result = write_item(
        type="document",
        title="Doc with Valid Relation",
        body="",
        extra_fields={"status": "draft", "subtype": "note"},
        relations=[{"uid": "deadbeef", "type": "belongs-to"}],
        skip_duplicate_check=True,
    )
    assert "errors" not in result
    assert result.get("uid") is not None


# ---------------------------------------------------------------------------
# patch_item — relation type validation
# ---------------------------------------------------------------------------

def test_patch_item_warns_on_unknown_relation_type(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"relations": [{"uid": "deadbeef", "type": "invented-type"}]})
    assert "relation_warnings" in result
    assert any("invented-type" in w for w in result["relation_warnings"])


def test_patch_item_still_writes_on_unknown_relation_type(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"relations": [{"uid": "deadbeef", "type": "invented-type"}]})
    assert result.get("uid") == "test0001"
    raw = p.read_text(encoding="utf-8")
    assert "invented-type" in raw


def test_patch_item_no_relation_warnings_for_valid_type(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"relations": [{"uid": "deadbeef", "type": "belongs-to"}]})
    assert "relation_warnings" not in result


# ---------------------------------------------------------------------------
# patch_item — 'body' passed inside updates
#
# This is how vault nodes got corrupted: body merged into the frontmatter dict
# and serialised as a quoted scalar. When that body contained a '---' line the
# node stopped parsing for every reader at once.
# ---------------------------------------------------------------------------

def test_patch_item_reroutes_body_from_updates_to_the_body(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"body": "Replacement body."})

    raw = p.read_text(encoding="utf-8")
    fm_text, body = split_frontmatter(raw)
    fm = yaml.safe_load(fm_text)

    assert "body" not in fm
    assert body.strip() == "Replacement body."
    assert any("body" in w for w in result["body_warnings"])


def test_patch_item_body_argument_wins_over_updates_copy(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"body": "From updates."}, body="From the argument.")

    fm_text, body = split_frontmatter(p.read_text(encoding="utf-8"))
    assert "body" not in yaml.safe_load(fm_text)
    assert body.strip() == "From the argument."
    assert any("argument won" in w for w in result["body_warnings"])


def test_patch_item_body_in_updates_never_reaches_the_frontmatter(tmp_vault):
    """The corruption case: a body containing a '---' line must stay out of the block."""
    p = _make_vault_file(tmp_vault)
    patch_item(str(p), {"body": "Intro.\n\n---\n\nAfter the rule."})

    raw = p.read_text(encoding="utf-8")
    fm_text, body = split_frontmatter(raw)
    assert fm_text is not None
    assert "body" not in yaml.safe_load(fm_text)
    assert "After the rule." in body


def test_patch_item_without_body_key_emits_no_body_warnings(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"tags": ["x"]})
    assert "body_warnings" not in result


def test_patch_item_does_not_mutate_the_callers_updates_dict(tmp_vault):
    p = _make_vault_file(tmp_vault)
    updates = {"body": "New body.", "tags": ["x"]}
    patch_item(str(p), updates)
    assert updates == {"body": "New body.", "tags": ["x"]}


def test_patch_item_null_body_in_updates_clears_the_body(tmp_vault):
    """A null must not report success while silently keeping the old body."""
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"body": None})

    fm_text, body = split_frontmatter(p.read_text(encoding="utf-8"))
    assert "body" not in yaml.safe_load(fm_text)
    assert body.strip() == ""
    assert any("cleared" in w for w in result["body_warnings"])


# ---------------------------------------------------------------------------
# patch_item — repairing a node already carrying a 'body' key
#
# The reroute above stops new damage. These cover the nodes damaged before it
# existed: without the strip, patch_vault is the tool that caused the
# corruption and also the only tool that cannot undo it.
# ---------------------------------------------------------------------------

def _make_corrupt_vault_file(tmp_vault: Path, uid: str = "test0002") -> Path:
    """Write a vault file whose frontmatter wrongly carries a 'body' key."""
    p = tmp_vault / f"{uid}-corrupt-note.md"
    fm = {
        "uid": uid,
        "type": "document",
        "title": "Corrupt Note",
        "tags": ["old-tag"],
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "body": "Stale body.\n\n---\n\nAfter the rule.",
    }
    p.write_text("---\n" + yaml.dump(fm) + "---\n\nReal body.", encoding="utf-8")
    return p


def test_patch_item_strips_a_stale_body_key_from_the_frontmatter(tmp_vault):
    p = _make_corrupt_vault_file(tmp_vault)
    result = patch_item(str(p), {"body": "Repaired body."})

    fm_text, body = split_frontmatter(p.read_text(encoding="utf-8"))
    assert "body" not in yaml.safe_load(fm_text)
    assert body.strip() == "Repaired body."
    assert any("stale" in w for w in result["body_warnings"])


def test_patch_item_strips_stale_body_key_on_an_unrelated_patch(tmp_vault):
    """Repair must not require the caller to know the node is damaged."""
    p = _make_corrupt_vault_file(tmp_vault)
    result = patch_item(str(p), {"tags": ["new-tag"]})

    fm_text, body = split_frontmatter(p.read_text(encoding="utf-8"))
    fm = yaml.safe_load(fm_text)
    assert "body" not in fm
    assert fm["tags"] == ["new-tag"]
    assert body.strip() == "Real body."
    assert any("stale" in w for w in result["body_warnings"])


# ---------------------------------------------------------------------------
# write_item — 'body' passed inside extra_fields
#
# Same corruption vector as patch_item's updates, on the save path.
# ---------------------------------------------------------------------------

def test_write_item_reroutes_body_from_extra_fields(tmp_vault):
    result = write_item(
        type="document",
        title="Rerouted Body",
        body="",
        extra_fields={"status": "draft", "subtype": "note", "body": "Body from extra_fields."},
        skip_duplicate_check=True,
    )

    fm_text, body = split_frontmatter(Path(result["path"]).read_text(encoding="utf-8"))
    assert "body" not in yaml.safe_load(fm_text)
    assert body.strip() == "Body from extra_fields."
    assert any("extra_fields" in w for w in result["body_warnings"])


def test_write_item_body_argument_wins_over_extra_fields_copy(tmp_vault):
    result = write_item(
        type="document",
        title="Argument Wins",
        body="Real body.",
        extra_fields={"status": "draft", "subtype": "note", "body": "Body from extra_fields."},
        skip_duplicate_check=True,
    )

    fm_text, body = split_frontmatter(Path(result["path"]).read_text(encoding="utf-8"))
    assert "body" not in yaml.safe_load(fm_text)
    assert body.strip() == "Real body."
    assert any("argument won" in w for w in result["body_warnings"])


def test_write_item_body_in_extra_fields_never_reaches_the_frontmatter(tmp_vault):
    """The corruption case on save: a '---' in the body must not split the node."""
    result = write_item(
        type="document",
        title="Rule In Body",
        body="",
        extra_fields={"status": "draft", "subtype": "note", "body": "Intro.\n\n---\n\nAfter the rule."},
        skip_duplicate_check=True,
    )

    fm_text, body = split_frontmatter(Path(result["path"]).read_text(encoding="utf-8"))
    assert fm_text is not None
    fm = yaml.safe_load(fm_text)
    assert "body" not in fm
    assert fm["title"] == "Rule In Body"
    assert "After the rule." in body


def test_write_item_without_body_in_extra_fields_emits_no_body_warnings(tmp_vault):
    result = write_item(
        type="document",
        title="Clean Save",
        body="Just a body.",
        extra_fields={"status": "draft", "subtype": "note"},
        skip_duplicate_check=True,
    )
    assert "body_warnings" not in result


def test_write_item_does_not_mutate_the_callers_extra_fields_dict(tmp_vault):
    extra = {"status": "draft", "subtype": "note", "body": "Body from extra_fields."}
    write_item(
        type="document",
        title="No Mutation",
        body="",
        extra_fields=extra,
        skip_duplicate_check=True,
    )
    assert extra == {"status": "draft", "subtype": "note", "body": "Body from extra_fields."}


def test_write_item_reports_the_uid_it_was_given(tmp_vault):
    """A uid passed in extra_fields lands in the file, and the result names the
    same uid — not a second one generated and then overwritten."""
    result = write_item(
        type="document", title="Given UID", body="",
        extra_fields={"status": "draft", "subtype": "note", "uid": "feed0001"},
        skip_duplicate_check=True,
    )
    assert result["uid"] == "feed0001"
    fm_text, _ = split_frontmatter(Path(result["path"]).read_text(encoding="utf-8"))
    assert yaml.safe_load(fm_text)["uid"] == "feed0001"


@pytest.mark.parametrize("given", [None, ""])
def test_write_item_generates_a_uid_when_extra_fields_carries_an_empty_one(tmp_vault, given):
    """A client that always sends the uid key, nulled when it has none, must
    not end up with `uid: null` in the file and a generated uid in the result."""
    result = write_item(
        type="document", title="Empty UID", body="",
        extra_fields={"status": "draft", "subtype": "note", "uid": given},
        skip_duplicate_check=True,
    )
    assert result["uid"]
    fm_text, _ = split_frontmatter(Path(result["path"]).read_text(encoding="utf-8"))
    assert yaml.safe_load(fm_text)["uid"] == result["uid"]


def test_write_item_refuses_a_uid_another_node_already_holds(tmp_vault):
    """api.save indexes the graph under the given uid, and index_node on an
    existing uid rewrites that node in place — so a collision is an error."""
    first = write_item(
        type="document", title="First Holder", body="",
        extra_fields={"status": "draft", "subtype": "note", "uid": "feed0003"},
        skip_duplicate_check=True,
    )
    result = write_item(
        type="document", title="Second Holder", body="",
        extra_fields={"status": "draft", "subtype": "note", "uid": "feed0003"},
        skip_duplicate_check=True,
    )
    assert "errors" in result
    assert "feed0003" in result["errors"][0]
    assert Path(first["path"]).name in result["errors"][0]
    assert not (tmp_vault / "second-holder.md").exists()


@pytest.mark.parametrize("given", [
    "FEED0001",                          # uppercase
    "feed0001x",                         # too long
    "feed000",                           # too short
    " feed0001",                         # stray whitespace
    "FEED-0001-xyz",                     # not hex at all
    "0123456789abcdef0123456789abcdef",  # a full uuid4().hex
])
def test_write_item_refuses_a_given_uid_that_is_not_in_the_vaults_form(tmp_vault, given):
    """api.get and the linter recognise only 8 lowercase hex characters; a
    uid in any other form would be honoured, reported back, and then be
    unreachable through it."""
    result = write_item(
        type="document", title="Bad UID", body="",
        extra_fields={"status": "draft", "subtype": "note", "uid": given},
        skip_duplicate_check=True,
    )
    assert "errors" in result
    assert "not a valid uid" in result["errors"][0]
    assert not (tmp_vault / "bad-uid.md").exists()


def test_write_item_scans_the_vault_for_a_taken_uid_only_when_one_was_given(tmp_vault, monkeypatch):
    """The taken-uid check reads every file in the vault. A generated uid is
    fresh by construction, so the scan is reserved for the given-uid path."""
    import loci.tools.write_file as wf
    calls = []
    real = wf.find_uid
    monkeypatch.setattr(wf, "find_uid", lambda root, uid: calls.append(uid) or real(root, uid))

    write_item(
        type="document", title="Generated UID", body="",
        extra_fields={"status": "draft", "subtype": "note"},
        skip_duplicate_check=True,
    )
    assert calls == []

    write_item(
        type="document", title="Given UID Scan", body="",
        extra_fields={"status": "draft", "subtype": "note", "uid": "feed0004"},
        skip_duplicate_check=True,
    )
    assert calls == ["feed0004"]


# ---------------------------------------------------------------------------
# has_asset validation — block on write, warn on patch
# ---------------------------------------------------------------------------

def _asset(scheme="local", **loc):
    return [{"format": "pdf", "locations": [{"scheme": scheme, **loc}]}]


def test_write_item_blocks_an_unknown_asset_scheme(tmp_vault):
    result = write_item(
        type="document", title="Bad scheme", body="b", skip_duplicate_check=True,
        extra_fields={"subtype": "note", "status": "draft", "has_asset": _asset("no-such-scheme", path="x")},
    )
    assert "uses unknown scheme 'no-such-scheme'" in result["errors"][0]
    assert not list(tmp_vault.glob("bad-scheme*.md"))


def test_write_item_blocks_a_missing_scheme_field(tmp_vault):
    result = write_item(
        type="document", title="No path", body="b", skip_duplicate_check=True,
        extra_fields={"subtype": "note", "status": "draft", "has_asset": _asset("local")},
    )
    assert "requires field 'path'" in result["errors"][0]


def test_write_item_accepts_a_valid_asset_and_the_legacy_boolean(tmp_vault):
    ok = write_item(
        type="document", title="Good asset", body="b", skip_duplicate_check=True,
        extra_fields={"subtype": "note", "status": "draft", "has_asset": _asset("local", path="assets/a.pdf")},
    )
    legacy = write_item(
        type="document", title="Legacy asset", body="b", skip_duplicate_check=True,
        extra_fields={"subtype": "note", "status": "draft", "has_asset": True},
    )
    assert "errors" not in ok and "errors" not in legacy


def test_patch_item_warns_but_still_writes_a_bad_asset(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"has_asset": _asset("no-such-scheme", path="x")})
    assert "unknown scheme 'no-such-scheme'" in result["has_asset_warnings"][0]
    assert yaml.safe_load(p.read_text(encoding="utf-8").split("---", 2)[1])["has_asset"]


def test_patch_item_warns_on_a_has_asset_of_the_wrong_type(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"has_asset": "yes"})
    assert "should be a list" in result["has_asset_warnings"][0]


def test_write_item_warns_on_a_has_asset_of_the_wrong_type(tmp_vault):
    result = write_item(
        type="document", title="Odd asset", body="b", skip_duplicate_check=True,
        extra_fields={"subtype": "note", "status": "draft", "has_asset": 5},
    )
    assert "errors" not in result
    assert "should be a list" in result["has_asset_warnings"][0]


def test_patch_item_has_no_asset_warning_for_a_valid_asset(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"has_asset": _asset("local", path="assets/a.pdf")})
    assert "has_asset_warnings" not in result


# ---------------------------------------------------------------------------
# patch_item re-checks the type's fields
# ---------------------------------------------------------------------------

def test_patch_item_warns_when_an_enum_value_leaves_its_set(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"status": "finished"})
    assert any("Invalid value 'finished' for field 'status'" in w for w in result["field_warnings"])
    assert yaml.safe_load(p.read_text(encoding="utf-8").split("---", 2)[1])["status"] == "finished"


def test_patch_item_warns_when_a_required_field_is_nulled(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"status": None})
    assert any("Required field 'status'" in w for w in result["field_warnings"])


def test_patch_item_does_not_report_a_gap_the_patch_did_not_touch(tmp_vault):
    p = _make_vault_file(tmp_vault)
    patch_item(str(p), {"status": None})          # leaves the node with a gap
    result = patch_item(str(p), {"tags": ["x"]})   # unrelated patch
    assert "field_warnings" not in result


def test_patch_item_reports_the_whole_node_when_the_subtype_changes(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"subtype": "not-a-subtype"})
    assert any("Invalid value 'not-a-subtype' for field 'subtype'" in w for w in result["field_warnings"])


def test_a_clean_patch_adds_no_field_warnings(tmp_vault):
    p = _make_vault_file(tmp_vault)
    result = patch_item(str(p), {"status": "evergreen"})
    assert "field_warnings" not in result


def test_write_item_writes_every_base_field_the_ontology_declares(tmp_vault):
    from loci.tools.type_registry import get_registry
    result = write_item(
        type="document", title="Base fields", body="b", skip_duplicate_check=True,
        extra_fields={"subtype": "note", "status": "draft"},
    )
    fm = yaml.safe_load(Path(result["path"]).read_text(encoding="utf-8").split("---", 2)[1])
    assert set(get_registry(tmp_vault).base_required) <= set(fm)
