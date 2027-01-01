"""
tests/test_server.py
Tests for loci.mcp_server: tool error-wrapping and auth middleware.

Server tool functions are called directly as Python callables. The MCP
@mcp.tool() decorator registers them but preserves the original signature.

Startup side-effects in server.py (check_meta_version, recover_pending) are
wrapped in try/except, so importing the module is safe even without a
configured vault.
"""

import asyncio
import os
import threading
import pytest
from unittest.mock import patch

from loci import mcp_server as server
from loci.mcp_server import (
    generate_uid,
    check_duplicate,
    write_vault,
    list_vault,
    fetch_url_metadata,
    query_neighbors,
    query_related,
    query_path,
    query_recent,
    query_insights,
    find_nodes,
    search_vault,
    resolve_mentions,
    find_unregistered_assets,
    delete_vault,
    patch_vault,
    read_vault,
    read_meta,
    resolve_asset,
    write_meta,
    read_skill,
    write_skill,
    save_asset,
    _make_auth_app,
)


# ---------------------------------------------------------------------------
# Error-wrapping: FileNotFoundError → {"error": ...}
# ---------------------------------------------------------------------------

def test_delete_vault_wraps_file_not_found(tmp_vault):
    with patch("loci.mcp_server.vault.delete", side_effect=FileNotFoundError("not found")):
        result = delete_vault("/some/path.md")
    assert result == {"error": "not found"}


def test_patch_vault_wraps_file_not_found(tmp_vault):
    with patch("loci.mcp_server.vault.patch", side_effect=FileNotFoundError("missing")):
        result = patch_vault("/some/path.md", {"title": "X"})
    assert result == {"error": "missing"}


def test_patch_vault_wraps_value_error(tmp_vault):
    with patch("loci.mcp_server.vault.patch", side_effect=ValueError("bad field")):
        result = patch_vault("/some/path.md", {"bad": "field"})
    assert result == {"error": "bad field"}


def test_resolve_asset_wraps_file_not_found(tmp_vault):
    with patch("loci.mcp_server.vault.resolve_asset", side_effect=FileNotFoundError("no asset")):
        result = resolve_asset("abc12345")
    assert result == {"error": "no asset"}


def test_resolve_asset_wraps_value_error(tmp_vault):
    with patch("loci.mcp_server.vault.resolve_asset", side_effect=ValueError("wrong format")):
        result = resolve_asset("abc12345", format="xyz")
    assert result == {"error": "wrong format"}


def test_save_asset_wraps_any_exception(tmp_vault):
    with patch("loci.mcp_server.vault.save_asset", side_effect=RuntimeError("disk full")):
        result = save_asset(
            content="data", format="html", mime_type="text/html", title="Test"
        )
    assert result == {"error": "disk full"}


# ---------------------------------------------------------------------------
# Error-wrapping: returns error string (not dict)
# ---------------------------------------------------------------------------

def test_read_vault_returns_error_string_on_missing_file(tmp_vault):
    with patch("loci.mcp_server.vault.get", side_effect=FileNotFoundError("no file")):
        result = read_vault("/ghost.md")
    assert isinstance(result, str)
    assert "no file" in result


def test_read_vault_context_wraps_read_errors(tmp_vault):
    with patch("loci.mcp_server.vault.get_context", side_effect=FileNotFoundError("missing node")):
        result = server.read_vault_context("/ghost.md")
    assert result == {"error": "missing node"}


def test_read_vault_chunk_wraps_stale_outline_errors(tmp_vault):
    with patch("loci.mcp_server.vault.get_chunk", side_effect=ValueError("stale outline")):
        result = server.read_vault_chunk("/note.md", "chunk-1", "hash")
    assert result == {"error": "stale outline"}


def test_context_tools_are_registered():
    registered = set(server.mcp._tool_manager._tools)
    assert {"read_vault_context", "read_vault_chunk"} <= registered


