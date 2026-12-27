"""
session_queue.py
The session-end hook's queue: one JSON line per finished agent session, recorded
so the daily summary can update or create each conversation's summary note.

Claude Code gives the session-end hook 1.5 seconds, so `record` must be one small
append that imports nothing heavy — no FastAPI, no uvicorn, no vault walk. The
queue lives beside config.yml (~/.config/loci/session-queue.jsonl), not in the
vault: it is per-computer state (a transcript path is meaningless to another
machine) and it must be recordable before a vault even exists.

`record` and `record_note` are append-only and one line each, so two hooks racing
at the same instant still each get their own line and a crash between writes
costs at most the line being appended. `clear` is the one rewrite; it and the
appends all take the cross-platform lock (`session-queue.lock`, beside the
queue) so a record that lands while a clear rewrites the file is not thrown away.
"""

from __future__ import annotations

import json
import logging
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from filelock import FileLock, Timeout

from loci.tools import fs_retry
from loci.tools.vault_init import config_path

log = logging.getLogger(__name__)

QUEUE_FILENAME = "session-queue.jsonl"
NOTES_FILENAME = "session-queue.notes.jsonl"
LOCK_FILENAME = "session-queue.lock"
LAST_SUCCESS_FILENAME = "session-queue.last-success"

# How long a record or clear waits for the other process's lock before it goes
# on without it (see _queue_lock). A session-end hook has 1.5 seconds, so a
# record that blocked the full wait would miss its window; the wait is far
# shorter in practice — the lock is only held for one small read/append/rewrite.
LOCK_TIMEOUT_S = 5.0


def queue_path() -> Path:
    """The queue file, beside config.yml. Resolved per call, like config_path."""
    return config_path().parent / QUEUE_FILENAME


def lock_path() -> Path:
    """The lock file serializing record/clear/record_note, beside config.yml."""
    return config_path().parent / LOCK_FILENAME


def notes_path() -> Path:
    """The transcript→note map, beside the queue (per-computer, like the queue)."""
    return config_path().parent / NOTES_FILENAME


@contextmanager
def _queue_lock():
    """Hold a cross-platform lock around the queue's read-modify-write (clear)
    and its appends (record, record_note), so a record that lands while a clear
    is rewriting the file is not thrown away.

    `filelock` takes flock on macOS/Linux and a byte-range lock on Windows, so
    the same code locks on every platform. It waits LOCK_TIMEOUT_S, then falls
    back to running unlocked with a warning — the cost of that fallback is that
    a clear which races a record at exactly that moment can drop that one
    append; the `as_of` filter on clear() is what keeps a mid-run record safe in
    the normal case, the lock closes the remaining window.
    """
    p = lock_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(p), preserve_lock_file=True)
    try:
        lock.acquire(timeout=LOCK_TIMEOUT_S, poll_interval=0.05)
    except Timeout:
        log.warning("session queue lock timed out; proceeding without it")
        yield
        return
    except (OSError, NotImplementedError) as e:
        log.warning("session queue lock unavailable, proceeding without it: %s", e)
        yield
        return
    try:
        yield
    finally:
        try:
            lock.release()
        except OSError as e:    # must not hide the error of the write itself
            log.warning("session queue lock release failed: %s", e)


def record(path: str) -> Path:
    """Append one entry — the transcript path and when it was recorded.

    Creates the config directory when it is missing (a fresh install may not have
    written config.yml yet). Returns the queue file path. Never reads the existing
    queue, so this stays cheap enough for the 1.5-second session-end hook.
    """
    entry = {"path": str(path), "recorded_at": datetime.now(timezone.utc).isoformat()}
    p = queue_path()
    with _queue_lock():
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


def clear(paths: list[str], as_of: Optional[str] = None) -> int:
    """Remove only the given paths from the queue and return how many entries
    were removed.

    Rewrites the file without those lines, under the queue lock, so an entry
    `record`ed during the run is preserved: one that was recorded after the
    caller's read() is not in `paths`, and one whose path matches but whose
    `recorded_at` is after `as_of` is kept too. `as_of` is the `read_at`
    timestamp `daily_summary` returned — pass it back so a transcript recorded
    again mid-run (a hook that fired twice, or a retried record) survives the
    clear and is processed by the next run.

    Blank and unparseable lines are left in place (read() skips them anyway).
    With `as_of` given, an entry whose `recorded_at` is missing is kept: without
    a time there is no way to tell whether it was recorded before the read.
    Returns the count of matching entries removed, 0 when there is no queue or
    none of the paths matched.
    """
    p = queue_path()
    wanted = {str(path) for path in paths}
    with _queue_lock():
        if not p.is_file():
            return 0
        removed = 0
        kept: list[str] = []
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                kept.append(line)
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                kept.append(line)
                continue
            if not isinstance(data, dict):
                kept.append(line)
                continue
            value = data.get("path")
            recorded_at = data.get("recorded_at")
            if value and str(value) in wanted:
                if as_of is None or (recorded_at is not None and str(recorded_at) <= as_of):
                    removed += 1
                    continue
            kept.append(line)
        content = "\n".join(kept) + ("\n" if kept else "")
        # Write to a temporary file in the same directory, then atomically replace
        # the queue with it. A crash mid-write truncates the temp file, never the
        # queue, so a half-written clear cannot lose every queued path.
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        fs_retry.replace(tmp, p)
        return removed


