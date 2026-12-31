"""
tests/test_api.py
Tests for api.py: save, delete, patch, check_duplicate, get,
list_items, read_meta, write_meta.
"""

import json

import yaml
import pytest
from pathlib import Path

from loci import api
from loci.tools import vault_history
from loci.tools.frontmatter import split_frontmatter
# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_raw(vault: Path, name: str, fm: dict, body: str = "") -> Path:
    """Write a raw vault file directly (bypassing api.save)."""
    p = vault / name
    p.write_text(
        "---\n" + yaml.dump(fm, allow_unicode=True) + "---\n\n" + body,
        encoding="utf-8",
    )
    return p


# ---------------------------------------------------------------------------
# save
# ---------------------------------------------------------------------------

def test_save_creates_file(tmp_vault):
    result = api.save(type="document", title="Test Doc", body="Hello.", extra_fields={"status": "draft", "subtype": "note"})
    p = Path(result["path"])
    assert p.exists()
    assert result["type"] == "document"
    assert result["title"] == "Test Doc"
    assert len(result["uid"]) == 8


def test_save_frontmatter_written(tmp_vault):
    result = api.save(
        type="task",
        title="My Task",
        body="Do it.",
        tags=["python"],
        summary="A task.",
        extra_fields={"status": "todo", "subtype": "feature"},
    )
    raw = Path(result["path"]).read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert fm["type"] == "task"
    assert fm["tags"] == ["python"]
    assert fm["summary"] == "A task."


def test_save_invalid_type_raises(tmp_vault):
    with pytest.raises(ValueError):
        api.save(type="invalid", title="T", body="")


def test_save_refuses_a_type_inside_extra_fields_that_differs(tmp_vault):
    with pytest.raises(ValueError, match="extra_fields.type"):
        api.save(type="topic", title="Bypass", body="b", extra_fields={"type": "project"})


def test_save_missing_required_field_returns_errors(tmp_vault):
    # task requires status; omitting extra_fields must return {"errors": [...]}
    # and must NOT raise KeyError: 'uid'  (regression for api.save graph-index guard)
    result = api.save(type="task", title="Test", body="test body")
    assert "errors" in result
    assert "uid" not in result


def test_save_a_duplicate_title_is_saved_not_refused(tmp_vault):
    # A title-only similarity is not a refusal: the note is saved, and save
    # attaches a `duplicate` review item pointing at the existing node.
    first = api.save(type="document", title="Duplicate Me", body="", extra_fields={"status": "draft", "subtype": "note"})
    result = api.save(type="document", title="duplicate me", body="", extra_fields={"status": "draft", "subtype": "note"})
    assert "duplicate" not in result
    assert result["uid"] != first["uid"]
    # Both notes exist: two files for the title.
    assert len([p for p in tmp_vault.glob("*.md") if "duplicate-me" in p.name]) == 2
    # The second note carries a `duplicate` review item for the first node.
    fm, _ = split_frontmatter(Path(result["path"]).read_text(encoding="utf-8"))
    review = yaml.safe_load(fm)["needs_user_review"]
    dup_items = [i for i in review if i.get("item") == "duplicate"]
    assert len(dup_items) == 1
    assert dup_items[0]["uid"] == first["uid"]
    assert dup_items[0]["reason"]
    assert dup_items[0]["added"]


def test_save_allow_duplicate_does_not_attach_a_duplicate_review_item(tmp_vault):
    # allow_duplicate=True is the user's explicit "save as new": no review item.
    first = api.save(type="document", title="Duplicate Me", body="first body", extra_fields={"status": "draft", "subtype": "note"})
    second = api.save(
        type="document", title="Duplicate Me", body="second body",
        extra_fields={"status": "draft", "subtype": "note"},
        allow_duplicate=True,
    )
    assert second["uid"] != first["uid"]
    fm, _ = split_frontmatter(Path(second["path"]).read_text(encoding="utf-8"))
    review = yaml.safe_load(fm).get("needs_user_review") or []
    assert not any(i.get("item") == "duplicate" for i in review)


def test_save_refuses_a_duplicate_source_url(tmp_vault):
    url = "https://example.com/same-page"
    api.save(type="bookmark", title="First Bookmark", body="", extra_fields={"source_url": url})
    result = api.save(type="bookmark", title="Second Bookmark", body="", extra_fields={"source_url": url})
    assert result["duplicate"] is True
    assert "first-bookmark" in result["name"]


def test_save_allow_duplicate_writes_a_second_node(tmp_vault):
    first = api.save(type="document", title="Duplicate Me", body="first body", extra_fields={"status": "draft", "subtype": "note"})
    second = api.save(
        type="document", title="Duplicate Me", body="second body", extra_fields={"status": "draft", "subtype": "note"},
        allow_duplicate=True,
    )
    assert "duplicate" not in second
    assert second["uid"] != first["uid"]
    assert second["path"] != first["path"]
    assert Path(second["path"]).exists()
    # The first node survived: its file, its uid, and its body are all intact.
    assert Path(first["path"]).exists()
    # Compare the parsed uid: an all-digit uid is quoted on write, so a raw
    # `uid: <n>` substring check flakes on 1 run in 40.
    first_fm, first_body = split_frontmatter(Path(first["path"]).read_text(encoding="utf-8"))
    assert str(yaml.safe_load(first_fm)["uid"]) == first["uid"]
    assert "first body" in first_body
    assert api.get(first["uid"])


def test_save_does_not_refuse_a_url_prefix(tmp_vault):
    api.save(
        type="bookmark", title="Regex Docs", body="",
        extra_fields={"source_url": "https://docs.python.org/3/library/re.html"},
    )
    result = api.save(
        type="bookmark", title="Python Docs", body="",
        extra_fields={"source_url": "https://docs.python.org/3/"},
    )
    assert "duplicate" not in result


def test_save_similar_sees_a_patched_title(tmp_vault):
    # The similarity scan reads from disk, so a rename must reach it.
    node = api.save(type="document", title="Before Rename", body="", extra_fields={"status": "draft", "subtype": "note"})
    api.patch(node["uid"], {"title": "After Rename"})
    assert api.propose_save(type="document", title="Before Rename", body="", extra_fields={"status": "draft", "subtype": "note"})["similar"] == []
    similar = api.propose_save(type="document", title="After Rename", body="", extra_fields={"status": "draft", "subtype": "note"})["similar"]
    assert [s["uid"] for s in similar] == [node["uid"]]


def test_save_duplicate_check_sees_a_patched_source_url(tmp_vault):
    node = api.save(type="bookmark", title="Moved Page", body="", extra_fields={"source_url": "https://old.example.com/"})
    api.patch(node["uid"], {"source_url": "https://new.example.com/"})
    result = api.save(type="bookmark", title="Another Title", body="", extra_fields={"source_url": "https://new.example.com"})
    assert result["duplicate"] is True
    assert result["uid"] == node["uid"]


def test_save_does_not_treat_a_cited_url_as_a_duplicate(tmp_vault):
    # A task that cites a bookmarked page in references is not the bookmark
    # saved twice; only extra_fields.source_url takes part in the URL check.
    url = "https://example.com/cited-page"
    api.save(type="bookmark", title="The Bookmark", body="", extra_fields={"source_url": url})
    result = api.save(
        type="task", title="Follow up on the cited page", body="",
        extra_fields={"status": "todo", "subtype": "feature"},
        references=[{"url": url, "title": "The page", "source_type": "web"}],
    )
    assert "duplicate" not in result
    assert "uid" in result


def test_save_does_not_refuse_titles_that_share_a_slug(tmp_vault):
    # Slugs truncate at 60 chars; a date past the cut-off must not make the
    # second note a duplicate of the first. Both land on distinct filenames.
    stem = "Meeting notes: Q3 planning session with the platform team"
    first = api.save(type="document", title=f"{stem} — 2026-09-01", body="", extra_fields={"status": "draft", "subtype": "note"})
    second = api.save(type="document", title=f"{stem} — 2026-09-08", body="", extra_fields={"status": "draft", "subtype": "note"})
    assert "duplicate" not in second
    assert second["path"] != first["path"]


