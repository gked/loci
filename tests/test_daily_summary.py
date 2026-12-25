"""
Tests for the daily-summary plumbing (PR 5).

This module grows with the PR: the session-end hook's queue here; the
`daily_summary` tool and the `loci-daily` skill arrive in the commits that add
them.
"""

import json
from pathlib import Path

import pytest

from loci.tools import session_queue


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


def test_run_hook_session_end_records_and_bad_usage_returns_2(tmp_path):
    """The `loci hook session-end <path>` handler, and its usage gate."""
    transcript = tmp_path / "chat.jsonl"
    assert session_queue.run_hook(["session-end", str(transcript)]) == 0
    assert session_queue.read() == [str(transcript)]

    assert session_queue.run_hook(["session-end"]) == 2      # missing path
    assert session_queue.run_hook(["stop"]) == 2             # unknown event
    assert session_queue.read() == [str(transcript)]         # nothing extra recorded


# ---------------------------------------------------------------------------
# the `loci` CLI dispatch — the hook must not pay the FastAPI import
# ---------------------------------------------------------------------------

def test_importing_cli_does_not_import_fastapi():
    """The session-end hook has 1.5 seconds; the CLI must not drag in FastAPI."""
    import sys as _sys

    import loci.cli  # noqa: F401

    assert "fastapi" not in _sys.modules
    assert "uvicorn" not in _sys.modules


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