def _notes_lines() -> list[dict]:
    """The transcript→note mappings, in recorded order, one {path, uid} each.
    Tolerant of a missing map and of a line that is not valid JSON or lacks a
    path or uid."""
    p = notes_path()
    if not p.is_file():
        return []
    out: list[dict] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("path") is not None and data.get("uid") is not None:
            out.append({"path": str(data["path"]), "uid": str(data["uid"])})
    return out


def note_for(path: str) -> Optional[str]:
    """The uid of the conversation note already recorded for this transcript, or
    None when there is none. A path recorded more than once returns its latest
    mapping, so a retried run reuses the note it made on the first attempt."""
    uid: Optional[str] = None
    for entry in _notes_lines():
        if entry["path"] == str(path):
            uid = entry["uid"]
    return uid


def read_notes() -> dict:
    """The whole transcript→note map as {path: uid}; a path mapped more than once
    keeps its latest uid. This is `daily_summary`'s `transcript_notes`."""
    out: dict = {}
    for entry in _notes_lines():
        out[entry["path"]] = entry["uid"]
    return out


def repoint_notes(replacements: dict) -> Path:
    """Rewrite the transcript→note map, changing every entry whose uid matches a
    key of `replacements` to the mapped value; an entry mapped to a falsy value
    (None or '') is dropped. Every other line is left byte-for-byte intact.
    Returns the map path; a missing map or an empty replacement set leaves the
    file untouched.

    The duplicate-merge path uses this to re-point a transcript→note entry that
    names a note the merge just deleted, so the next daily run updates the
    surviving note instead of re-creating the deleted one. `record_note` only
    appends, so this is the one place the map is rewritten — under the queue
    lock, the same way `clear` rewrites the queue."""
    mapped = {str(k): (str(v) if v else None) for k, v in (replacements or {}).items()}
    p = notes_path()
    if not mapped or not p.is_file():
        return p
    with _queue_lock():
        if not p.is_file():
            return p
        lines = p.read_text(encoding="utf-8").splitlines()
        changed = False
        kept: list[str] = []
        for line in lines:
            if not line.strip():
                kept.append(line)
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                kept.append(line)
                continue
            if not isinstance(data, dict) or data.get("uid") is None:
                kept.append(line)
                continue
            uid = str(data["uid"])
            if uid not in mapped:
                kept.append(line)
                continue
            if mapped[uid] is None:
                changed = True
                continue
            data["uid"] = mapped[uid]
            kept.append(json.dumps(data, ensure_ascii=False))
            changed = True
        if not changed:
            return p
        content = "\n".join(kept) + ("\n" if kept else "")
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        fs_retry.replace(tmp, p)
    return p


def record_note(path: str, uid: str) -> Path:
    """Append one transcript→note mapping. Returns the map file path. Like
    `record`, it only appends, so it stays cheap and never rewrites the map."""
    entry = {"path": str(path), "uid": str(uid)}
    p = notes_path()
    with _queue_lock():
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return p


def last_success_path() -> Path:
    """The file holding the last successful daily run's timestamp. Beside the
    queue (per-computer, like the queue itself), not in the vault."""
    return config_path().parent / LAST_SUCCESS_FILENAME


def last_success() -> Optional[str]:
    """The ISO timestamp of the last successful daily run, or None when there
    has been none. Tolerant of a missing or unreadable file."""
    p = last_success_path()
    if not p.is_file():
        return None
    try:
        text = p.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def record_success(iso: str) -> Path:
    """Store the ISO timestamp of a successful daily run beside the queue, so
    the next run can report when the previous one finished. Returns the path
    written. The caller supplies the timestamp; the MCP tool defaults to now."""
    p = last_success_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(iso).strip() + "\n", encoding="utf-8")
    return p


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