def test_save_keeps_non_latin_titles_apart(tmp_vault):
    first = api.save(type="document", title="Отчёт 2024", body="", extra_fields={"status": "draft", "subtype": "note"})
    second = api.save(type="document", title="План 2024", body="", extra_fields={"status": "draft", "subtype": "note"})
    assert "duplicate" not in second
    assert Path(first["path"]).name == "отчёт-2024.md"
    assert Path(second["path"]).name == "план-2024.md"


def test_resolve_mentions_sees_an_alias_added_by_patch(tmp_vault):
    # patch re-indexes the node in place — no rebuild happens — so the alias
    # list it writes must reach the graph, or the mention is reported missing
    # and the skill offers to create a second entity.
    from loci.tools import nx_graph as graph
    node = api.save(type="entity", title="Jonathan Doe", body="", extra_fields={"subtype": "person"})
    graph.get(tmp_vault)
    assert graph.resolve_mentions(["John"])["missing"] == ["John"]
    api.patch(node["uid"], {"aliases": ["John"]})
    hits = graph.resolve_mentions(["John"])
    assert hits["missing"] == []
    assert [h["uid"] for h in hits["found"]] == [node["uid"]]
    assert hits["found"][0]["via"] == "alias"


def test_save_reports_a_bad_type_before_a_duplicate(tmp_vault):
    # The fixture vault has "Testing Strategies"; the type error must win.
    with pytest.raises(ValueError, match="Unknown type"):
        api.save(type="banana", title="Testing Strategies", body="")


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------

def test_delete_removes_file(tmp_vault):
    result = api.save(type="document", title="To Delete", body="", extra_fields={"status": "draft", "subtype": "note"})
    path = result["path"]
    assert Path(path).exists()
    api.delete(path)
    assert not Path(path).exists()


def test_delete_returns_metadata(tmp_vault):
    result = api.save(type="document", title="Del Meta", body="", extra_fields={"status": "draft", "subtype": "note"})
    deleted = api.delete(result["path"])
    assert deleted["deleted"] is True
    assert deleted["path"] == result["path"]


def test_delete_relative_path_resolves(tmp_vault):
    result = api.save(type="document", title="Rel Delete", body="", extra_fields={"status": "draft", "subtype": "note"})
    fname = Path(result["path"]).name
    api.delete(fname)  # relative path
    assert not Path(result["path"]).exists()


def test_delete_missing_file_raises(tmp_vault):
    with pytest.raises(FileNotFoundError):
        api.delete(str(tmp_vault / "nonexistent.md"))


def test_delete_by_uid(tmp_vault):
    result = api.save(type="document", title="UID Delete", body="", extra_fields={"status": "draft", "subtype": "note"})
    api.delete(result["uid"])
    assert not Path(result["path"]).exists()


def test_delete_by_uid_unknown_raises(tmp_vault):
    with pytest.raises(FileNotFoundError, match="deadbeef"):
        api.delete("deadbeef")


def test_delete_directory_raises_not_a_file(tmp_vault):
    (tmp_vault / "somedir").mkdir(exist_ok=True)
    with pytest.raises(FileNotFoundError, match="not a file"):
        api.delete("somedir")
    assert (tmp_vault / "somedir").is_dir()


def test_delete_empty_path_does_not_touch_vault_root(tmp_vault):
    with pytest.raises(FileNotFoundError, match="not a file"):
        api.delete("")
    assert tmp_vault.is_dir()


def test_delete_by_uid_stale_graph_path_raises(tmp_vault):
    """A stale graph path pointing at another node's file must not be deleted."""
    victim = api.save(type="document", title="Victim", body="", extra_fields={"status": "draft", "subtype": "note"})
    stale = api.save(type="document", title="Stale", body="", extra_fields={"status": "draft", "subtype": "note"})
    # Simulate the stale cache: the file moved away and stale's cached path now
    # points at victim's file. Inject after the rebuild the unlink triggers.
    Path(stale["path"]).unlink()
    g = api.graph.get(tmp_vault)
    g.add_node(stale["uid"], path=victim["path"])

    with pytest.raises(FileNotFoundError, match="stale"):
        api.delete(stale["uid"])
    assert Path(victim["path"]).exists()


# ---------------------------------------------------------------------------
# patch
# ---------------------------------------------------------------------------

def test_patch_merges_frontmatter(tmp_vault):
    result = api.save(type="document", title="Patch Me", body="Original.", extra_fields={"status": "draft", "subtype": "note"})
    api.patch(result["path"], {"tags": ["updated"], "status": "done"})
    raw = Path(result["path"]).read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert fm["tags"] == ["updated"]
    assert fm["status"] == "done"
    assert fm["title"] == "Patch Me"  # unchanged field preserved


def test_patch_replaces_body(tmp_vault):
    result = api.save(type="document", title="Body Patch", body="Old body.", extra_fields={"status": "draft", "subtype": "note"})
    api.patch(result["path"], {}, body="New body.")
    raw = Path(result["path"]).read_text(encoding="utf-8")
    assert "New body." in raw
    assert "Old body." not in raw


def test_patch_relative_path_resolves(tmp_vault):
    result = api.save(type="document", title="Rel Patch", body="", extra_fields={"status": "draft", "subtype": "note"})
    fname = Path(result["path"]).name
    patched = api.patch(fname, {"title": "Renamed"})
    assert patched["title"] == "Renamed"


def test_patch_by_uid(tmp_vault):
    result = api.save(type="document", title="UID Patch", body="", extra_fields={"status": "draft", "subtype": "note"})
    patched = api.patch(result["uid"], {"tags": ["by-uid"], "status": "done"})
    assert patched["uid"] == result["uid"]
    fm = yaml.safe_load(Path(result["path"]).read_text(encoding="utf-8").split("---", 2)[1])
    assert fm["tags"] == ["by-uid"]
    assert fm["status"] == "done"


def test_patch_by_uid_replaces_body(tmp_vault):
    result = api.save(type="document", title="UID Body Patch", body="Old body.", extra_fields={"status": "draft", "subtype": "note"})
    api.patch(result["uid"], {}, body="New body.")
    raw = Path(result["path"]).read_text(encoding="utf-8")
    assert "New body." in raw
    assert "Old body." not in raw


def test_patch_by_uid_unknown_raises(tmp_vault):
    with pytest.raises(FileNotFoundError, match="deadbeef"):
        api.patch("deadbeef", {"tags": ["x"]})


def test_patch_directory_raises_not_a_file(tmp_vault):
    (tmp_vault / "patchdir").mkdir(exist_ok=True)
    with pytest.raises(FileNotFoundError, match="not a file"):
        api.patch("patchdir", {"tags": ["x"]})


def test_patch_by_uid_stale_graph_path_raises(tmp_vault):
    """A stale graph path must not let a patch write into another node's file."""
    victim = api.save(type="document", title="Patch Victim", body="Untouched.", extra_fields={"status": "draft", "subtype": "note"})
    stale = api.save(type="document", title="Patch Stale", body="", extra_fields={"status": "draft", "subtype": "note"})
    Path(stale["path"]).unlink()
    g = api.graph.get(tmp_vault)
    g.add_node(stale["uid"], path=victim["path"])

    with pytest.raises(FileNotFoundError, match="stale"):
        api.patch(stale["uid"], {"tags": ["clobbered"]})
    fm = yaml.safe_load(Path(victim["path"]).read_text(encoding="utf-8").split("---", 2)[1])
    assert fm["title"] == "Patch Victim"
    assert fm.get("tags") != ["clobbered"]


def test_patch_returns_metadata(tmp_vault):
    result = api.save(type="document", title="Patch Return", body="", extra_fields={"status": "draft", "subtype": "note"})
    patched = api.patch(result["path"], {"tags": ["x"]})
    assert patched["uid"] == result["uid"]
    assert patched["type"] == "document"


# ---------------------------------------------------------------------------
# check_duplicate
# ---------------------------------------------------------------------------

def test_check_duplicate_invalid_type_raises(tmp_vault):
    with pytest.raises(ValueError, match="Unknown type"):
        api.check_duplicate(type="banana", title="T")


def test_check_duplicate_no_match(tmp_vault):
    result = api.check_duplicate(type="document", title="totally unique xyzzy99")
    assert result == {"duplicate": False}


def test_check_duplicate_finds_match(tmp_vault):
    api.save(type="document", title="Duplicate Me", body="", extra_fields={"status": "draft", "subtype": "note"})
    result = api.check_duplicate(type="document", title="Duplicate Me")
    assert result["duplicate"] is True
    assert "duplicate-me" in result["name"]


