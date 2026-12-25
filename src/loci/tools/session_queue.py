"""
session_queue.py
The session-end hook's queue: one JSON line per finished agent session, recorded
so the daily summary can update or create each conversation's summary note.

Claude Code gives the session-end hook 1.5 seconds, so `record` must be one small
append that imports nothing heavy — no FastAPI, no uvicorn, no vault walk. The
queue lives beside config.yml (~/.config/loci/session-queue.jsonl), not in the
vault: it is per-computer state (a transcript path is meaningless to another
machine) and it must be recordable before a vault even exists.

Every write is append-only and one line. Nothing here rewrites or truncates the
queue, so two hooks racing at the same instant still each get their own line, and
a crash between writes costs at most the line being appended.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from loci.tools.vault_init import config_path

QUEUE_FILENAME = "session-queue.jsonl"


def queue_path() -> Path:
    """The queue file, beside config.yml. Resolved per call, like config_path."""
    return config_path().parent / QUEUE_FILENAME


def record(path: str) -> Path:
    """Append one entry — the transcript path and when it was recorded.

    Creates the config directory when it is missing (a fresh install may not have
    written config.yml yet). Returns the queue file path. Never reads the existing
    queue, so this stays cheap enough for the 1.5-second session-end hook.
    """
    entry = {"path": str(path), "recorded_at": datetime.now(timezone.utc).isoformat()}
    p = queue_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return p


def read() -> list[str]:
    """The queued transcript paths, in recorded order, each once.

    Tolerant of a queue that does not exist (nothing recorded yet) and of a line
    that is not valid JSON or lacks a `path` — one damaged line must not hide the
    rest. A path recorded more than once (two hook fires for one session, or a
    retried record) is returned once, at its first occurrence, so the daily run
    does not process the same transcript twice. Does not clear the queue; the
    daily run decides when a path is done.
    """
    p = queue_path()
    if not p.is_file():
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        value = data.get("path") if isinstance(data, dict) else None
        if value:
            path = str(value)
            if path not in seen:
                seen.add(path)
                paths.append(path)
    return paths


def clear() -> int:
    """Empty the queue file and return how many entries it held.

    Counts exactly what read() would return (blank and damaged lines excluded),
    then truncates the file to zero bytes in place. Truncation is one atomic
    operation, so no reader ever sees a torn half-line; a record() racing the
    clear either lands before it (counted) or after it (a whole line at the new
    end of the same file, read by the next run). Returns the count, 0 when there
    is no queue.
    """
    p = queue_path()
    count = len(read())
    if p.is_file():
        with open(p, "w", encoding="utf-8"):
            pass
    return count


def run_hook(argv: list[str]) -> int:
    """The `loci hook` handler: `loci hook session-end` records one line.

    The transcript path comes from a positional argument when one is given
    (`loci hook session-end <transcript-path>`, the historical interface).
    Claude Code's SessionEnd hook passes no positional and sends the path in the
    JSON it writes to stdin instead:

        {"session_id": ..., "transcript_path": "/path/to/transcript.jsonl", ...}

    so with no positional the whole of stdin is read and parsed, and
    `transcript_path` is taken from it. Returns the process exit code (0
    recorded, 2 bad usage, a missing path, or unparseable stdin)."""
    if not argv or argv[0] != "session-end" or len(argv) > 2:
        print("usage: loci hook session-end [<transcript-path>]", file=sys.stderr)
        return 2

    if len(argv) == 2:
        path = argv[1].strip()
        if not path:
            print("error: empty transcript path", file=sys.stderr)
            return 2
    else:
        # Read the raw bytes and decode as UTF-8 explicitly. sys.stdin.read() on
        # Windows decodes with the console's locale encoding (often cp1252 or
        # cp866), which garbles a non-ASCII transcript path; buffer + utf-8 is
        # byte-exact everywhere.
        raw = sys.stdin.buffer.read().decode("utf-8")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            print("error: stdin is not valid JSON", file=sys.stderr)
            return 2
        value = data.get("transcript_path") if isinstance(data, dict) else None
        path = str(value).strip() if value else ""
        if not path:
            print(
                "error: no transcript_path in the JSON on stdin; expected "
                '{"transcript_path": "/path/to/transcript.jsonl", ...}',
                file=sys.stderr,
            )
            return 2

    record(path)
    return 0
