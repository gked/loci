"""
Tests for the daily-summary plumbing (PR 5).

This module grows with the PR: the session-end hook's queue here; the
`daily_summary` tool and the `loci-daily` skill arrive in the commits that add
them.
"""

import io
import json
from pathlib import Path

import pytest

from loci.tools import session_queue


def _stdin_text(payload: str):
    """A stdio stand-in whose `.buffer` is byte-backed, like real process stdin.

    `run_hook` reads `sys.stdin.buffer.read()` so a non-ASCII path survives
    Windows' locale-encoded default; `io.StringIO` has no `.buffer`, so these
    tests give stdin the same shape the OS does."""
    return io.TextIOWrapper(io.BytesIO(payload.encode("utf-8")), encoding="utf-8")


# ---------------------------------------------------------------------------
# session_queue — the hook's queue
# ---------------------------------------------------------------------------

def test_read_is_tolerant_of_a_missing_queue():
    """Nothing recorded yet means an empty list, not an error."""
    assert not session_queue.queue_path().exists()
    assert session_queue.read() == []


def test_record_appends_one_line_and_read_returns_the_paths():
    """Each record is one JSON line; read returns the paths in order."""
    session_queue.record("/tmp/chat-a.jsonl")
    session_queue.record("/tmp/chat-b.jsonl")

    assert session_queue.read() == ["/tmp/chat-a.jsonl", "/tmp/chat-b.jsonl"]

    lines = session_queue.queue_path().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["path"] == "/tmp/chat-a.jsonl"
    assert "recorded_at" in first


def test_record_creates_a_missing_config_directory(tmp_path, monkeypatch):
    """The hook may run before config.yml exists; record makes its own dir."""
    queue_dir = tmp_path / "deep" / "nested"
    monkeypatch.setenv("LOCI_CONFIG", str(queue_dir / "config.yml"))

    session_queue.record("/tmp/chat.jsonl")

    assert (queue_dir / "session-queue.jsonl").is_file()
    assert session_queue.read() == ["/tmp/chat.jsonl"]


def test_read_skips_a_damaged_line(tmp_path):
    """One malformed line must not hide the entries after it."""
    queue = session_queue.queue_path()
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(
        "not json\n"
        + json.dumps({"path": "/tmp/ok.jsonl", "recorded_at": "2026-01-07T00:00:00+00:00"}) + "\n",
        encoding="utf-8",
    )
    assert session_queue.read() == ["/tmp/ok.jsonl"]


def test_read_deduplicates_paths_preserving_order(tmp_path):
    """A path recorded twice is returned once, at its first occurrence."""
    queue = session_queue.queue_path()
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(
        json.dumps({"path": "/tmp/a.jsonl"}) + "\n"
        + json.dumps({"path": "/tmp/b.jsonl"}) + "\n"
        + json.dumps({"path": "/tmp/a.jsonl"}) + "\n"
        + json.dumps({"path": "/tmp/c.jsonl"}) + "\n",
        encoding="utf-8",
    )
    assert session_queue.read() == ["/tmp/a.jsonl", "/tmp/b.jsonl", "/tmp/c.jsonl"]


def test_clear_removes_only_the_given_paths():
    """clear(paths) removes the named entries and leaves the rest queued."""
    session_queue.record("/tmp/chat-a.jsonl")
    session_queue.record("/tmp/chat-b.jsonl")
    session_queue.record("/tmp/chat-c.jsonl")

    assert session_queue.clear(["/tmp/chat-a.jsonl", "/tmp/chat-c.jsonl"]) == 2
    assert session_queue.read() == ["/tmp/chat-b.jsonl"]

    # Paths that are not queued report zero and change nothing.
    assert session_queue.clear(["/tmp/nope.jsonl"]) == 0
    assert session_queue.read() == ["/tmp/chat-b.jsonl"]


def test_clear_preserves_a_path_recorded_between_read_and_clear():
    """A transcript recorded after read() but before clear() is not lost."""
    session_queue.record("/tmp/chat-a.jsonl")
    session_queue.record("/tmp/chat-b.jsonl")
    queued = session_queue.read()

    # A session ends while the daily run is mid-flight.
    session_queue.record("/tmp/chat-c.jsonl")

    session_queue.clear(queued)
    assert session_queue.read() == ["/tmp/chat-c.jsonl"]


def test_clear_with_as_of_keeps_a_path_re_recorded_after_read():
    """A transcript recorded again after the read (recorded_at > as_of) survives
    the clear and stays queued for the next run, even though its path is in the
    cleared list."""
    queue = session_queue.queue_path()
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(
        json.dumps({"path": "/tmp/chat.jsonl", "recorded_at": "2026-01-07T12:00:00+00:00"}) + "\n"
        + json.dumps({"path": "/tmp/chat.jsonl", "recorded_at": "2026-01-07T12:05:00+00:00"}) + "\n",
        encoding="utf-8",
    )

    # daily_summary read at 12:03; the 12:05 re-record is after it.
    assert session_queue.clear(["/tmp/chat.jsonl"], as_of="2026-01-07T12:03:00+00:00") == 1
    assert session_queue.read() == ["/tmp/chat.jsonl"]

    # Without as_of, clear removes by path only — the surviving line goes too.
    assert session_queue.clear(["/tmp/chat.jsonl"]) == 1
    assert session_queue.read() == []