def test_context_tools_round_trip_against_a_real_vault(tmp_vault):
    """The wrapper tests above patch the callee away, so only an end-to-end call
    catches a mis-ordered or dropped argument at the call site."""
    node = write_vault(
        type="document", title="Round trip", body="# One\n\n" + ("first. " * 40) + "\n# Two\n\nsecond.\n",
        extra_fields={"status": "draft", "subtype": "note"},
    )

    outline = server.read_vault_context(node["uid"], max_tokens=20)
    assert outline["mode"] == "outline"
    target = next(c for c in outline["chunks"] if c["heading_path"] == ["Two"])

    chunk = server.read_vault_chunk(
        node["uid"], target["id"], outline["outline_hash"], max_tokens=20,
    )
    assert "error" not in chunk
    assert chunk["heading_path"] == ["Two"]
    assert "second." in chunk["content"]

    # A budget the outline was not built with must be refused, not answered.
    mismatched = server.read_vault_chunk(
        node["uid"], target["id"], outline["outline_hash"], max_tokens=500,
    )
    assert "error" in mismatched


def test_read_vault_context_forwards_the_page_offset(tmp_vault):
    """chunk_offset is how a model walks a large note; if the wrapper drops it,
    every page is page one and the walk never ends."""
    node = write_vault(
        type="document", title="Paged through the tool",
        body="".join(f"## S{i}\n\nBody {i}.\n\n" for i in range(60)),
        extra_fields={"status": "draft", "subtype": "note"},
    )

    first = server.read_vault_context(node["uid"], max_tokens=200)
    assert first["next_chunk_offset"] is not None
    second = server.read_vault_context(
        node["uid"], max_tokens=200, chunk_offset=first["next_chunk_offset"],
    )

    assert second["chunk_offset"] == first["next_chunk_offset"]
    assert second["chunks"][0]["id"] != first["chunks"][0]["id"]
    assert "error" in server.read_vault_context(
        node["uid"], max_tokens=200, chunk_offset=first["chunks_total"] + 1,
    )


def test_read_vault_context_forwards_the_commit(tmp_vault, monkeypatch):
    """The historical read is a separate code path; the wrapper has to pass it on."""
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")      # off by default in the suite
    node = write_vault(
        type="document", title="Tool history", body="# Draft\n\nOriginal text.",
        extra_fields={"status": "draft", "subtype": "note"},
    )
    patch_vault(node["uid"], {"status": "active"}, body="# Draft\n\nRewritten text.")
    first_commit = server.history_vault(node["uid"])["commits"][-1]["commit"]

    result = server.read_vault_context(node["uid"], max_tokens=1000, commit=first_commit)

    assert "error" not in result
    assert "Original text." in result["content"]
    assert "Rewritten text." not in result["content"]


def test_read_vault_context_reports_a_bad_token_budget_as_an_error(tmp_vault):
    """ValueError is what get_context raises on its own; the tool must wrap it."""
    assert "error" in server.read_vault_context("missing.md", max_tokens=0)


def test_read_meta_returns_error_string_on_unknown_key(tmp_vault):
    with patch("loci.mcp_server.vault.read_meta", side_effect=ValueError("Unknown meta file")):
        result = read_meta("bad-key")
    assert isinstance(result, str)
    assert "Unknown meta file" in result


def test_write_meta_returns_error_string_on_readonly(tmp_vault):
    with patch("loci.mcp_server.vault.write_meta", side_effect=ValueError("read-only")):
        result = write_meta("type-dictionary", "content")
    assert isinstance(result, str)
    assert "read-only" in result


def test_read_skill_returns_error_string_when_missing(tmp_vault):
    with patch("loci.mcp_server.vault.read_skill", side_effect=FileNotFoundError("no skill")):
        result = read_skill()
    assert isinstance(result, str)
    assert "no skill" in result


def test_write_skill_returns_error_string_when_missing(tmp_vault):
    with patch("loci.mcp_server.vault.write_skill", side_effect=FileNotFoundError("no skill")):
        result = write_skill("content")
    assert isinstance(result, str)
    assert "no skill" in result