# ---------------------------------------------------------------------------
# get
# ---------------------------------------------------------------------------

def test_get_reads_file(tmp_vault):
    result = api.save(type="document", title="Readable", body="Read this.", extra_fields={"status": "draft", "subtype": "note"})
    text = api.get(result["path"])
    assert "Read this." in text
    assert "Readable" in text


def test_get_relative_path_resolves(tmp_vault):
    result = api.save(type="document", title="Rel Get", body="content", extra_fields={"status": "draft", "subtype": "note"})
    fname = Path(result["path"]).name
    text = api.get(fname)
    assert "content" in text


def test_get_missing_file_raises(tmp_vault):
    with pytest.raises(FileNotFoundError):
        api.get(str(tmp_vault / "ghost.md"))


def test_get_by_uid(tmp_vault):
    result = api.save(type="document", title="UID Lookup", body="found by uid", extra_fields={"status": "draft", "subtype": "note"})
    uid = result["uid"]
    text = api.get(uid)
    assert "found by uid" in text
    assert "UID Lookup" in text


def test_get_by_uid_unknown_raises(tmp_vault):
    with pytest.raises(FileNotFoundError):
        api.get("deadbeef")


def test_get_context_returns_full_note_below_token_limit(tmp_vault):
    node = api.save(
        type="document", title="Small note", body="# Purpose\n\nA short note.",
        summary="A concise summary.", extra_fields={"status": "draft", "subtype": "note"},
    )

    result = api.get_context(node["uid"], max_tokens=1000)

    assert result["mode"] == "full"
    assert result["title"] == "Small note"
    assert result["summary"] == "A concise summary."
    assert "A short note." in result["content"]
    assert result["estimated_tokens"] > 0


def test_get_context_returns_overview_and_chunks_for_large_note(tmp_vault):
    node = api.save(
        type="document", title="Large note", body="# Findings\n\n" + ("Evidence. " * 30),
        summary="A note with a long findings section.",
        extra_fields={"status": "draft", "subtype": "note"},
    )

    result = api.get_context(node["uid"], max_tokens=5)

    assert result["mode"] == "outline"
    assert result["title"] == "Large note"
    assert result["summary"] == "A note with a long findings section."
    assert "content" not in result
    assert result["outline_hash"]
    assert result["chunks"]
    assert all("text" not in chunk for chunk in result["chunks"])
    assert any(chunk["heading_path"] == ["Findings"] for chunk in result["chunks"])


def test_get_chunk_reads_only_selected_chunk_and_rejects_stale_outline(tmp_vault):
    node = api.save(
        type="document", title="Chunked note",
        body="# One\n\nFirst section.\n\n# Two\n\nSecond section.",
        extra_fields={"status": "draft", "subtype": "note"},
    )
    outline = api.get_context(node["uid"], max_tokens=25)
    first = next(chunk for chunk in outline["chunks"] if chunk["heading_path"] == ["One"])

    result = api.get_chunk(
        node["uid"], first["id"], outline["outline_hash"], max_tokens=25,
    )

    assert result["heading_path"] == ["One"]
    assert "First section." in result["content"]
    assert "Second section." not in result["content"]
    with pytest.raises(ValueError, match="stale"):
        api.get_chunk(node["uid"], first["id"], "stale-hash", max_tokens=25)


def test_get_chunk_refuses_an_outline_hash_from_a_different_token_budget(tmp_vault):
    """Chunk ids are positions in a budget-dependent split, so the same id means
    different text at a different max_tokens. The hash has to cover the budget,
    or a mismatched follow-up read returns the wrong section with no error."""
    body = "# Alpha\n\n" + ("alpha line.\n\n" * 12) + "# Omega\n\nOmega tail.\n"
    node = api.save(
        type="document", title="Budget sensitive", body=body,
        extra_fields={"status": "draft", "subtype": "note"},
    )
    narrow = api.get_context(node["uid"], max_tokens=10)
    wide = api.get_context(node["uid"], max_tokens=60)
    # An id both outlines carry, so the refusal is about the budget and not a
    # missing chunk: at the narrow budget it is a fragment of Alpha, at the wide
    # one it covers more text.
    shared_id = "chunk-1"

    assert narrow["outline_hash"] != wide["outline_hash"]
    assert any(chunk["id"] == shared_id for chunk in narrow["chunks"])
    assert any(chunk["id"] == shared_id for chunk in wide["chunks"])
    narrow_chunk = api.get_chunk(node["uid"], shared_id, narrow["outline_hash"], max_tokens=10)
    wide_chunk = api.get_chunk(node["uid"], shared_id, wide["outline_hash"], max_tokens=60)
    assert narrow_chunk["content"] != wide_chunk["content"]
    with pytest.raises(ValueError, match="stale"):
        api.get_chunk(node["uid"], shared_id, narrow["outline_hash"], max_tokens=60)


def test_get_chunk_rejects_an_unknown_chunk_id(tmp_vault):
    node = api.save(
        type="document", title="Unknown chunk", body="# A\n\n" + ("text. " * 40),
        extra_fields={"status": "draft", "subtype": "note"},
    )
    outline = api.get_context(node["uid"], max_tokens=10)

    with pytest.raises(ValueError, match="Unknown chunk id"):
        api.get_chunk(node["uid"], "chunk-9999", outline["outline_hash"], max_tokens=10)


def test_get_context_outline_size_does_not_grow_with_the_note(tmp_vault):
    """An outline that floods the context defeats the point of the outline: a
    note with four times the sections must not produce a bigger outline."""
    def dense(title, sections):
        body = "".join(
            f"## Section {i}\n\nBody line for section {i}.\n\n" for i in range(sections)
        )
        node = api.save(
            type="document", title=title, body=body,
            extra_fields={"status": "draft", "subtype": "note"},
        )
        return api.get_context(node["uid"], max_tokens=200)

    small = dense("Dense 300", 300)
    large = dense("Dense 1200", 1200)

    assert small["mode"] == large["mode"] == "outline"
    assert large["chunks_total"] > small["chunks_total"] >= 300
    assert len(json.dumps(large)) <= 4000
    assert len(json.dumps(large)) <= len(json.dumps(small)) * 1.5
    assert len(small["chunks"]) < small["chunks_total"]
    assert small["next_chunk_offset"] == len(small["chunks"])

    second_page = api.get_context(
        small["uid"], max_tokens=200, chunk_offset=small["next_chunk_offset"],
    )
    assert second_page["chunks"][0]["id"] != small["chunks"][0]["id"]
    assert second_page["chunk_offset"] == small["next_chunk_offset"]


@pytest.mark.parametrize("max_tokens", [10, 200, 1000, 4000])
def test_get_context_outline_honours_the_token_budget_it_was_given(tmp_vault, max_tokens):
    """The budget has to bound the outline for hostile shapes too — long heading
    titles and deep nesting, which no excerpt limit touches. A floor applies
    (the outline always offers a usable page), so that is what is asserted."""
    long_title = "Heading " * 120               # ~960 chars per heading
    body = "".join(
        f"# {long_title} L1 {i}\n\n## {long_title} L2 {i}\n\n### {long_title} L3 {i}\n\n"
        f"Body text for section {i}.\n\n"
        for i in range(200)
    )
    node = api.save(
        type="document", title="Hostile headings", body=body,
        extra_fields={"status": "draft", "subtype": "note"},
    )

    outline = api.get_context(node["uid"], max_tokens=max_tokens)

    assert outline["mode"] == "outline"
    budget_chars = max_tokens * 4
    assert len(json.dumps(outline)) <= max(budget_chars, api.OUTLINE_FLOOR_CHARS)
    # Still usable: a page of chunks, each with a heading path that says where it is.
    assert outline["chunks"]
    assert all(chunk["heading_path"] for chunk in outline["chunks"])


def test_get_context_rejects_a_chunk_offset_past_the_end(tmp_vault):
    """An empty page with next_chunk_offset None reads as 'walk finished' while
    chunks_total says otherwise, so a mis-paged walk must be told, not guessed."""
    node = api.save(
        type="document", title="Paged note", body="# A\n\n" + ("text. " * 400),
        extra_fields={"status": "draft", "subtype": "note"},
    )
    outline = api.get_context(node["uid"], max_tokens=20)

    with pytest.raises(ValueError, match="chunk_offset"):
        api.get_context(node["uid"], max_tokens=20, chunk_offset=outline["chunks_total"] + 5)


