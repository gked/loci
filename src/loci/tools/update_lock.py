"""
The lock that keeps an automatic update from replacing Loci under a running process.

Every `loci` and `loci-mcp` process holds it shared; the installer takes it
exclusively. The system drops it when a process ends, however it ends. Standard
library only: the session-end hook imports this and has 1.5 seconds.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

_shared = None          # the open file holding this process's shared lock


def path() -> Path:
    """One lock per installed copy, whatever config each process uses."""
    key = hashlib.sha1(sys.prefix.encode("utf-8")).hexdigest()[:12]
    return Path.home() / ".cache" / "loci" / f"install-{key}.lock"


def acquire(exclusive: bool):
    """The lock file, locked without waiting, or None. POSIX only: Windows never installs."""
    if sys.platform == "win32":
        return None
    import fcntl

    try:
        path().parent.mkdir(parents=True, exist_ok=True)
        handle = open(path(), "a", encoding="utf-8")
    except OSError:
        return None
    try:
        fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def mark_running() -> None:
    """Never waits: an install in progress does not hold up work."""
    global _shared
    if _shared is None:
        _shared = acquire(exclusive=False)


def release() -> None:
    global _shared
    if _shared is not None:
        _shared.close()
        _shared = None
