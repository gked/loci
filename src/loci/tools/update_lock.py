"""
The lock that keeps an automatic update from replacing Loci under a running process.

Every `loci` and `loci-mcp` process holds it shared, from before it imports the
rest of Loci; the installer takes it exclusively. A process started during an
install waits for it to finish and then loads the new version. The system drops
the lock when a process ends, however it ends. Standard library only: the
session-end hook imports this and has 1.5 seconds. POSIX only: Windows never
installs by itself.
"""

from __future__ import annotations

import contextlib
import hashlib
import sys
import threading
import time
from pathlib import Path

WAIT_SECONDS = 60
_shared = None          # the open file holding this process's shared lock


def path() -> Path:
    """One lock per installed copy, whatever config or HOME each process has."""
    prefix = Path(sys.prefix)
    if prefix.name == "loci-vault":     # a uv tool install: beside it, so it outlives an upgrade
        return prefix.parent / ".loci-vault-install.lock"
    key = hashlib.sha1(sys.prefix.encode("utf-8")).hexdigest()[:12]
    return Path.home() / ".cache" / "loci" / f"install-{key}.lock"


def _open(file: Path):
    """Read and write: on NFS a shared lock needs read access to the file."""
    file.parent.mkdir(parents=True, exist_ok=True)
    return open(file, "a+", encoding="utf-8")


def acquire(exclusive: bool):
    """The lock file, locked without waiting, or None."""
    if sys.platform == "win32":
        return None
    import fcntl

    try:
        handle = _open(path())
    except OSError:
        return None
    try:
        fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def mark_running(wait: float = WAIT_SECONDS) -> None:
    """Take the shared lock, waiting up to `wait` seconds for an install to end.

    After that the process goes on anyway, and keeps trying in the background so
    that a later install still sees it."""
    global _shared
    if _shared is not None or sys.platform == "win32":
        return
    deadline = time.monotonic() + wait
    while True:
        _shared = acquire(exclusive=False)
        if _shared is not None:
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    threading.Thread(target=_keep_trying, daemon=True).start()


def _keep_trying() -> None:
    global _shared
    while _shared is None:
        time.sleep(1)
        _shared = acquire(exclusive=False)


def release() -> None:
    global _shared
    if _shared is not None:
        _shared.close()
        _shared = None


@contextlib.contextmanager
def editing(file: Path):
    """One writer of `file` at a time, across processes (POSIX)."""
    if sys.platform == "win32":
        yield
        return
    import fcntl

    with _open(file.with_name(f".{file.name}.lock")) as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
