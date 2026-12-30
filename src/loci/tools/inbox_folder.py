"""Where the inbox folder is, and the move from its old name."""

from pathlib import Path

INBOX_DIR = "loci-inbox"
LEGACY_INBOX_DIR = "loci-stage"


def inbox_dir(loci_root: Path) -> Path:
    """The inbox folder beside the vault, renaming a `loci-stage/` left by an older version.

    If the rename is refused (on Windows, a program may hold the folder open),
    the old folder stays in use and the next call tries again. When both folders
    exist nothing is moved: see `legacy_leftovers`.
    """
    current = loci_root / INBOX_DIR
    legacy = loci_root / LEGACY_INBOX_DIR
    if current.exists() or not legacy.is_dir():
        return current
    try:
        legacy.rename(current)
    except OSError:
        # Another process may have renamed it first.
        return current if current.exists() else legacy
    return current


def legacy_leftovers(inbox: Path) -> list[str]:
    """Names still in `loci-stage/` while `loci-inbox/` is the folder in use."""
    legacy = inbox.parent / LEGACY_INBOX_DIR
    if inbox == legacy or not legacy.is_dir():
        return []
    return sorted(p.name for p in legacy.iterdir() if not p.name.startswith("."))