def test_write_skill_warns_about_an_unknown_override_knob_but_writes(tmp_vault):
    result = write_skill("---\noverrides: [not_a_knob]\n---\n\n- a rule\n")

    assert "Warning: unknown override knob(s): not_a_knob" in result
    assert "review_before_save" in result
    overlay = tmp_vault / "skills" / "loci-save.md"
    assert "not_a_knob" in overlay.read_text(encoding="utf-8")


def test_write_skill_is_quiet_for_a_known_override_knob(tmp_vault):
    result = write_skill("---\noverrides: [review_before_save]\n---\n\n- a rule\n")

    assert "Warning" not in result


def test_write_skill_warns_about_an_unknown_knob_already_in_the_file_on_append(tmp_vault):
    write_skill("---\noverrides: [not_a_knob]\n---\n\n- a rule\n")
    result = write_skill("- another rule\n", append=True)

    assert "unknown override knob(s): not_a_knob" in result


def test_write_skill_warns_about_a_scalar_overrides_value(tmp_vault):
    result = write_skill("---\noverrides: not_a_knob\n---\n\n- a rule\n")

    assert "`overrides` must be a list of knob names" in result


def test_write_skill_dedups_unknown_knob_warning_on_append(tmp_vault):
    write_skill("---\noverrides: [not_a_knob]\n---\n\n- a rule\n")

    result = write_skill("---\noverrides: [other_knob]\n---\n\n- another\n", append=True)

    assert result.count("unknown override knob(s):") == 1
    assert "not_a_knob" in result and "other_knob" in result


def test_write_skill_warns_about_a_malformed_block_after_a_leading_blank_line(tmp_vault):
    write_skill("- old\n")

    result = write_skill("\n---\noverrides: [unclosed\n---\n\n- new\n", append=True)

    assert "could not be read" in result


def test_write_skill_warns_about_mixed_overrides_block(tmp_vault):
    result = write_skill("---\noverrides: [ask_first]\ntags: [x]\n---\n\n- a rule\n")

    assert "`overrides` must be the only key in its frontmatter block" in result


def test_write_skill_warns_about_malformed_overrides_yaml(tmp_vault):
    result = write_skill("---\noverrides: [unclosed\n---\n\n- a rule\n")

    assert "could not be read (malformed YAML)" in result
    assert (tmp_vault / "skills" / "loci-save.md").exists()


def test_replacing_with_malformed_overrides_warns_and_keeps_it_leading(tmp_vault):
    write_skill("---\noverrides: [review_before_save]\n---\n\n- a rule\n")

    result = write_skill("---\noverrides: not_a_knob\n---\n\n- new rule\n")

    assert "`overrides` must be a list of knob names" in result
    text = (tmp_vault / "skills" / "loci-save.md").read_text(encoding="utf-8")
    assert text.startswith("---\noverrides: not_a_knob\n---")


def test_write_skill_warns_about_malformed_overrides_in_an_appended_block(tmp_vault):
    write_skill("- old rule\n")

    malformed = write_skill("---\noverrides: [unclosed\n---\n\n- new rule\n", append=True)
    assert "could not be read (malformed YAML)" in malformed

    scalar = write_skill("---\noverrides: not_a_knob\n---\n\n- another\n", append=True)
    assert "`overrides` must be a list of knob names" in scalar


# ---------------------------------------------------------------------------
# _make_auth_app
# ---------------------------------------------------------------------------

async def _call_middleware(middleware, scope):
    """Run the middleware and collect all sent messages."""
    messages = []

    async def send(msg):
        messages.append(msg)

    await middleware(scope, None, send)
    return messages