def test_get_context_outline_fields_describe_the_node_and_the_request(tmp_vault):
    """Every descriptor field the skill tells the model to choose chunks by has
    to actually arrive: excerpts, sizes, part numbering, and the echoed budget."""
    node = api.save(
        type="document", title="Described note",
        body="# Alpha\n\n" + ("Alpha body sentence. " * 30) + "\n# Beta\n\nBeta body.\n",
        summary="A note with two sections.",
        extra_fields={"status": "draft", "subtype": "note"},
    )

    outline = api.get_context(node["uid"], max_tokens=40)

    assert outline["uid"] == node["uid"]
    assert outline["max_tokens"] == 40
    assert outline["size_chars"] == len(api.get(node["uid"]))
    assert outline["estimated_tokens"] == (outline["size_chars"] + 3) // 4
    alpha_parts = [c for c in outline["chunks"] if c["heading_path"] == ["Alpha"]]
    assert len(alpha_parts) > 1, "a long section should be split into parts"
    assert [c["part"] for c in alpha_parts] == list(range(1, len(alpha_parts) + 1))
    assert all(c["parts"] == alpha_parts[0]["parts"] for c in alpha_parts)
    assert all(c["estimated_tokens"] > 0 for c in outline["chunks"])
    # The excerpt is the selection signal: non-empty, and not just the heading back.
    first = alpha_parts[0]
    assert first["excerpt"]
    assert not first["excerpt"].startswith("# Alpha")
    assert "Alpha body sentence" in first["excerpt"]

    chunk = api.get_chunk(node["uid"], first["id"], outline["outline_hash"], max_tokens=40)
    assert chunk["uid"] == node["uid"]
    assert chunk["title"] == "Described note"
    assert chunk["summary"] == "A note with two sections."
    assert (chunk["part"], chunk["parts"]) == (first["part"], first["parts"])
    assert chunk["estimated_tokens"] == first["estimated_tokens"]


def test_get_context_excerpts_shrink_with_the_budget(tmp_vault):
    """The small-budget bound rests on excerpts shrinking, not on luck."""
    node = api.save(
        type="document", title="Excerpt budget",
        body="".join(f"## S{i}\n\n{'word ' * 80}\n\n" for i in range(400)),
        extra_fields={"status": "draft", "subtype": "note"},
    )

    # 200 tokens means 800-char chunks: big enough that the excerpt limit, not
    # the chunk, is what keeps a descriptor small.
    tight = api.get_context(node["uid"], max_tokens=200)
    roomy = api.get_context(node["uid"], max_tokens=4000)

    tight_len = max(len(c["excerpt"]) for c in tight["chunks"])
    roomy_len = max(len(c["excerpt"]) for c in roomy["chunks"])
    assert tight_len < roomy_len
    # The floor is what a tight budget is allowed to spend, not the full excerpt.
    assert tight_len <= api._MIN_EXCERPT_CHARS + 1       # +1 for the ellipsis
    assert roomy_len <= api._MAX_EXCERPT_CHARS


