"""Where the inbox folder is, and the move from its old name."""

from pathlib import Path

INBOX_DIR = "loci-inbox"
LEGACY_INBOX_DIR = "loci-stage"


# Files the system or Loci leaves behind that are not the user's.
_IGNORED = {".DS_Store", ".inbox-plan.lock"}


def _contents(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if p.name not in _IGNORED)


def inbox_dir(loci_root: Path) -> Path:
    """The inbox folder beside the vault, moving over a `loci-stage/` left by an older version.

    An absent `loci-inbox/` is made by renaming the old folder, and an empty one
    receives its contents. If a move is refused (on Windows, a program may hold
    the folder open), the old folder stays in use and the next call tries again.
    When both folders hold files nothing is moved: see `legacy_leftovers`.
    """
    current = loci_root / INBOX_DIR
    legacy = loci_root / LEGACY_INBOX_DIR
    if legacy.is_symlink() and not legacy.exists():
        # A link to a drive that is not mounted: a new folder here would strand its files.
        return current if current.exists() else legacy
    if not legacy.is_dir():
        return current
    if not current.exists():
        try:
            legacy.rename(current)
        except OSError:
            # Another process may have renamed it first.
            return current if current.exists() else legacy
        return current
    if legacy.is_symlink() or current.samefile(legacy) or _contents(current):
        return current
    try:
        for item in _contents(legacy):
            item.rename(current / item.name)
    except OSError:
        return legacy if not _contents(current) else current
    return current


def legacy_leftovers(inbox: Path) -> list[str]:
    """Names still in `loci-stage/` while `loci-inbox/` is the folder in use."""
    legacy = inbox.parent / LEGACY_INBOX_DIR
    if not legacy.is_dir() or not inbox.is_dir() or inbox.samefile(legacy):
        return []
    return [p.name for p in _contents(legacy)]