def _run_async(coro):
    """
    Run a coroutine to completion on a dedicated thread.

    Not `asyncio.run()`: Playwright's sync API (tests/e2e/) keeps an
    event loop alive in the main thread for the whole session, and both
    `asyncio.run()` and `loop.run_until_complete()` refuse to start while
    another loop is running there. Running on our own thread makes these tests
    independent of whether the e2e suite is part of the same pytest process.
    """
    box = {}

    def target():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as e:  # re-raised on the calling thread below
            box["error"] = e

    t = threading.Thread(target=target)
    t.start()
    t.join()

    if "error" in box:
        raise box["error"]
    return box["value"]


def test_make_auth_app_no_token_returns_original_app(monkeypatch):
    monkeypatch.delenv("LOCI_TOKEN", raising=False)

    async def dummy(scope, receive, send):
        pass

    wrapped = _make_auth_app(dummy)
    assert wrapped is dummy


def test_make_auth_app_empty_token_returns_original_app(monkeypatch):
    monkeypatch.setenv("LOCI_TOKEN", "")

    async def dummy(scope, receive, send):
        pass

    wrapped = _make_auth_app(dummy)
    assert wrapped is dummy


def test_auth_middleware_allows_valid_bearer_token(monkeypatch):
    monkeypatch.setenv("LOCI_TOKEN", "secret123")

    allowed = []

    async def dummy(scope, receive, send):
        allowed.append(True)

    middleware = _make_auth_app(dummy)

    scope = {
        "type": "http",
        "headers": [(b"authorization", b"Bearer secret123")],
        "query_string": b"",
    }
    _run_async(_call_middleware(middleware, scope))
    assert allowed == [True]


def test_auth_middleware_rejects_missing_token(monkeypatch):
    monkeypatch.setenv("LOCI_TOKEN", "secret123")

    async def dummy(scope, receive, send):
        pass

    middleware = _make_auth_app(dummy)

    scope = {
        "type": "http",
        "headers": [],
        "query_string": b"",
    }
    messages = _run_async(_call_middleware(middleware, scope))
    assert messages[0]["status"] == 401
    assert messages[1]["body"] == b"Unauthorized"


def test_auth_middleware_rejects_wrong_token(monkeypatch):
    monkeypatch.setenv("LOCI_TOKEN", "secret123")

    async def dummy(scope, receive, send):
        pass

    middleware = _make_auth_app(dummy)

    scope = {
        "type": "http",
        "headers": [(b"authorization", b"Bearer wrongtoken")],
        "query_string": b"",
    }
    messages = _run_async(_call_middleware(middleware, scope))
    assert messages[0]["status"] == 401


def test_auth_middleware_allows_token_as_query_param(monkeypatch):
    monkeypatch.setenv("LOCI_TOKEN", "secret123")

    allowed = []

    async def dummy(scope, receive, send):
        allowed.append(True)

    middleware = _make_auth_app(dummy)

    scope = {
        "type": "http",
        "headers": [],
        "query_string": b"token=secret123",
    }
    _run_async(_call_middleware(middleware, scope))
    assert allowed == [True]


def test_auth_middleware_passes_through_non_http_scope(monkeypatch):
    monkeypatch.setenv("LOCI_TOKEN", "secret123")

    passed = []

    async def dummy(scope, receive, send):
        passed.append(scope["type"])

    middleware = _make_auth_app(dummy)

    scope = {"type": "lifespan"}
    _run_async(_call_middleware(middleware, scope))
    assert passed == ["lifespan"]


# ---------------------------------------------------------------------------
# Tool functions — happy-path coverage
# ---------------------------------------------------------------------------

def test_generate_uid_delegates_to_api(tmp_vault):
    with patch("loci.mcp_server.vault.generate_uid", return_value="abc12345"):
        result = generate_uid()
    assert result == "abc12345"


def test_check_duplicate_returns_no_duplicate(tmp_vault):
    with patch("loci.mcp_server.vault.check_duplicate", return_value={"duplicate": False}):
        result = check_duplicate("document", "Some Title")
    assert result == {"duplicate": False}