def test_get_context_reads_a_note_at_exactly_the_budget_in_full(tmp_vault):
    """The one decision this tool exists to make, pinned at its boundary."""
    node = api.save(
        type="document", title="Boundary", body="# B\n\nbody.\n",
        extra_fields={"status": "draft", "subtype": "note"},
    )
    size = len(api.get(node["uid"]))

    assert api.get_context(node["uid"], max_tokens=size // 4 + 1)["mode"] == "full"
    exact = api.get_context(node["uid"], max_tokens=-(-size // 4))
    assert exact["mode"] == "full", "a note that exactly fits the budget is not an outline"
    assert api.get_context(node["uid"], max_tokens=(size - 1) // 4)["mode"] == "outline"


@pytest.mark.parametrize("bad_offset", [-1, True, 1.5, "2"])
def test_get_context_rejects_a_chunk_offset_that_is_not_a_count(tmp_vault, bad_offset):
    """bool is an int in Python: True would silently become offset 1."""
    node = api.save(
        type="document", title="Offset guard", body="# A\n\n" + ("text. " * 200),
        extra_fields={"status": "draft", "subtype": "note"},
    )

    with pytest.raises(ValueError, match="chunk_offset"):
        api.get_context(node["uid"], max_tokens=20, chunk_offset=bad_offset)


def test_get_context_pages_to_the_end_without_looping(tmp_vault):
    """next_chunk_offset must terminate: a model following it walks the note once."""
    node = api.save(
        type="document", title="Walkable",
        body="".join(f"## S{i}\n\nBody {i}.\n\n" for i in range(60)),
        extra_fields={"status": "draft", "subtype": "note"},
    )

    seen, offset, pages = [], 0, 0
    while True:
        page = api.get_context(node["uid"], max_tokens=200, chunk_offset=offset)
        seen += [c["id"] for c in page["chunks"]]
        pages += 1
        assert pages <= page["chunks_total"], "paging did not terminate"
        if page["next_chunk_offset"] is None:
            break
        offset = page["next_chunk_offset"]

    assert pages > 1
    assert seen == [f"chunk-{i}" for i in range(1, page["chunks_total"] + 1)]


def test_get_context_outlines_a_body_less_node(tmp_vault):
    """A frontmatter-only node still has to offer something readable."""
    _write_raw(
        tmp_vault, "bodyless.md",
        {"uid": "bdls0001", "type": "document", "title": "Body-less", "subtype": "note",
         "summary": "x " * 300},
    )

    outline = api.get_context("bodyless.md", max_tokens=10)

    assert outline["mode"] == "outline"
    assert outline["chunks_total"] >= 1
    assert outline["chunks"]
    chunk = api.get_chunk(
        "bodyless.md", outline["chunks"][0]["id"], outline["outline_hash"], max_tokens=10,
    )
    assert chunk["content"]


def test_get_context_reads_a_historical_version(tmp_vault, monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")      # off by default in the suite
    node = api.save(
        type="document", title="Versioned note", body="# Draft\n\nOriginal text.",
        extra_fields={"status": "draft", "subtype": "note"},
    )
    api.patch(node["uid"], {"status": "active"}, body="# Draft\n\nRewritten text.")
    commits = api.history(node["uid"])
    first_commit = commits[-1]["commit"]

    result = api.get_context(node["uid"], max_tokens=1000, commit=first_commit)

    assert result["mode"] == "full"
    assert "Original text." in result["content"]
    assert "Rewritten text." not in result["content"]


def test_get_context_does_not_read_the_frontmatter_fence_as_a_setext_underline(tmp_vault):
    """The frontmatter `---` fence is split off before chunking, so the only
    heading is the body's setext heading — never a frontmatter field line."""
    node = api.save(
        type="document", title="Setext note",
        body="Real heading\n=====\n\n" + ("Body line under the heading.\n" * 6),
        summary="A summary that is not a heading.",
        extra_fields={"status": "draft", "subtype": "note"},
    )

    outline = api.get_context(node["uid"], max_tokens=10)

    assert outline["mode"] == "outline"
    paths = {tuple(chunk["heading_path"]) for chunk in outline["chunks"]}
    assert paths == {("Real heading",)}


def test_get_context_history_does_not_read_the_frontmatter_fence_as_a_setext_underline(
    tmp_vault, monkeypatch
):
    """The history-snapshot path splits frontmatter off the same way the live
    path does, so a setext body read back at an old commit stays clean."""
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")      # off by default in the suite
    node = api.save(
        type="document", title="Versioned setext note",
        body="Real heading\n=====\n\n" + ("Original line.\n" * 6),
        extra_fields={"status": "draft", "subtype": "note"},
    )
    api.patch(node["uid"], {"status": "active"}, body="Real heading\n=====\n\nRewritten.\n")
    first_commit = api.history(node["uid"])[-1]["commit"]

    outline = api.get_context(node["uid"], max_tokens=10, commit=first_commit)

    assert outline["mode"] == "outline"
    paths = {tuple(chunk["heading_path"]) for chunk in outline["chunks"]}
    assert paths == {("Real heading",)}


def test_get_context_does_not_misread_a_body_less_nodes_frontmatter_fence(tmp_vault):
    """A frontmatter-only note with no body (and no trailing newline after the
    closing fence) still must not turn its own `---` fence into a setext heading."""
    (tmp_vault / "frontmatter-only.md").write_text(
        "---\nuid: fmonly01\ntype: document\ntitle: Frontmatter only\n---",
        encoding="utf-8",
    )

    outline = api.get_context("frontmatter-only.md", max_tokens=10)

    assert outline["mode"] == "outline"
    assert all(chunk["heading_path"] == [] for chunk in outline["chunks"])


def test_get_context_history_does_not_misread_a_body_less_nodes_frontmatter_fence(
    tmp_vault, monkeypatch
):
    """The history/commit path runs the same body-less `_node_chunks` branch, so
    a body-less note read back at a commit must not turn its `---` fence into a
    setext heading either."""
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")      # off by default in the suite
    api.save(
        type="document", title="Seed note", body="seed",
        extra_fields={"status": "draft", "subtype": "note"},
    )
    (tmp_vault / "frontmatter-only.md").write_text(
        "---\nuid: fmonly02\ntype: document\ntitle: Frontmatter only\n---",
        encoding="utf-8",
    )
    commit = vault_history.snapshot_outside(tmp_vault)
    assert commit

    outline = api.get_context("frontmatter-only.md", max_tokens=10, commit=commit)

    assert outline["mode"] == "outline"
    assert all(chunk["heading_path"] == [] for chunk in outline["chunks"])


def test_get_context_chunks_a_crlf_body_losslessly_and_within_budget(tmp_vault):
    """Vaults written on Windows hold CRLF bodies; the chunks still have to
    rejoin to the body as read and stay inside the budget."""
    body = "# Windows\r\n\r\n" + "".join(f"Line {i} of the note.\r\n" for i in range(40))
    _write_raw(
        tmp_vault, "crlf-note.md",
        {"uid": "crlf0001", "type": "document", "title": "CRLF note", "subtype": "note"},
        body,
    )
    _, read_body = split_frontmatter(api.get("crlf-note.md"))

    outline = api.get_context("crlf-note.md", max_tokens=40)
    chunks = [
        api.get_chunk("crlf-note.md", chunk["id"], outline["outline_hash"], max_tokens=40)
        for chunk in outline["chunks"]
    ]

    assert outline["chunks_total"] == len(outline["chunks"])
    assert "".join(chunk["content"] for chunk in chunks) == read_body
    assert all(len(chunk["content"]) <= 40 * 4 for chunk in chunks)


def test_get_context_rejects_nonpositive_token_limit(tmp_vault):
    with pytest.raises(ValueError, match="positive"):
        api.get_context("missing.md", max_tokens=0)


def test_get_context_rejects_a_boolean_token_limit(tmp_vault):
    """bool is an int in Python: True would otherwise become a 4-character budget."""
    with pytest.raises(ValueError, match="positive"):
        api.get_context("missing.md", max_tokens=True)


def test_get_appends_asset_path_for_large_asset(tmp_vault):
    """When has_asset is a list and asset is large/binary, path reference is appended."""
    loci_root = tmp_vault.parent
    uid = "asst0001"

    from loci.tools import asset_registry as ar
    asset_content = b"\x00" * (ar.SIZE_THRESHOLD_BYTES + 1)
    asset_file = ar.assets_dir(loci_root) / f"{uid}.pdf"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    asset_file.write_bytes(asset_content)

    has_asset = [{"format": "pdf", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.pdf"}]}]
    p = _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "Asset Doc", "has_asset": has_asset},
    )
    text = api.get(str(p))
    assert "asset_path" in text
    assert "application/pdf" in text


def test_get_inlines_small_text_asset(tmp_vault):
    """When has_asset is a list and asset is small text, content is inlined."""
    loci_root = tmp_vault.parent
    uid = "asst0002"

    from loci.tools import asset_registry as ar
    asset_content = b"<html>inline content</html>"
    asset_file = ar.assets_dir(loci_root) / f"{uid}.html"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    asset_file.write_bytes(asset_content)

    has_asset = [{"format": "html", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.html"}]}]
    p = _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "HTML Asset", "has_asset": has_asset},
    )
    text = api.get(str(p))
    assert "inline content" in text


# ---------------------------------------------------------------------------
# list_items
# ---------------------------------------------------------------------------

def test_list_items_returns_all_types(tmp_vault):
    api.save(type="document", title="Doc One", body="", extra_fields={"status": "draft", "subtype": "note"})
    api.save(type="task", title="Task One", body="", extra_fields={"status": "todo", "subtype": "feature"})
    result = api.list_items()
    assert "document" in result
    assert "task" in result


def test_list_items_filtered_by_type(tmp_vault):
    api.save(type="document", title="Doc A", body="", extra_fields={"status": "draft", "subtype": "note"})
    api.save(type="task", title="Task A", body="", extra_fields={"status": "todo", "subtype": "feature"})
    result = api.list_items(type="task")
    assert "task" in result
    assert "document" not in result


def test_list_items_empty_vault_returns_empty(tmp_path):
    """list_items on a vault with no .md files returns {}."""
    import os
    vault = tmp_path / "empty_vault"
    vault.mkdir()
    os.environ["LOCI_VAULT_ROOT"] = str(vault)
    try:
        result = api.list_items()
        assert result == {}
    finally:
        del os.environ["LOCI_VAULT_ROOT"]


# ---------------------------------------------------------------------------
# read_meta / write_meta
# ---------------------------------------------------------------------------

def _make_meta_dir(vault: Path) -> Path:
    meta = vault / "meta"
    meta.mkdir(exist_ok=True)
    for name in ["type-dictionary.md", "tag-dictionary.md", "field-dictionary.md",
                 "relation-dictionary.md", "foreign-definitions.md"]:
        (meta / name).write_text(f"# {name}\n", encoding="utf-8")
    (meta / "ontology.yaml").write_text("types: []\n", encoding="utf-8")
    (meta / "ontology-user.yaml").write_text("types: []\n", encoding="utf-8")
    return meta


def test_read_meta_config_returns_vault_root(tmp_vault):
    result = api.read_meta("config")
    assert "vault_root" in result


def test_read_meta_known_file(tmp_vault):
    _make_meta_dir(tmp_vault)
    result = api.read_meta("tag-dictionary")
    assert "tag-dictionary" in result


def test_read_meta_unknown_file_raises(tmp_vault):
    with pytest.raises(ValueError, match="Unknown meta file"):
        api.read_meta("nonexistent-file")


def test_read_meta_ontology(tmp_vault):
    _make_meta_dir(tmp_vault)
    result = api.read_meta("ontology")
    assert "types" in result


def test_read_meta_ontology_user(tmp_vault):
    _make_meta_dir(tmp_vault)
    result = api.read_meta("ontology-user")
    assert "types" in result


def test_read_meta_ontology_guide_from_vault(tmp_vault):
    meta = _make_meta_dir(tmp_vault)
    (meta / "ontology-guide.md").write_text("# vault copy\n", encoding="utf-8")
    assert api.read_meta("ontology-guide") == "# vault copy\n"


def test_read_meta_ontology_guide_falls_back_to_references(tmp_vault):
    # Unseeded vault (a vault never opened by the server): the canonical copy in references/ answers.
    _make_meta_dir(tmp_vault)
    assert not (tmp_vault / "meta" / "ontology-guide.md").exists()
    result = api.read_meta("ontology-guide")
    assert "# The Ontology" in result


def test_read_meta_agent_instructions_returns_the_global_instructions(tmp_vault):
    """The standing agent instructions are served under their own meta key."""
    _make_meta_dir(tmp_vault)
    assert not (tmp_vault / "meta" / "agent-instructions.md").exists()
    result = api.read_meta("agent-instructions")
    assert "Loci is my main long-term memory." in result
    assert "Do not ask me first unless my Loci settings say to ask about conversations." in result
    assert "create a new type or relation" in result


def test_read_meta_agent_instructions_works_without_a_vault(monkeypatch, tmp_path):
    """The setup card's "Copy text" runs before the user has chosen a vault, so
    agent-instructions must answer pre-vault from the packaged copy instead of
    raising LOCI_NOT_CONFIGURED like the other vault-backed keys."""
    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "absent" / "config.yml"))
    result = api.read_meta("agent-instructions")
    assert result.startswith("Loci is my main long-term memory.")


def test_read_meta_behavior_returns_the_effective_policy(tmp_vault):
    """The ask-first list is served under its own meta key, resolved the way
    behavior_rules.load() resolves it: the vault file first, the packaged
    default underneath."""
    result = api.read_meta("behavior")
    assert "automatic_saving" in result
    assert "ask_first" in result
    assert "project" in result


def test_read_meta_behavior_includes_review_before_save(tmp_vault, monkeypatch):
    """read_meta(file="behavior") also reports the effective review_before_save
    the review gate reads, so the served policy is the same one the gate acts on."""
    from loci import review_gate

    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    assert yaml.safe_load(api.read_meta("behavior"))["review_before_save"] is True

    monkeypatch.setenv(review_gate.ENV_VAR, "0")
    assert yaml.safe_load(api.read_meta("behavior"))["review_before_save"] is False


def test_read_meta_behavior_falls_back_to_the_packaged_default(tmp_vault):
    """Without a vault/skills/behavior.yaml the packaged default answers, so the
    ask-first list is still visible to the agent."""
    (tmp_vault / "skills" / "behavior.yaml").unlink()
    result = api.read_meta("behavior")
    assert "ask_first" in result
    assert "project" in result


@pytest.mark.parametrize("key", [
    "type-dictionary",
    "type-decision",
    "tag-dictionary",
    "field-dictionary",
    "relation-dictionary",
    "relation-dictionary-user",
    "foreign-definitions",
    "ontology",
    "ontology-user",
    "scheme-dictionary",
    "scheme-dictionary-user",
    "ontology-guide",
    "has-asset-guide",
    "update-workflow",
    "agent-instructions",
])
def test_read_meta_every_key_falls_back_to_references(tmp_vault, key):
    """An unseeded vault must still answer every meta key.

    The registries already fall back to references/, so without this the model
    cannot read the ontology it is nonetheless validated against on write.
    """
    # No meta/ at all — a vault the server never seeded.
    assert not (tmp_vault / "meta").exists()
    assert api.read_meta(key).strip()


def test_write_meta_writable_file(tmp_vault):
    _make_meta_dir(tmp_vault)
    path = api.write_meta("tag-dictionary", "# updated\nnew content\n")
    assert Path(path).read_text(encoding="utf-8") == "# updated\nnew content\n"


def test_write_meta_ontology_user(tmp_vault):
    _make_meta_dir(tmp_vault)
    content = "types:\n  - name: recipe\n    extends: procedure\n"
    path = api.write_meta("ontology-user", content)
    assert Path(path).read_text(encoding="utf-8") == content


def test_write_meta_creates_missing_meta_dir(tmp_vault):
    """read_meta answers from references/ for an unseeded vault, so the model
    can reach the write with no meta/ on disk (an HTTP-only vault)."""
    assert not (tmp_vault / "meta").exists()

    path = api.write_meta("tag-dictionary", "# my tags\n")

    assert Path(path).read_text(encoding="utf-8") == "# my tags\n"


def test_write_meta_readonly_file_raises(tmp_vault):
    with pytest.raises(ValueError, match="read-only"):
        api.write_meta("type-dictionary", "content")


def test_write_meta_ontology_readonly_raises(tmp_vault):
    with pytest.raises(ValueError, match="read-only"):
        api.write_meta("ontology", "content")


def test_write_meta_unknown_file_raises(tmp_vault):
    with pytest.raises(ValueError):
        api.write_meta("nonexistent", "content")


# ---------------------------------------------------------------------------
# _vault_root error path
# ---------------------------------------------------------------------------

def test_vault_root_raises_when_no_config(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "nonexistent.yml"))
    with pytest.raises(RuntimeError, match="set_vault_root"):
        api._vault_root()


# ---------------------------------------------------------------------------
# generate_uid
# ---------------------------------------------------------------------------

def test_generate_uid_returns_8_char_hex(tmp_vault):
    import re
    uid = api.generate_uid()
    assert re.fullmatch(r"[0-9a-f]{8}", uid)


# ---------------------------------------------------------------------------
# get — asset error path
# ---------------------------------------------------------------------------

def test_get_asset_missing_appends_error(tmp_vault):
    """has_asset list with unreachable local location → error note appended."""
    uid = "noasset1"
    has_asset = [{"format": "pdf", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.pdf"}]}]
    p = _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "Missing Asset", "has_asset": has_asset},
    )
    text = api.get(str(p))
    assert "asset_error" in text


# ---------------------------------------------------------------------------
# resolve_asset
# ---------------------------------------------------------------------------

def test_resolve_asset(tmp_vault):
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "rslv0001"
    asset_file = ar.assets_dir(loci_root) / f"{uid}.html"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    asset_file.write_bytes(b"<html/>")

    has_asset = [{"format": "html", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.html"}]}]
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "Asset Doc", "has_asset": has_asset, "status": "draft", "subtype": "note"},
    )

    result = api.resolve_asset(uid)
    assert result["format"] == "html"
    assert result["size_bytes"] == len(b"<html/>")


def test_resolve_asset_uid_not_in_graph_raises(tmp_vault):
    """UID with no vault node raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError, match="No vault node"):
        api.resolve_asset("deadbeef")


def test_resolve_asset_has_asset_boolean_raises(tmp_vault):
    """Node with legacy has_asset: true (boolean) raises FileNotFoundError."""
    uid = "legc0001"
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "Legacy", "has_asset": True},
    )
    with pytest.raises(FileNotFoundError, match="has no asset locations"):
        api.resolve_asset(uid)


def test_resolve_asset_has_asset_missing_raises(tmp_vault):
    """Node with no has_asset field raises FileNotFoundError."""
    uid = "nohas001"
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "No Asset"},
    )
    with pytest.raises(FileNotFoundError, match="has no asset locations"):
        api.resolve_asset(uid)


def test_resolve_asset_format_not_found_raises(tmp_vault):
    """Requesting a format not in has_asset raises ValueError."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "fmtnf001"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    (ar.assets_dir(loci_root) / f"{uid}.html").write_bytes(b"<html/>")

    has_asset = [{"format": "html", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.html"}]}]
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "HTML Only Asset", "has_asset": has_asset},
    )
    with pytest.raises(ValueError, match="No 'pdf' format"):
        api.resolve_asset(uid, format="pdf")


def test_resolve_asset_all_locations_fail_raises(tmp_vault):
    """All locations unreachable raises FileNotFoundError mentioning 'not reachable'."""
    uid = "noreac01"
    has_asset = [{"format": "pdf", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.pdf"}]}]
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "Gone Asset", "has_asset": has_asset},
    )
    with pytest.raises(FileNotFoundError, match="not reachable"):
        api.resolve_asset(uid)


def test_resolve_asset_selects_primary_variant(tmp_vault):
    """When no format specified, the primary variant is preferred over others."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "prim0001"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    (ar.assets_dir(loci_root) / f"{uid}.html").write_bytes(b"<html/>")
    (ar.assets_dir(loci_root) / f"{uid}.pdf").write_bytes(b"%PDF")

    has_asset = [
        {"format": "html", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.html"}]},
        {"format": "pdf", "locations": [{"scheme": "local", "path": f"assets/{uid}.pdf"}]},
    ]
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "Multi-format Asset", "has_asset": has_asset},
    )
    result = api.resolve_asset(uid)
    assert result["format"] == "html"


def test_resolve_asset_falls_back_to_first_when_no_primary(tmp_vault):
    """When no variant has primary=True, the first valid variant is used."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "nopri001"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    (ar.assets_dir(loci_root) / f"{uid}.html").write_bytes(b"<html/>")

    has_asset = [{"format": "html", "locations": [{"scheme": "local", "path": f"assets/{uid}.html"}]}]
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "No-primary Asset", "has_asset": has_asset},
    )
    result = api.resolve_asset(uid)
    assert result["format"] == "html"