def test_clear_with_as_of_keeps_an_entry_with_no_recorded_at():
    """With as_of given, an entry whose recorded_at is missing is kept: without
    a time there is no way to tell whether it was recorded before the read."""
    queue = session_queue.queue_path()
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(
        json.dumps({"path": "/tmp/chat.jsonl"}) + "\n",
        encoding="utf-8",
    )
    assert session_queue.clear(["/tmp/chat.jsonl"], as_of="2026-01-07T12:03:00+00:00") == 0
    assert session_queue.read() == ["/tmp/chat.jsonl"]


def test_clear_writes_atomically_via_os_replace(monkeypatch):
    """clear() rewrites the queue through a temp file + os.replace, so a crash
    mid-write truncates the temp file, never the queue itself."""
    from loci.tools import fs_retry

    session_queue.record("/tmp/chat-a.jsonl")
    session_queue.record("/tmp/chat-b.jsonl")

    replaced = []
    real_replace = fs_retry.replace

    def spy(src, dst):
        replaced.append((str(src), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(fs_retry, "replace", spy)

    assert session_queue.clear(["/tmp/chat-a.jsonl"]) == 1
    assert session_queue.read() == ["/tmp/chat-b.jsonl"]

    assert replaced, "clear() must write through os.replace"
    src, dst = replaced[-1]
    assert dst == str(session_queue.queue_path())
    assert src != dst
    assert src.endswith(".tmp")


def test_record_waits_for_the_queue_lock():
    """record and clear share one lock: a record blocks while the lock is held,
    so a clear rewriting the queue cannot throw a concurrent record away."""
    import threading

    from filelock import FileLock

    session_queue.record("/tmp/seed.jsonl")

    lock = FileLock(str(session_queue.lock_path()), preserve_lock_file=True)
    lock.acquire()
    try:
        t = threading.Thread(target=session_queue.record, args=("/tmp/blocked.jsonl",))
        t.start()
        t.join(timeout=1.0)
        assert t.is_alive(), "record() must block while the queue lock is held"
        assert "/tmp/blocked.jsonl" not in session_queue.read()
    finally:
        lock.release()
    t.join()
    assert "/tmp/blocked.jsonl" in session_queue.read()


def test_note_for_and_record_note_round_trip():
    """record_note maps a transcript to a note; note_for reads the latest back."""
    assert session_queue.note_for("/tmp/chat.jsonl") is None
    session_queue.record_note("/tmp/chat.jsonl", "abcd0001")
    assert session_queue.note_for("/tmp/chat.jsonl") == "abcd0001"
    assert session_queue.note_for("/tmp/other.jsonl") is None

    # A re-record keeps the latest mapping, so a retried run reuses its note.
    session_queue.record_note("/tmp/chat.jsonl", "abcd0002")
    assert session_queue.note_for("/tmp/chat.jsonl") == "abcd0002"


def test_read_notes_returns_the_latest_mapping_per_path():
    session_queue.record_note("/tmp/a.jsonl", "uid-a1")
    session_queue.record_note("/tmp/b.jsonl", "uid-b1")
    session_queue.record_note("/tmp/a.jsonl", "uid-a2")
    assert session_queue.read_notes() == {"/tmp/a.jsonl": "uid-a2", "/tmp/b.jsonl": "uid-b1"}


def test_repoint_notes_repoints_and_drops_entries():
    """repoint_notes rewrites the map: a uid in the map is re-pointed, one mapped
    to None is dropped, and every other line is left untouched."""
    session_queue.record_note("/tmp/a.jsonl", "uid-a")
    session_queue.record_note("/tmp/b.jsonl", "uid-b")
    session_queue.record_note("/tmp/c.jsonl", "uid-c")

    session_queue.repoint_notes({"uid-a": "uid-z", "uid-b": None})

    assert session_queue.read_notes() == {"/tmp/a.jsonl": "uid-z", "/tmp/c.jsonl": "uid-c"}
    assert session_queue.note_for("/tmp/b.jsonl") is None


def test_run_hook_session_end_records_and_bad_usage_returns_2(tmp_path, monkeypatch):
    """The `loci hook session-end <path>` handler, and its usage gate."""
    import sys

    transcript = tmp_path / "chat.jsonl"
    assert session_queue.run_hook(["session-end", str(transcript)]) == 0
    assert session_queue.read() == [str(transcript)]

    # No positional and no JSON on stdin → a clear error, not a silent no-op.
    monkeypatch.setattr(sys, "stdin", _stdin_text(""))
    assert session_queue.run_hook(["session-end"]) == 2
    assert session_queue.run_hook(["stop"]) == 2             # unknown event
    assert session_queue.read() == [str(transcript)]         # nothing extra recorded


def test_run_hook_reads_transcript_path_from_stdin_json(monkeypatch):
    """Claude Code sends the transcript path as JSON on stdin, not a positional."""
    import sys

    body = json.dumps(
        {
            "session_id": "abc123",
            "transcript_path": "/tmp/from-stdin.jsonl",
            "cwd": "/Users/gked/projects/loci",
            "hook_event_name": "SessionEnd",
        }
    )
    monkeypatch.setattr(sys, "stdin", _stdin_text(body))
    assert session_queue.run_hook(["session-end"]) == 0
    assert session_queue.read() == ["/tmp/from-stdin.jsonl"]


def test_run_hook_reads_non_ascii_path_from_stdin(monkeypatch):
    """A non-ASCII transcript path on stdin must survive byte-exact, the way
    Windows' locale-encoded sys.stdin.read() would garble it."""
    import sys

    path = "/tmp/чат-сессия.jsonl"
    body = json.dumps({"session_id": "abc123", "transcript_path": path})
    monkeypatch.setattr(sys, "stdin", _stdin_text(body))
    assert session_queue.run_hook(["session-end"]) == 0
    assert session_queue.read() == [path]


def test_run_hook_stdin_json_without_transcript_path_errors(monkeypatch):
    """A JSON body with no transcript_path is a clear error, not a silent no-op."""
    import sys

    monkeypatch.setattr(sys, "stdin", _stdin_text(json.dumps({"session_id": "abc123"})))
    assert session_queue.run_hook(["session-end"]) == 2
    assert session_queue.read() == []


# ---------------------------------------------------------------------------
# the `loci` CLI dispatch — the hook must not pay the FastAPI import
# ---------------------------------------------------------------------------

def test_importing_cli_does_not_import_fastapi():
    """The session-end hook has 1.5 seconds; the CLI and the hook's real import
    chain must not drag in FastAPI, uvicorn or the HTTP server.

    Run in a fresh interpreter: this test process has already imported
    loci.http_server (and FastAPI with it) through the rest of the suite, so an
    in-process `sys.modules` check would always fail.
    """
    import subprocess
    import sys

    code = (
        "import sys\n"
        "import loci.cli\n"
        "import loci.tools.session_queue\n"
        "import loci.tools.vault_init\n"
        "import loci.skill_assembly\n"
        "assert 'fastapi' not in sys.modules, 'fastapi imported by the hook chain'\n"
        "assert 'uvicorn' not in sys.modules, 'uvicorn imported by the hook chain'\n"
        "assert 'loci.http_server' not in sys.modules, 'loci.http_server imported by the hook chain'\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_cli_split_command_recognises_the_hook():
    from loci.cli import split_command

    assert split_command(["hook", "session-end", "/tmp/x.jsonl"]) == ("hook", ["session-end", "/tmp/x.jsonl"])


def test_cli_main_dispatches_the_hook_session_end(monkeypatch, tmp_path):
    """`loci hook session-end <path>` records one line and exits 0."""
    import sys

    from loci import cli

    transcript = tmp_path / "chat.jsonl"
    monkeypatch.setattr(sys, "argv", ["loci", "hook", "session-end", str(transcript)])
    with pytest.raises(SystemExit) as exit_:
        cli.main()
    assert exit_.value.code == 0
    assert session_queue.read() == [str(transcript)]


# ---------------------------------------------------------------------------
# daily_summary
# ---------------------------------------------------------------------------

def _note(uid, title, review_items):
    """A minimal note frontmatter string with a needs_user_review list."""
    import yaml

    items = yaml.safe_dump(review_items, default_flow_style=False, sort_keys=False)
    return (
        "---\n"
        f"uid: {uid}\n"
        "type: task\n"
        "subtype: chore\n"
        f"title: {title}\n"
        "author: self\n"
        "state: active\n"
        "status: todo\n"
        "created_at: '2026-01-07T00:00:00Z'\n"
        "updated_at: '2026-01-07T00:00:00Z'\n"
        "tags: []\n"
        "needs_user_review:\n"
        + items
        + "---\n\n"
        f"# {title}\n"
    )


def _doc_note(uid, title, relations, review_items):
    """A minimal document note with relation edges and a needs_user_review list."""
    import yaml

    rel = yaml.safe_dump(relations, default_flow_style=False, sort_keys=False)
    items = yaml.safe_dump(review_items, default_flow_style=False, sort_keys=False)
    return (
        "---\n"
        f"uid: {uid}\n"
        "type: document\n"
        "subtype: note\n"
        f"title: {title}\n"
        "author: self\n"
        "state: active\n"
        "status: evergreen\n"
        "created_at: '2026-01-07T00:00:00Z'\n"
        "updated_at: '2026-01-07T00:00:00Z'\n"
        "tags: []\n"
        "relations:\n" + rel
        + "needs_user_review:\n" + items
        + "---\n\n"
        f"# {title}\n"
    )


def _entity_node(uid, title, subtype="person"):
    """A minimal entity node, as save() would write it."""
    return (
        "---\n"
        f"uid: '{uid}'\n"
        "type: entity\n"
        f"title: {title}\n"
        "author: self\n"
        "state: active\n"
        "created_at: '2026-01-07T00:00:00Z'\n"
        "updated_at: '2026-01-07T00:00:00Z'\n"
        "archived_at: null\n"
        f"subtype: {subtype}\n"
        "tags: []\n"
        "domains: []\n"
        "summary: null\n"
        "relations: []\n"
        "references: []\n"
        "---\n\n"
        f"# {title}\n"
    )


def _project_node(uid, title):
    """A minimal project node, as save() would write it."""
    return (
        "---\n"
        f"uid: '{uid}'\n"
        "type: project\n"
        f"title: {title}\n"
        "author: self\n"
        "state: active\n"
        "status: active\n"
        "created_at: '2026-01-07T00:00:00Z'\n"
        "updated_at: '2026-01-07T00:00:00Z'\n"
        "archived_at: null\n"
        "tags: []\n"
        "domains: []\n"
        "summary: null\n"
        "relations: []\n"
        "references: []\n"
        "---\n\n"
        f"# {title}\n"
    )


def test_daily_summary_returns_queue_edits_and_review_list(tmp_vault):
    from loci import api as vault_api

    session_queue.record("/tmp/chat-session.jsonl")

    # A note with a stored edit — the web app stored it for the daily run.
    (tmp_vault / "task-stored-edit.md").write_text(
        _note(
            "ed1f0001",
            "Stored edit task",
            [{"item": "task", "reason": "maybe", "added": "2026-01-07", "edit": "move it to Monday"}],
        ),
        encoding="utf-8",
    )
    # A note with a plain pending item (no edit) — shows up only in the review list.
    (tmp_vault / "task-plain-review.md").write_text(
        _note(
            "e51d0a01",
            "Plain review task",
            [{"item": "task", "reason": "is this a task?", "added": "2026-01-07"}],
        ),
        encoding="utf-8",
    )

    result = vault_api.daily_summary()

    # (a) the queued transcript paths
    assert result["queued_transcripts"] == ["/tmp/chat-session.jsonl"]

    # (a2) no successful run recorded yet
    assert result["last_success"] is None

    # (b) the notes carrying a stored edit, each with its uid + item
    edits = result["stored_edits"]
    assert [e["uid"] for e in edits] == ["ed1f0001"]
    assert edits[0]["item"]["item"] == "task"
    assert edits[0]["item"]["edit"] == "move it to Monday"
    assert edits[0]["path"].endswith("task-stored-edit.md")

    # (c) the review list — both pending items are in it (stored edit included,
    #     because its item is still unresolved)
    review = result["review_list"]
    note_uids = {n["uid"] for e in review["entries"] for n in e["notes"]}
    assert {"ed1f0001", "e51d0a01"} <= note_uids
    assert review["total"] >= 2


def test_daily_summary_is_read_only(tmp_vault):
    """Calling daily_summary writes nothing to the vault."""
    from loci import api as vault_api

    before = sorted(p.name for p in tmp_vault.rglob("*.md"))
    vault_api.daily_summary()
    after = sorted(p.name for p in tmp_vault.rglob("*.md"))
    assert before == after


def test_last_success_round_trips():
    """record_success stores the timestamp; last_success reads it back."""
    assert session_queue.last_success() is None
    session_queue.record_success("2026-12-25T13:00:00+00:00")
    assert session_queue.last_success() == "2026-12-25T13:00:00+00:00"


def test_record_daily_run_defaults_to_now_and_appears_in_daily_summary(tmp_vault):
    """The tool records a timestamp, and daily_summary reports it back."""
    from loci import api as vault_api
    from loci import mcp_server

    assert vault_api.daily_summary()["last_success"] is None
    recorded = mcp_server.record_daily_run()
    assert recorded["last_success"]
    assert vault_api.daily_summary()["last_success"] == recorded["last_success"]


def test_record_daily_run_stores_an_explicit_timestamp():
    from loci import mcp_server

    done = mcp_server.record_daily_run("2026-12-24T09:00:00+00:00")
    assert done == {"last_success": "2026-12-24T09:00:00+00:00"}


def test_clear_session_queue_clears_only_the_given_paths():
    """The tool clears only the given paths, with no confirmation gate: the
    queue is local scratch, and the caller has already handled each path."""
    from loci import mcp_server

    session_queue.record("/tmp/chat-a.jsonl")
    session_queue.record("/tmp/chat-b.jsonl")
    done = mcp_server.clear_session_queue(["/tmp/chat-a.jsonl"])
    assert done == {"cleared": 1}
    assert session_queue.read() == ["/tmp/chat-b.jsonl"]


def test_daily_summary_returns_read_at_and_transcript_notes(tmp_vault):
    """daily_summary reports the queue's read timestamp and the transcript→note
    map, so the run can pass as_of back to clear and reuse existing notes."""
    from loci import api as vault_api

    session_queue.record("/tmp/chat-session.jsonl")
    session_queue.record_note("/tmp/chat-session.jsonl", "abcd0001")

    result = vault_api.daily_summary()

    assert result["queued_transcripts"] == ["/tmp/chat-session.jsonl"]
    assert result["transcript_notes"] == {"/tmp/chat-session.jsonl": "abcd0001"}
    assert "read_at" in result


def test_record_transcript_note_tool_appends_a_mapping():
    """The MCP tool appends a path→uid mapping to the local notes file."""
    from loci import mcp_server

    done = mcp_server.record_transcript_note("/tmp/chat.jsonl", "abcd0001")
    assert done == {"path": "/tmp/chat.jsonl", "uid": "abcd0001"}
    assert session_queue.note_for("/tmp/chat.jsonl") == "abcd0001"


# ---------------------------------------------------------------------------
# apply_stored_edits
# ---------------------------------------------------------------------------

def test_apply_stored_edits_creates_one_entity_and_relinks_all_notes(tmp_vault):
    """A relation "Someone else" edit creates ONE entity and re-points every
    note, never leaving the old target uid edge behind."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "wrong-person.md").write_text(_entity_node("11110000", "Wrong Person"), encoding="utf-8")
    edit = {"entity": "John Doe"}
    for uid in ("aaaa0001", "aaaa0002"):
        (tmp_vault / f"note-{uid}.md").write_text(
            _doc_note(
                uid,
                f"Note {uid}",
                [{"uid": "11110000", "type": "relates-to"}],
                [{"item": "relation", "uid": "11110000", "reason": "who?", "added": "2026-01-07", "edit": edit}],
            ),
            encoding="utf-8",
        )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 2
    assert result["unapplied"] == []

    # Exactly one John Doe entity exists, and it is a person.
    johns = [
        fm for p in tmp_vault.glob("*.md")
        if (fm := (load_frontmatter(p.read_text(encoding="utf-8"))[0] or {})) and fm.get("title") == "John Doe"
    ]
    assert len(johns) == 1
    assert johns[0]["type"] == "entity"
    assert johns[0]["subtype"] == "person"
    entity_uid = johns[0]["uid"]

    # Each note links to John Doe and no longer to the old target; items resolved.
    for uid in ("aaaa0001", "aaaa0002"):
        fm, _ = load_frontmatter((tmp_vault / f"note-{uid}.md").read_text(encoding="utf-8"))
        rel_uids = [r["uid"] for r in (fm.get("relations") or [])]
        assert entity_uid in rel_uids
        assert "11110000" not in rel_uids
        assert not fm.get("needs_user_review")


def test_apply_stored_edits_reuses_an_existing_entity(tmp_vault):
    """An entity that already exists is reused, not duplicated."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "jane-doe.md").write_text(_entity_node("22220000", "Jane Doe"), encoding="utf-8")
    (tmp_vault / "wrong-person.md").write_text(_entity_node("11110000", "Wrong Person"), encoding="utf-8")
    (tmp_vault / "note-bbbb0001.md").write_text(
        _doc_note(
            "bbbb0001", "Note",
            [{"uid": "11110000", "type": "relates-to"}],
            [{"item": "relation", "uid": "11110000", "reason": "who?", "added": "2026-01-07", "edit": {"entity": "Jane Doe"}}],
        ),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 1
    assert result["unapplied"] == []

    # Still exactly one Jane Doe, the existing node.
    janes = [
        fm for p in tmp_vault.glob("*.md")
        if (fm := (load_frontmatter(p.read_text(encoding="utf-8"))[0] or {})) and fm.get("title") == "Jane Doe"
    ]
    assert len(janes) == 1
    assert janes[0]["uid"] == "22220000"

    fm, _ = load_frontmatter((tmp_vault / "note-bbbb0001.md").read_text(encoding="utf-8"))
    assert [r["uid"] for r in fm["relations"]] == ["22220000"]
    assert not fm.get("needs_user_review")


def test_apply_stored_edits_patches_type_and_resolves(tmp_vault):
    """A node "Change type" edit patches the note's type and resolves the item."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "type-edit-note.md").write_text(
        _note("cccc0001", "Type edit note",
              [{"item": "node", "reason": "is this a task?", "added": "2026-01-07", "edit": {"type": "document"}}]),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 1
    assert result["unapplied"] == []
    fm, _ = load_frontmatter((tmp_vault / "type-edit-note.md").read_text(encoding="utf-8"))
    assert fm["type"] == "document"
    assert not fm.get("needs_user_review")


def test_apply_stored_edits_returns_raw_text_unapplied(tmp_vault):
    """A task "Edit" (plain string) is returned unapplied, and left unresolved."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "raw-edit-note.md").write_text(
        _note("dddd0001", "Raw edit note",
              [{"item": "task", "reason": "maybe", "added": "2026-01-07", "edit": "move it to Monday"}]),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 0
    assert len(result["unapplied"]) == 1
    entry = result["unapplied"][0]
    assert entry["uid"] == "dddd0001"
    assert entry["edit"] == "move it to Monday"
    assert entry["item"]["item"] == "task"
    assert entry["reason"]  # the agent reads why, and this entry is the prose path

    # The stored item is still there for the agent to apply as a prose edit.
    fm, _ = load_frontmatter((tmp_vault / "raw-edit-note.md").read_text(encoding="utf-8"))
    assert fm["needs_user_review"][0]["edit"] == "move it to Monday"


def test_apply_stored_edits_unknown_type_is_unapplied(tmp_vault):
    """A "Change type" to a type the registry does not know is not written: the
    note keeps its type and the review item (with its edit) stays."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "type-edit-note.md").write_text(
        _note("cccc0001", "Type edit note",
              [{"item": "node", "reason": "is this a task?", "added": "2026-01-07", "edit": {"type": "not-a-type"}}]),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 0
    assert len(result["unapplied"]) == 1
    assert result["unapplied"][0]["uid"] == "cccc0001"
    assert result["unapplied"][0]["edit"] == {"type": "not-a-type"}
    assert result["unapplied"][0]["reason"]  # a type edit that cannot apply says why

    fm, _ = load_frontmatter((tmp_vault / "type-edit-note.md").read_text(encoding="utf-8"))
    assert fm["type"] == "task"
    assert fm["needs_user_review"][0]["edit"] == {"type": "not-a-type"}


def test_apply_stored_edits_type_change_drops_an_invalid_subtype(tmp_vault):
    """task → project clears the now-invalid `subtype: chore` (project has no
    subtype) and fills project's required `status`."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "type-edit-note.md").write_text(
        _note("cccc0001", "Type edit note",
              [{"item": "node", "reason": "is this a task?", "added": "2026-01-07", "edit": {"type": "project"}}]),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 1
    assert result["unapplied"] == []
    fm, _ = load_frontmatter((tmp_vault / "type-edit-note.md").read_text(encoding="utf-8"))
    assert fm["type"] == "project"
    assert "subtype" not in fm
    assert fm["status"] in ("active", "paused", "completed", "abandoned")
    assert not fm.get("needs_user_review")


def test_apply_stored_edits_ask_first_target_is_unapplied(tmp_vault):
    """A relation whose target is an ask-first type (project) is not created and
    not linked as a person: the entry is returned unapplied, with no new node."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "a-project.md").write_text(_project_node("33330000", "Some Project"), encoding="utf-8")
    (tmp_vault / "note-aaaa0001.md").write_text(
        _doc_note(
            "aaaa0001", "Note",
            [{"uid": "33330000", "type": "relates-to"}],
            [{"item": "relation", "uid": "33330000", "reason": "which project?", "added": "2026-01-07", "edit": {"entity": "New Project"}}],
        ),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 0
    assert len(result["unapplied"]) == 1
    assert result["unapplied"][0]["edit"] == {"entity": "New Project"}
    assert result["unapplied"][0]["reason"]  # an ask-first target says why it was not created

    titles = {
        fm.get("title")
        for p in tmp_vault.glob("*.md")
        if (fm := (load_frontmatter(p.read_text(encoding="utf-8"))[0] or {}))
    }
    assert "New Project" not in titles

    fm, _ = load_frontmatter((tmp_vault / "note-aaaa0001.md").read_text(encoding="utf-8"))
    assert [r["uid"] for r in fm["relations"]] == ["33330000"]
    assert fm["needs_user_review"][0]["edit"] == {"entity": "New Project"}


def test_apply_stored_edits_ask_first_target_links_to_an_existing_node(tmp_vault):
    """An ask-first target (project) is still linked when the typed name matches
    an existing project: the link re-points to it, and no new node is created."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    # The note links to a project the user rejected; they typed a DIFFERENT
    # project's name, and that project already exists.
    (tmp_vault / "project-rejected.md").write_text(_project_node("33330000", "Some Project"), encoding="utf-8")
    (tmp_vault / "project-existing.md").write_text(_project_node("33330001", "Other Project"), encoding="utf-8")
    (tmp_vault / "note-aaaa0001.md").write_text(
        _doc_note(
            "aaaa0001", "Note",
            [{"uid": "33330000", "type": "relates-to"}],
            [{"item": "relation", "uid": "33330000", "reason": "which project?", "added": "2026-01-07", "edit": {"entity": "Other Project"}}],
        ),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 1
    assert result["unapplied"] == []

    # No new project was made: "Other Project" is still the same existing node.
    others = [
        fm for p in tmp_vault.glob("*.md")
        if (fm := (load_frontmatter(p.read_text(encoding="utf-8"))[0] or {})) and fm.get("title") == "Other Project"
    ]
    assert [fm["uid"] for fm in others] == ["33330001"]

    fm, _ = load_frontmatter((tmp_vault / "note-aaaa0001.md").read_text(encoding="utf-8"))
    assert [r["uid"] for r in fm["relations"]] == ["33330001"]
    assert not fm.get("needs_user_review")


def test_apply_stored_edits_person_target_makes_a_person(tmp_vault):
    """A relation whose target is a person entity creates (or reuses) a person,
    subtype person — not a hardcoded person when the target is something else."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "wrong-person.md").write_text(_entity_node("11110000", "Wrong Person"), encoding="utf-8")
    (tmp_vault / "note-aaaa0001.md").write_text(
        _doc_note(
            "aaaa0001", "Note",
            [{"uid": "11110000", "type": "relates-to"}],
            [{"item": "relation", "uid": "11110000", "reason": "who?", "added": "2026-01-07", "edit": {"entity": "John Doe"}}],
        ),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 1
    assert result["unapplied"] == []
    johns = [
        fm for p in tmp_vault.glob("*.md")
        if (fm := (load_frontmatter(p.read_text(encoding="utf-8"))[0] or {})) and fm.get("title") == "John Doe"
    ]
    assert len(johns) == 1
    assert johns[0]["type"] == "entity"
    assert johns[0]["subtype"] == "person"


def test_apply_stored_edits_organization_target_makes_an_organization(tmp_vault):
    """The target's subtype drives the created node's subtype: an organization
    target makes an organization, not the old hardcoded person."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "acme.md").write_text(_entity_node("44440000", "Acme", subtype="organization"), encoding="utf-8")
    (tmp_vault / "note-aaaa0001.md").write_text(
        _doc_note(
            "aaaa0001", "Note",
            [{"uid": "44440000", "type": "relates-to"}],
            [{"item": "relation", "uid": "44440000", "reason": "who?", "added": "2026-01-07", "edit": {"entity": "Globex"}}],
        ),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 1
    assert result["unapplied"] == []
    globex = [
        fm for p in tmp_vault.glob("*.md")
        if (fm := (load_frontmatter(p.read_text(encoding="utf-8"))[0] or {})) and fm.get("title") == "Globex"
    ]
    assert len(globex) == 1
    assert globex[0]["type"] == "entity"
    assert globex[0]["subtype"] == "organization"


def test_apply_stored_edits_two_matches_are_unapplied(tmp_vault):
    """Two existing nodes with the same name are not resolved by picking one:
    the entry is returned unapplied and no third node is created."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "wrong-person.md").write_text(_entity_node("11110000", "Wrong Person"), encoding="utf-8")
    (tmp_vault / "john-one.md").write_text(_entity_node("22220000", "John Doe"), encoding="utf-8")
    (tmp_vault / "john-two.md").write_text(_entity_node("22220001", "John Doe"), encoding="utf-8")
    (tmp_vault / "note-aaaa0001.md").write_text(
        _doc_note(
            "aaaa0001", "Note",
            [{"uid": "11110000", "type": "relates-to"}],
            [{"item": "relation", "uid": "11110000", "reason": "who?", "added": "2026-01-07", "edit": {"entity": "John Doe"}}],
        ),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 0
    assert len(result["unapplied"]) == 1
    assert result["unapplied"][0]["edit"] == {"entity": "John Doe"}
    assert result["unapplied"][0]["reason"]  # an ambiguous name says why no node was picked

    johns = [
        fm for p in tmp_vault.glob("*.md")
        if (fm := (load_frontmatter(p.read_text(encoding="utf-8"))[0] or {})) and fm.get("title") == "John Doe"
    ]
    assert len(johns) == 2

    fm, _ = load_frontmatter((tmp_vault / "note-aaaa0001.md").read_text(encoding="utf-8"))
    assert fm["needs_user_review"][0]["edit"] == {"entity": "John Doe"}


def test_apply_stored_edits_name_matching_only_rejected_target_creates_new(tmp_vault):
    """A "Someone else" whose name matches ONLY the rejected target never keeps
    the old uid: the rejected node is excluded, so a NEW node is created."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    # The note links to a "John Doe" entity the user rejected; they typed the
    # same name to mean a DIFFERENT John Doe.
    (tmp_vault / "john-rejected.md").write_text(_entity_node("11110000", "John Doe"), encoding="utf-8")
    (tmp_vault / "note-aaaa0001.md").write_text(
        _doc_note(
            "aaaa0001", "Note",
            [{"uid": "11110000", "type": "relates-to"}],
            [{"item": "relation", "uid": "11110000", "reason": "who?", "added": "2026-01-07", "edit": {"entity": "John Doe"}}],
        ),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 1
    assert result["unapplied"] == []

    johns = [
        fm for p in tmp_vault.glob("*.md")
        if (fm := (load_frontmatter(p.read_text(encoding="utf-8"))[0] or {})) and fm.get("title") == "John Doe"
    ]
    assert len(johns) == 2          # the rejected one, plus the newly created one
    new_uid = next(fm["uid"] for fm in johns if fm["uid"] != "11110000")

    fm, _ = load_frontmatter((tmp_vault / "note-aaaa0001.md").read_text(encoding="utf-8"))
    rel_uids = [r["uid"] for r in (fm.get("relations") or [])]
    assert rel_uids == [new_uid]
    assert "11110000" not in rel_uids
    assert not fm.get("needs_user_review")


def test_apply_stored_edits_name_matching_rejected_and_another_resolves_to_other(tmp_vault):
    """A name that matches BOTH the rejected target and a different node resolves
    to the different node — the rejected target is excluded, never kept."""
    from loci import api as vault_api
    from loci.tools.frontmatter import load_frontmatter

    (tmp_vault / "john-rejected.md").write_text(_entity_node("11110000", "John Doe"), encoding="utf-8")
    (tmp_vault / "john-correct.md").write_text(_entity_node("22220000", "John Doe"), encoding="utf-8")
    (tmp_vault / "note-aaaa0001.md").write_text(
        _doc_note(
            "aaaa0001", "Note",
            [{"uid": "11110000", "type": "relates-to"}],
            [{"item": "relation", "uid": "11110000", "reason": "who?", "added": "2026-01-07", "edit": {"entity": "John Doe"}}],
        ),
        encoding="utf-8",
    )

    result = vault_api.apply_stored_edits()

    assert result["applied"] == 1
    assert result["unapplied"] == []

    fm, _ = load_frontmatter((tmp_vault / "note-aaaa0001.md").read_text(encoding="utf-8"))
    assert [r["uid"] for r in fm["relations"]] == ["22220000"]
    assert not fm.get("needs_user_review")


# ---------------------------------------------------------------------------
# the loci-daily skill and the version bump
# ---------------------------------------------------------------------------

def test_loci_daily_skill_has_exactly_one_locked_heading():
    """The 🔒 heading is the safety rule the user's additions cannot override."""
    from loci import skill_assembly

    text = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.md").read_text(encoding="utf-8")
    protected = [
        line for line in text.splitlines()
        if line.startswith("#") and skill_assembly.PROTECTED in line
    ]
    assert len(protected) == 1, protected


def test_loci_daily_is_listed_in_user_skill_overlays():
    from loci import skill_assembly
    from loci.tools.vault_init import USER_SKILL_OVERLAYS

    assert "loci-daily" in USER_SKILL_OVERLAYS
    # The seed exists too — that is what vault_init copies into the vault.
    seed = Path(skill_assembly.REFERENCES_DIR) / "loci-daily-user.md"
    assert seed.is_file()


def test_loci_daily_skill_mentions_the_daily_tools():
    """The skill drains the queue and records the run, in both languages."""
    from loci import skill_assembly

    for name in ("SKILL.md", "SKILL.ru-RU.md"):
        text = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / name).read_text(encoding="utf-8")
        for token in (
            "clear_session_queue",
            "apply_stored_edits",
            "record_daily_run",
            "last_success",
        ):
            assert token in text, f"{name}: {token}"


def test_loci_daily_skill_step_4_treats_only_string_edits_as_prose():
    """Step 4 must apply ONLY a string `edit` as prose; an entity/type edit is
    kept and reported, never resolved — in both languages."""
    from loci import skill_assembly

    en = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.md").read_text(encoding="utf-8")
    ru = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.ru-RU.md").read_text(encoding="utf-8")
    en_flat = " ".join(en.split())
    ru_flat = " ".join(ru.split())

    # English: a string edit is the prose path, an entity/type edit is kept.
    assert "is a STRING" in en_flat
    assert '{"entity": ...}' in en_flat
    assert '{"type": ...}' in en_flat
    assert "do NOT resolve" in en_flat

    # Russian: the same distinction, in the user's language.
    assert "это СТРОКА" in ru_flat
    assert '{"entity": ...}' in ru_flat
    assert '{"type": ...}' in ru_flat
    assert "НЕ снимайте" in ru_flat


def test_loci_daily_skill_step_4_maps_a_text_edit_to_a_field():
    """A string edit changes the FIELD it names (due_date, status, title), not
    only the body; an edit with no field is kept unresolved — in both languages."""
    from loci import skill_assembly

    en = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.md").read_text(encoding="utf-8")
    ru = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.ru-RU.md").read_text(encoding="utf-8")
    en_flat = " ".join(en.split())
    ru_flat = " ".join(ru.split())

    assert "changing the FIELD the edit names" in en_flat
    assert "`due_date`" in en_flat
    assert "`status: done`" in en_flat
    assert "`title`" in en_flat
    assert "cannot be mapped to a concrete field" in en_flat

    assert "изменив ПОЛЕ, которое называет правка" in ru_flat
    assert "`due_date`" in ru_flat
    assert "`status: done`" in ru_flat
    assert "`title`" in ru_flat
    assert "нельзя сопоставить с конкретным полем" in ru_flat


def test_loci_daily_skill_step_3_note_id_comes_only_from_write_vault():
    """Step 3 must reuse a transcript note uid only when THIS chat created it
    with write_vault — never a patch_vault result or another chat's note."""
    from loci import skill_assembly

    en = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.md").read_text(encoding="utf-8")
    ru = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.ru-RU.md").read_text(encoding="utf-8")
    en_flat = " ".join(en.split())
    ru_flat = " ".join(ru.split())

    assert "created the note with `loci__write_vault`" in en_flat
    assert "is NOT this chat's note" in en_flat
    assert "создал заметку через `loci__write_vault`" in ru_flat
    assert "это НЕ заметка этого чата" in ru_flat


def test_loci_daily_skill_step_3_marks_a_missing_transcript_handled():
    """Step 3 must clear a queued path whose transcript is gone, not leave it
    queued to fail again every run."""
    from loci import skill_assembly

    en = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.md").read_text(encoding="utf-8")
    ru = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.ru-RU.md").read_text(encoding="utf-8")
    en_flat = " ".join(en.split())
    ru_flat = " ".join(ru.split())

    assert "mark the path as handled" in en_flat
    assert "never leave it queued" in en_flat
    assert "отметьте путь как обработанный" in ru_flat
    assert "никогда не оставляйте его в очереди" in ru_flat


def test_loci_daily_skill_do_not_save_chat_rule():
    """Step 3 must not save a chat the user asked not to save, in both languages."""
    from loci import skill_assembly

    en = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.md").read_text(encoding="utf-8")
    ru = (Path(skill_assembly.SKILLS_DIR) / "loci-daily" / "SKILL.ru-RU.md").read_text(encoding="utf-8")
    en_flat = " ".join(en.split())
    ru_flat = " ".join(ru.split())

    assert "do not save this chat" in en_flat
    assert "do not create or update a note" in en_flat

    assert "не сохраняй этот чат" in ru_flat
    assert "не создавайте и не обновляйте заметку" in ru_flat


def test_meta_version_is_23():
    from loci.tools.vault_init import META_VERSION

    assert META_VERSION == 23