def test_write_vault_returns_uid(tmp_vault):
    payload = {"uid": "abc12345", "path": "/p/doc.md", "type": "document", "title": "T"}
    with patch("loci.mcp_server.vault.save", return_value=payload):
        result = write_vault("document", "T", "body")
    assert result["uid"] == "abc12345"


def test_write_vault_refuses_duplicates_by_default(tmp_vault):
    url = "https://example.com/same"
    first = write_vault("bookmark", "First Bookmark", "body", extra_fields={"source_url": url, "site_name": "ex"})
    second = write_vault("bookmark", "Second Bookmark", "body", extra_fields={"source_url": url, "site_name": "ex"})
    assert second["duplicate"] is True
    assert second["uid"] == first["uid"]


def test_write_vault_passes_allow_duplicate_through(tmp_vault):
    with patch("loci.mcp_server.vault.save", return_value={}) as save:
        write_vault("document", "T", "body", allow_duplicate=True)
    assert save.call_args.kwargs["allow_duplicate"] is True


def test_save_asset_passes_allow_duplicate_through(tmp_vault):
    with patch("loci.mcp_server.vault.save_asset", return_value={}) as save:
        save_asset(format="txt", mime_type="text/plain", title="T", content="x", allow_duplicate=True)
    assert save.call_args.kwargs["allow_duplicate"] is True


def test_patch_vault_accepts_uid_as_path(tmp_vault):
    """No search_vault round-trip needed: the UID resolves on its own."""
    written = write_vault("document", "Patch By UID", "body", extra_fields={"status": "draft", "subtype": "note"})
    result = patch_vault(written["uid"], {"status": "done"})
    assert result["uid"] == written["uid"]
    assert "error" not in result
    assert "status: done" in read_vault(written["uid"])


def test_patch_vault_unknown_uid_returns_error(tmp_vault):
    result = patch_vault("deadbeef", {"status": "done"})
    assert "deadbeef" in result["error"]


def test_delete_vault_directory_returns_error(tmp_vault):
    """A directory must come back as an error dict, not an uncaught IsADirectoryError."""
    (tmp_vault / "adir").mkdir(exist_ok=True)
    result = delete_vault("adir")
    assert "not a file" in result["error"]
    assert (tmp_vault / "adir").is_dir()


def test_list_vault_includes_startup_notice_once(tmp_vault, monkeypatch):
    monkeypatch.setattr(server, "_startup_notice", "meta updated to v3")
    monkeypatch.setattr(server, "_first_ready_work_done", True)
    with patch("loci.mcp_server.vault.list_items", return_value={}):
        result = list_vault()
    assert "meta updated to v3" in result["_notice"]
    assert server._startup_notice is None  # cleared after first show


def test_tool_call_survives_meta_setup_failure(tmp_vault, monkeypatch):
    """Seeding writes to the vault. A read-only mount, or one owned by another
    uid, must leave the tool working off the reference copies — not failing."""
    monkeypatch.setattr(server, "_startup_notice", None)
    monkeypatch.setattr(server, "_first_ready_work_done", True)

    def boom():
        raise PermissionError("Read-only file system: '/knowledge-vault/meta'")

    monkeypatch.setattr(server, "ensure_ready", boom)
    with patch("loci.mcp_server.vault.list_items", return_value={"notes": []}):
        result = list_vault()

    assert result["notes"] == []          # the tool still answered
    assert "Read-only file system" in result["_notice"]


def test_fetch_url_metadata_returns_dict(tmp_vault):
    expected = {"url": "https://example.com", "title": "Example", "site_name": None, "description": None}
    with patch("loci.mcp_server.vault.fetch_url_metadata", return_value=expected):
        result = fetch_url_metadata("https://example.com")
    assert result["title"] == "Example"


def test_query_neighbors_returns_list(tmp_vault):
    neighbors = [{"uid": "n002", "title": "Beta", "type": "task", "rel_type": "relates-to", "direction": "out"}]
    with patch("loci.mcp_server.graph.get"), \
         patch("loci.mcp_server.graph.neighbors", return_value=neighbors):
        result = query_neighbors("n001")
    assert len(result) == 1
    assert result[0]["uid"] == "n002"