def test_resolve_asset_by_explicit_format(tmp_vault):
    """Requesting a specific format by name returns that variant, not the primary."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "fmtok001"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    (ar.assets_dir(loci_root) / f"{uid}.html").write_bytes(b"<html/>")
    (ar.assets_dir(loci_root) / f"{uid}.pdf").write_bytes(b"%PDF")

    has_asset = [
        {"format": "html", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.html"}]},
        {"format": "pdf", "locations": [{"scheme": "local", "path": f"assets/{uid}.pdf"}]},
    ]
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "PDF Asset", "has_asset": has_asset},
    )
    result = api.resolve_asset(uid, format="pdf")
    assert result["format"] == "pdf"


# ---------------------------------------------------------------------------
# find_unregistered_assets
# ---------------------------------------------------------------------------

def test_find_unregistered_no_assets_dir(tmp_vault):
    """No assets/ directory → returns []."""
    result = api.find_unregistered_assets()
    assert result == []


def test_find_unregistered_assets_returns_orphan(tmp_vault):
    """Files in assets/ with no vault node registration are returned."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    (ar.assets_dir(loci_root) / "orphan.html").write_bytes(b"data")
    result = api.find_unregistered_assets()
    assert "assets/orphan.html" in result


def test_find_unregistered_excludes_registered_files(tmp_vault):
    """Files claimed by a vault node's has_asset list are not returned."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "reg00001"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    (ar.assets_dir(loci_root) / f"{uid}.html").write_bytes(b"<html/>")

    has_asset = [{"format": "html", "primary": True, "locations": [{"scheme": "local", "path": f"assets/{uid}.html"}]}]
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "Registered Asset", "has_asset": has_asset},
    )
    result = api.find_unregistered_assets()
    assert f"assets/{uid}.html" not in result


def test_find_unregistered_ignores_dotfiles(tmp_vault):
    """Dotfiles in assets/ are always excluded."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    (ar.assets_dir(loci_root) / ".tmp_draft.pdf").write_bytes(b"%PDF")
    result = api.find_unregistered_assets()
    assert not any(".tmp_draft.pdf" in r for r in result)


def test_find_unregistered_handles_absolute_loc_path(tmp_vault):
    """Absolute paths in loc.path are normalised to relative and recognised as registered."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "absp0001"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    asset_file = ar.assets_dir(loci_root) / f"{uid}.pdf"
    asset_file.write_bytes(b"%PDF")

    has_asset = [{"format": "pdf", "primary": True, "locations": [{"scheme": "local", "path": str(asset_file)}]}]
    _write_raw(
        tmp_vault, f"{uid}-doc.md",
        {"uid": uid, "type": "document", "title": "Abs Path Asset", "has_asset": has_asset},
    )
    result = api.find_unregistered_assets()
    assert f"assets/{uid}.pdf" not in result


# ---------------------------------------------------------------------------
# save_asset
# ---------------------------------------------------------------------------

def test_save_asset_full_sequence(tmp_vault):
    result = api.save_asset(
        content=b"<html>hello</html>",
        format="html",
        mime_type="text/html",
        title="My HTML Asset",
        tags=["web"],
    )
    assert "uid" in result
    assert Path(result["asset_path"]).exists()
    assert Path(result["vault_path"]).exists()
    # Intent file cleaned up
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    assert not list(ar.pending_dir(loci_root).glob("*.json"))
    # Vault node has has_asset as list with local scheme
    raw = Path(result["vault_path"]).read_text(encoding="utf-8")
    fm = yaml.safe_load(raw.split("---", 2)[1])
    assert isinstance(fm.get("has_asset"), list)
    assert fm["has_asset"][0]["locations"][0]["scheme"] == "local"


def test_save_asset_refuses_a_duplicate_title(tmp_vault):
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    first = api.save_asset(content=b"%PDF-1", format="pdf", mime_type="application/pdf", title="Same Ebook")
    assets_before = sorted(ar.assets_dir(loci_root).iterdir())
    result = api.save_asset(content=b"%PDF-2", format="pdf", mime_type="application/pdf", title="same  ebook")
    assert result["duplicate"] is True
    assert result["uid"] == first["uid"]
    assert "save_asset" in result["message"] and "allow_duplicate" in result["message"]
    # Refused before anything touched disk: no second asset, no intent file.
    assert sorted(ar.assets_dir(loci_root).iterdir()) == assets_before
    assert not list(ar.pending_dir(loci_root).glob("*.json"))


def test_save_asset_intent_records_the_path_the_node_takes(tmp_vault, monkeypatch):
    # Under allow_duplicate the title's plain filename is already taken and the
    # node lands on "<slug>-2.md". Recovery decides whether the proxy node was
    # written by checking the intent's vault_path, so it must be that path —
    # not the first node's — or a crash leaves the asset with no node.
    from loci.tools import asset_registry as ar
    import json
    loci_root = tmp_vault.parent
    first = api.save_asset(content=b"%PDF-1", format="pdf", mime_type="application/pdf", title="Same Ebook")
    captured = {}
    real_write_intent = ar.write_intent

    def spy(*args, **kwargs):
        path = real_write_intent(*args, **kwargs)
        captured["intent"] = json.loads(path.read_text(encoding="utf-8"))
        return path

    monkeypatch.setattr(ar, "write_intent", spy)
    second = api.save_asset(
        content=b"%PDF-2", format="pdf", mime_type="application/pdf", title="Same Ebook",
        allow_duplicate=True,
    )
    assert captured["intent"]["vault_path"] == second["vault_path"]
    assert captured["intent"]["vault_path"] != first["vault_path"]


def _stage_same_ebook(tmp_vault):
    from loci.tools.inbox_plan import write_plan, approve_plan
    stage_root = tmp_vault.parent / "loci-inbox"
    stage_root.mkdir()
    (stage_root / "same-ebook.pdf").write_bytes(b"%PDF-2")
    write_plan(stage_root, tmp_vault, [{
        "path": "same-ebook.pdf", "category": "file", "title": "Same Ebook",
        "format": "pdf", "mime_type": "application/pdf", "subtype": "book",
    }])
    approve_plan(stage_root)
    return stage_root


def test_inbox_file_batch_parks_a_title_that_already_exists(tmp_vault):
    # The plan never ran a duplicate check, so approving it is not consent to
    # a second copy. The item is parked (not failed), the staging file kept,
    # and the existing node reported so the skill can ask.
    from loci.tools.inbox_plan import read_plan
    existing = api.save_asset(content=b"%PDF-1", format="pdf", mime_type="application/pdf", title="Same Ebook")
    stage_root = _stage_same_ebook(tmp_vault)

    result = api.execute_inbox_file_batch()

    assert result["processed"] == [] and result["failed"] == []
    assert len(result["duplicates"]) == 1
    dup = result["duplicates"][0]
    assert dup["path"] == "same-ebook.pdf" and dup["title"] == "Same Ebook"
    assert dup["existing_uid"] == existing["uid"]
    assert dup["existing_path"] == existing["vault_path"]
    assert (stage_root / "same-ebook.pdf").exists()
    plan = read_plan(stage_root)
    assert plan["items"][0]["status"] == "duplicate"
    assert plan["items"][0]["result"]["existing_uid"] == existing["uid"]
    assert plan["progress"]["files"] == {"total": 1, "done": 0, "failed": 0, "duplicate": 1, "pending": 0}
    # The plan waits on the user's choice: not done, and a parked item is not
    # re-picked by a second batch.
    assert result["remaining"] == 0
    assert plan["status"] == "in-progress"
    assert api.execute_inbox_file_batch()["duplicates"] == []
    # Skipping it is what closes the plan.
    api.update_inbox_item("same-ebook.pdf", status="skipped")
    assert read_plan(stage_root)["status"] == "done"


def test_inbox_file_batch_does_not_tag_an_asset_with_its_own_subtype(tmp_vault):
    # The subtype already says "book"; a `book` tag on top is what
    # tag-repeats-type warns about, and the ingest path must not create it.
    from loci.tools.frontmatter import split_frontmatter
    import yaml
    _stage_same_ebook(tmp_vault)

    result = api.execute_inbox_file_batch()

    assert [p["title"] for p in result["processed"]] == ["Same Ebook"]
    assert "tag_warnings" not in result["processed"][0]
    from loci.tools.inbox_plan import read_plan
    vault_path = read_plan(tmp_vault.parent / "loci-inbox")["items"][0]["result"]["vault_path"]
    fm = yaml.safe_load(split_frontmatter((tmp_vault / vault_path).read_text())[0])
    assert fm["subtype"] == "book" and not fm.get("tags")
    assert not any(w["code"] == "tag-repeats-type" for w in api.lint_vault()["warnings"])


def test_inbox_file_batch_saves_a_re_queued_duplicate(tmp_vault):
    # The user said "save anyway": update_inbox_item flips the item back to
    # pending with allow_duplicate, and the next batch writes the second copy.
    from loci.tools.inbox_plan import read_plan
    existing = api.save_asset(content=b"%PDF-1", format="pdf", mime_type="application/pdf", title="Same Ebook")
    stage_root = _stage_same_ebook(tmp_vault)
    api.execute_inbox_file_batch()

    api.update_inbox_item("same-ebook.pdf", status="pending", allow_duplicate=True)
    assert read_plan(stage_root)["items"][0]["allow_duplicate"] is True
    result = api.execute_inbox_file_batch()

    assert result["duplicates"] == [] and result["failed"] == []
    assert [p["title"] for p in result["processed"]] == ["Same Ebook"]
    assert result["processed"][0]["uid"] != existing["uid"]
    assert not (stage_root / "same-ebook.pdf").exists()
    assert read_plan(stage_root)["items"][0]["status"] == "done"


def test_save_asset_allow_duplicate_keeps_both(tmp_vault):
    first = api.save_asset(content=b"%PDF-1", format="pdf", mime_type="application/pdf", title="Same Ebook")
    second = api.save_asset(
        content=b"%PDF-2", format="pdf", mime_type="application/pdf", title="Same Ebook",
        allow_duplicate=True,
    )
    assert "duplicate" not in second
    assert second["uid"] != first["uid"]
    assert second["vault_path"] != first["vault_path"]
    assert Path(first["vault_path"]).exists() and Path(second["vault_path"]).exists()
    assert Path(first["asset_path"]).read_bytes() == b"%PDF-1"
    assert Path(second["asset_path"]).read_bytes() == b"%PDF-2"


# ---------------------------------------------------------------------------
# list_items — skipped file paths
# ---------------------------------------------------------------------------

def test_list_items_skips_no_frontmatter(tmp_vault):
    (tmp_vault / "plain.md").write_text("Just plain text\n", encoding="utf-8")
    result = api.list_items()
    all_files = [f for files in result.values() for f in files]
    assert "plain.md" not in all_files


def test_list_items_skips_incomplete_frontmatter(tmp_vault):
    (tmp_vault / "bad-fm.md").write_text("---\ntype: document\n", encoding="utf-8")
    result = api.list_items()
    all_files = [f for files in result.values() for f in files]
    assert "bad-fm.md" not in all_files


def test_list_items_skips_no_type_field(tmp_vault):
    (tmp_vault / "no-type.md").write_text(
        "---\nuid: notype01\ntitle: No Type\n---\n\nbody", encoding="utf-8"
    )
    result = api.list_items()
    all_files = [f for files in result.values() for f in files]
    assert "no-type.md" not in all_files


# ---------------------------------------------------------------------------
# read_meta — FileNotFoundError path
# ---------------------------------------------------------------------------

def test_read_meta_raises_when_no_vault_copy_and_no_reference(tmp_vault, monkeypatch, tmp_path):
    """Missing in the vault now falls back; only a missing reference raises."""
    (tmp_vault / "meta").mkdir(exist_ok=True)
    empty_references = tmp_path / "no-references"
    empty_references.mkdir()
    monkeypatch.setattr(api, "REFERENCES_DIR", empty_references)

    with pytest.raises(FileNotFoundError, match="Meta file not found"):
        api.read_meta("tag-dictionary")


# ---------------------------------------------------------------------------
# fetch_url_metadata
# ---------------------------------------------------------------------------

def test_fetch_url_metadata_og_title():
    from unittest.mock import MagicMock, patch
    mock_resp = MagicMock()
    mock_resp.text = '<html><head><meta property="og:title" content="OG Title"/></head></html>'
    mock_resp.raise_for_status = lambda: None
    with patch("httpx.get", return_value=mock_resp):
        result = api.fetch_url_metadata("https://example.com")
    assert result["title"] == "OG Title"
    assert result["url"] == "https://example.com"


def test_fetch_url_metadata_html_title_fallback():
    from unittest.mock import MagicMock, patch
    mock_resp = MagicMock()
    mock_resp.text = "<html><head><title>HTML Title</title></head></html>"
    mock_resp.raise_for_status = lambda: None
    with patch("httpx.get", return_value=mock_resp):
        result = api.fetch_url_metadata("https://example.com")
    assert result["title"] == "HTML Title"


def test_fetch_url_metadata_og_site_name_and_description():
    from unittest.mock import MagicMock, patch
    mock_resp = MagicMock()
    mock_resp.text = (
        '<html><head>'
        '<meta property="og:title" content="T"/>'
        '<meta property="og:site_name" content="MySite"/>'
        '<meta property="og:description" content="OG Desc"/>'
        '</head></html>'
    )
    mock_resp.raise_for_status = lambda: None
    with patch("httpx.get", return_value=mock_resp):
        result = api.fetch_url_metadata("https://example.com")
    assert result["site_name"] == "MySite"
    assert result["description"] == "OG Desc"


def test_fetch_url_metadata_name_description_fallback():
    from unittest.mock import MagicMock, patch
    mock_resp = MagicMock()
    mock_resp.text = '<html><head><meta name="description" content="Meta Desc"/></head></html>'
    mock_resp.raise_for_status = lambda: None
    with patch("httpx.get", return_value=mock_resp):
        result = api.fetch_url_metadata("https://example.com")
    assert result["description"] == "Meta Desc"


def test_fetch_url_metadata_error_returns_dict():
    from unittest.mock import patch
    with patch("httpx.get", side_effect=Exception("timeout")):
        result = api.fetch_url_metadata("https://example.com")
    assert "error" in result
    assert result["title"] == "https://example.com"


# ---------------------------------------------------------------------------
# read_skill / write_skill
#
# The assembly itself — procedure plus the user's overlay — is covered in
# test_skill_assembly.py. What is held here is the facade's default argument.
# ---------------------------------------------------------------------------

def test_read_skill_defaults_to_loci_save(tmp_vault):
    assert api.read_skill() == api.read_skill("loci-save")


def test_write_skill_defaults_to_loci_save(tmp_vault):
    path = api.write_skill("- rule\n")

    assert Path(path).parts[-2:] == ("skills", "loci-save.md")      # native separators on Windows


def test_find_unregistered_recognises_a_backslash_path_written_on_windows(tmp_vault):
    """Nodes saved on Windows by older versions hold `assets\\x.pdf`; the file is registered."""
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "winp0001"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    (ar.assets_dir(loci_root) / f"{uid}.pdf").write_bytes(b"%PDF")
    has_asset = [{"format": "pdf", "primary": True,
                  "locations": [{"scheme": "local", "path": f"assets\\{uid}.pdf"}]}]
    _write_raw(tmp_vault, f"{uid}-doc.md",
               {"uid": uid, "type": "document", "title": "Windows Path Asset", "has_asset": has_asset})
    assert f"assets/{uid}.pdf" not in api.find_unregistered_assets()


def test_an_absolute_asset_path_is_matched_with_forward_slashes_on_any_os(tmp_vault):
    """relative_to() gives `assets\\x.pdf` on Windows; the registered set holds `assets/x.pdf`."""
    from pathlib import Path, PureWindowsPath
    from unittest.mock import patch
    from loci.tools import asset_registry as ar
    loci_root = tmp_vault.parent
    uid = "absp0002"
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    asset_file = ar.assets_dir(loci_root) / f"{uid}.pdf"
    asset_file.write_bytes(b"%PDF")
    has_asset = [{"format": "pdf", "primary": True, "locations": [{"scheme": "local", "path": str(asset_file)}]}]
    _write_raw(tmp_vault, f"{uid}-doc.md",
               {"uid": uid, "type": "document", "title": "Abs Path Asset Two", "has_asset": has_asset})
    with patch.object(Path, "relative_to", return_value=PureWindowsPath("assets") / f"{uid}.pdf"):
        result = api.find_unregistered_assets()
    assert f"assets/{uid}.pdf" not in result