def test_query_related_returns_list(tmp_vault):
    related = [{"uid": "n002", "title": "Beta", "type": "task", "distance": 1, "summary": ""}]
    with patch("loci.mcp_server.graph.get"), \
         patch("loci.mcp_server.graph.related", return_value=related):
        result = query_related("n001")
    assert result[0]["distance"] == 1


def test_query_path_returns_path(tmp_vault):
    nodes = [
        {"uid": "n001", "title": "Alpha", "type": "document"},
        {"uid": "n002", "title": "Beta",  "type": "task"},
    ]
    with patch("loci.mcp_server.graph.get"), \
         patch("loci.mcp_server.graph.path", return_value=nodes):
        result = query_path("n001", "n002")
    assert len(result) == 2
    assert result[-1]["uid"] == "n002"


def test_find_nodes_returns_matching_list(tmp_vault):
    found = [{"uid": "n001", "title": "Alpha", "type": "task", "path": "/p", "status": "open", "due_date": "", "language": ""}]
    with patch("loci.mcp_server.graph.get"), \
         patch("loci.mcp_server.graph.find", return_value=found):
        result = find_nodes(type="task")
    assert result[0]["type"] == "task"


def test_search_vault_returns_results(tmp_vault):
    hits = [{"uid": "n001", "title": "Alpha", "type": "document", "path": "/p", "summary": ""}]
    with patch("loci.mcp_server.graph.get"), \
         patch("loci.mcp_server.graph.search", return_value=hits):
        result = search_vault("alpha")
    assert result[0]["uid"] == "n001"


def test_resolve_mentions_resolves_against_the_vault(tmp_vault):
    # The fixture vault has an entity "Jane Smith"; the tool builds the graph
    # itself, so no patching — this is the round trip the save skill relies on.
    result = resolve_mentions(["jane smith", "Nobody In Particular"])
    assert [(h["title"], h["type"], h["via"]) for h in result["found"]] == [
        ("Jane Smith", "entity", "title")
    ]
    assert result["missing"] == ["Nobody In Particular"]


def test_resolve_mentions_passes_types_through(tmp_vault):
    with patch("loci.mcp_server.graph.get"), \
         patch("loci.mcp_server.graph.resolve_mentions", return_value={"found": [], "missing": ["x"]}) as rm:
        resolve_mentions(["x"], types=["entity"])
    rm.assert_called_once_with(["x"], types=["entity"])


def test_query_recent_returns_list(tmp_vault):
    nodes = [{"uid": "r001", "title": "Fresh", "type": "task", "path": "/p", "updated_at": "2026-04-20T00:00:00Z", "status": "todo", "subtype": "feature"}]
    with patch("loci.mcp_server.graph.get") as mock_get, \
         patch("loci.mcp_server.graph.recent", return_value=nodes):
        result = query_recent(days=30)
    mock_get.assert_called_once()
    assert result[0]["uid"] == "r001"
    assert result[0]["updated_at"] == "2026-04-20T00:00:00Z"


def test_query_insights_returns_list(tmp_vault):
    nodes = [{"uid": "i001", "title": "Bridge", "type": "document", "domains": ["technology-engineering"],
              "connects_to_domains": ["personal-development"], "degree": 3}]
    with patch("loci.mcp_server.graph.get") as mock_get, \
         patch("loci.mcp_server.graph.insights", return_value=nodes):
        result = query_insights()
    mock_get.assert_called_once()
    assert result[0]["uid"] == "i001"
    assert "personal-development" in result[0]["connects_to_domains"]


def test_find_unregistered_assets_returns_list(tmp_vault):
    with patch("loci.mcp_server.vault.find_unregistered_assets", return_value=["assets/orphan.pdf"]):
        result = find_unregistered_assets()
    assert "assets/orphan.pdf" in result
