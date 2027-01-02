"""
api.py
Loci vault API — clean interface for saving, reading, and listing vault items.

Used by:
  mcp_server.py       — Claude Desktop (MCP tools)
  tools/         — CLI entry points

Internal implementation lives in tools/. This module is the public facade.
"""

import contextlib
import functools
import hashlib
import io
import logging
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import yaml

from loci import web_link
from loci import skill_assembly
from loci.language import get_language
from loci.tools.inbox_folder import LEGACY_INBOX_DIR, inbox_dir, legacy_leftovers
from loci.tools.uid_generator import generate_uid as _generate_uid
from loci.tools.vault_init import (
    NON_NODE_DIRS,
    NOT_CONFIGURED_MESSAGE,
    VERSION_MARKER,
    expand_user_path,
    load_config,
    resolve_configured_root,
    set_vault_root as _vault_init_set_vault_root,
)
from loci.tools.write_file import (
    write_item as _write_item,
    patch_item as _patch_item,
    check_duplicate as _check_duplicate,
    url_duplicate as _url_duplicate,
    title_duplicates as _title_duplicates,
    find_uid,
    validate_required_fields,
    UID_RE,
    serialize_frontmatter,
)
from loci.tools.scheme_registry import get_scheme_registry, has_asset_issues
from loci.tools.type_registry import get_registry
from loci.tools.relation_registry import get_relation_registry
from loci.tools.frontmatter import json_safe, load_frontmatter, split_frontmatter
from loci.tools import nx_graph as graph
from loci.tools import tag_hygiene
from loci.tools import behavior_rules, fs_retry, node_merge, vault_history
from loci.tools.markdown_sections import estimated_tokens as _estimated_tokens, split_markdown_sections
from loci.tools.vault_files import is_appledouble
from loci.tools.vault_linter import lint_vault as _lint_vault
from loci.tools import asset_registry as ar
from loci.tools.resolvers.dispatcher import dispatch_resolve


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

log = logging.getLogger(__name__)


def _vault_root() -> Path:
    config = load_config()
    if not (config or {}).get("vault_root"):       # settings alone are not a vault
        raise RuntimeError(NOT_CONFIGURED_MESSAGE)
    return Path(config["vault_root"]).expanduser()


def node_path(uid: str) -> Path:
    """The file a node uid resolves to."""
    return _resolve_vault_path(uid)


def node_url(uid: str) -> str | None:
    """The web app's address for a node, or None when no server can open it."""
    return web_link.node_url(uid, _vault_root())


def _serialized(fn):
    """Run a vault write under the history write lock, so an undo or restore in
    another process cannot land between its read and its commit."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with vault_history.write_lock(_vault_root()):
            return fn(*args, **kwargs)
    return wrapper


def _before_write(*paths) -> None:
    """Commit the files a write is about to change, as they are now, so a hand
    edit in them is not overwritten with no commit of its own."""
    vault_history.before_write(_vault_root(), paths)


def _record(message: str, *paths, into: dict = None, settled=()) -> None:
    """Commit what a write just changed. History never fails the write — see
    vault_history. When `into` is given, the commit's short hash is added to it
    as `commit`, so the caller can name the change it just made."""
    commit = vault_history.record(_vault_root(), message, paths, settled=settled)
    if into is not None and commit:
        into["commit"] = commit


def _loci_root() -> Path:
    return _vault_root().parent


def _stage_root() -> Path:
    """The inbox folder, a sibling of the vault folder."""
    return inbox_dir(_vault_root().parent)


_UID_RE = re.compile(r"[0-9a-f]{8}")

# Canonical meta files, used to answer read_meta for vaults that were never seeded.
REFERENCES_DIR = Path(__file__).parent / "skills" / "references"


def _frontmatter_uid(p: Path):
    """Return the `uid` field from a node file's frontmatter, or None."""
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError:
        return None
    fm, _ = load_frontmatter(raw)
    return fm.get("uid") if fm else None


def _similar_entry(p: Path) -> dict:
    """Build one `similar` entry — {uid, title, type, path} — for a node whose
    title matches a draft's title. A best effort: an unreadable node simply
    yields empty fields rather than failing the draft."""
    fm = None
    try:
        fm, _ = load_frontmatter(p.read_text(encoding="utf-8"))
    except Exception:
        fm = None
    fm = fm or {}
    return {
        "uid": fm.get("uid"),
        "title": fm.get("title"),
        "type": fm.get("type"),
        "path": str(p),
    }


def _duplicate_review_item(existing: Path) -> Optional[dict]:
    """One `duplicate` review item for a title match, or None when the match has
    no uid to point at (a hand-written node with no uid)."""
    uid = _frontmatter_uid(existing)
    if not uid or not UID_RE.fullmatch(str(uid)):
        return None
    return {
        "item": "duplicate",
        "uid": str(uid),
        "reason": "a note with this title already exists",
        "added": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }


def _current_review_items(p: Path) -> list:
    """The note's current needs_user_review items, or [] when absent or
    unreadable. Every mapping is protected: a single mapping is returned as a
    one-item list, and a list returns only its mapping elements — non-mapping
    elements are ignored. A value that holds no mapping (None, a string, a bool,
    or a list of non-mappings) yields [] so the patch drop guard has nothing to
    protect and the repair path can replace it."""
    try:
        fm, _ = load_frontmatter(p.read_text(encoding="utf-8"))
    except OSError:
        return []
    value = (fm or {}).get("needs_user_review")
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _validate_review_shape(value) -> None:
    """Raise ValueError when `value` is neither None nor a list of mappings.

    Enforced on every write path (save and patch) so a malformed value can
    never reach the graph, whose reader iterates the field as a list of items.
    """
    if value is None:
        return
    if not isinstance(value, list):
        raise ValueError(
            "needs_user_review must be a list of review-item mappings; "
            f"got {type(value).__name__}. Nothing was changed."
        )
    if any(not isinstance(item, dict) for item in value):
        raise ValueError(
            "needs_user_review must be a list of review-item mappings; "
            "every element must be a mapping. Nothing was changed."
        )


def _review_item_key(item) -> tuple:
    """A hashable canonical key for one review item, shared by the patch drop
    guard and `resolve_review_item`.

    `added` is normalized to its date-only form with `str(value)[:10]`, so
    ``2026-12-23``, ``2026-12-23T10:00:00Z``, ``2026-12-23T10:00:00+00:00`` and
    a parsed date/datetime all compare equal — time and timezone are ignored.
    A non-mapping item keys as its own repr, so it never matches a mapping."""
    if not isinstance(item, dict):
        return (str(item),)
    uid = item.get("uid")
    added = item.get("added")
    return (
        str(item.get("item")),
        str(uid) if uid else None,
        str(item.get("reason")),
        str(added)[:10] if added is not None else None,
    )


def _resolve_vault_path(path: str) -> Path:
    """
    Resolve a vault reference to a filesystem path.

    Accepts an absolute path, a path relative to vault_root, or an
    8-character hex UID (looked up in the graph index).
    Raises FileNotFoundError when the reference points at something that is
    not a node file, or when a UID cannot be resolved to a file.
    The returned path is not guaranteed to exist — callers still check.
    """
    p = Path(path)
    if not p.is_absolute():
        p = _vault_root() / path
    if p.is_file():
        return p
    if p.exists():
        # A directory (including vault_root itself for an empty path) would
        # otherwise pass the callers' exists() guard and blow up on read/unlink.
        raise FileNotFoundError(f"Vault path is not a file: {p}")

    uid = path.strip()
    if _UID_RE.fullmatch(uid):
        g = graph.get(_vault_root())
        node_path = g.nodes[uid].get("path") if g.has_node(uid) else None
        if not node_path:
            raise FileNotFoundError(f"Vault file not found for UID: {uid}")
        resolved = Path(node_path)
        # The graph's path cache only notices changes in vault_root and its
        # immediate subdirectories, so a move deeper in the tree can leave a
        # stale path pointing at a different node's file. Confirm the file
        # still carries this uid before a caller patches or deletes it.
        if resolved.is_file() and _frontmatter_uid(resolved) != uid:
            raise FileNotFoundError(
                f"Vault file for UID {uid} is stale: {resolved} holds a different node"
            )
        return resolved

    return p


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_uid() -> str:
    """Generate a random 8-character hex UID."""
    return _generate_uid()


def _refuse_duplicate(title: str, url: Optional[str], tool: str, url_only: bool = False) -> Optional[dict]:
    """
    The duplicate gate shared by save, propose_save and save_asset. Returns
    the refusal dict describing the existing node, or None when the save may
    proceed.

    With `url_only=True` (the note path — save and propose_save), only an
    identical `source_url` refuses; a title-only similarity is saved with a
    `duplicate` review item, not refused. `save_asset` keeps `url_only=False`
    so files still refuse on a title match, the way they always have.
    """
    dup = _url_duplicate(_vault_root(), url) if url_only else _check_duplicate(_vault_root(), title, url)
    if not dup:
        return None
    return {
        "duplicate": True,
        "uid": _frontmatter_uid(dup),
        "path": str(dup),
        "name": dup.name,
        "message": (
            f"A similar item already exists: {dup.name}. Ask the user "
            f"whether to update it (patch_vault) or save a new item "
            f"anyway ({tool} with allow_duplicate=True)."
        ),
    }


@_serialized
def save(
    type: str,
    title: str,
    body: str,
    tags: list = None,
    domains: list = None,
    summary: str = None,
    author: str = "self",
    relations: list = None,
    references: list = None,
    extra_fields: dict = None,
    allow_duplicate: bool = False,
) -> dict:
    """
    Write a new item to the vault. Returns {uid, path, type, title}.

    Refuses only when the same `extra_fields.source_url` already exists, and
    returns {duplicate: True, uid, path, name} for it instead of writing. A
    title that merely resembles an existing note does NOT refuse the save: it
    is saved, and `save` attaches a `duplicate` review item to the note's
    `needs_user_review` for each existing node whose title matches (merged into
    any items already there), so the agent does not ask and the user can still
    find the near-duplicate. Pass allow_duplicate=True once the user has chosen
    to save a second item anyway, and no review item is attached then. The
    check lives here rather than in the skill so a save cannot skip it.

    Only source_url takes part in the URL check. `references` are pages the
    item cites, and citing a bookmarked page is not saving it twice.
    """
    extra_type = (extra_fields or {}).get("type")
    if extra_type is not None and extra_type != type:
        raise ValueError(
            f"extra_fields.type ({extra_type!r}) must match the type argument ({type!r}); "
            "pass the type as the `type` argument, not inside extra_fields."
        )
    _validate_review_shape((extra_fields or {}).get("needs_user_review"))
    source_url = (extra_fields or {}).get("source_url")
    if not allow_duplicate:
        # Validate the type first so a bad type is reported as such rather
        # than as a duplicate of whatever the source_url happens to match.
        registry = get_registry(_vault_root())
        if type not in registry.type_names():
            raise ValueError(
                f"Unknown type: {type!r}. Must be one of: {sorted(registry.type_names())}"
            )
        refusal = _refuse_duplicate(title, source_url, "write_vault", url_only=True)
        if refusal:
            return refusal
        # No URL refusal: a title that resembles an existing note is saved, and
        # each title match is recorded as a `duplicate` review item on the note
        # (merged into any items already there) so the agent does not ask and
        # the user can still find the near-duplicate.
        extra_fields = dict(extra_fields or {})
        review_items = list(extra_fields.get("needs_user_review") or [])
        for match in _title_duplicates(_vault_root(), title):
            item = _duplicate_review_item(match)
            if item is not None:
                review_items.append(item)
        if review_items:
            extra_fields["needs_user_review"] = review_items

    index = _name_index(bool(tags))   # before the write: see _name_index
    # Redirect stdout to prevent write_item's print() calls from corrupting
    # the MCP stdio protocol (or cluttering non-interactive use)
    with contextlib.redirect_stdout(io.StringIO()):
        result = _write_item(
            type=type,
            title=title,
            body=body,
            tags=tags,
            domains=domains,
            summary=summary,
            author=author,
            relations=relations,
            references=references,
            extra_fields=extra_fields,
            skip_duplicate_check=True,
        )
    if result and "uid" in result:
        _attach_tag_warnings(result, index, tags, type, (extra_fields or {}).get("subtype"), result["uid"], relations)
        graph.index_node(
            result["uid"],
            type=type,
            title=title,
            tags=tag_hygiene.as_tag_list(tags),
            domains=domains or [],
            summary=summary or "",
            state="active",
            source_url=str((extra_fields or {}).get("source_url") or ""),
            subtype=str((extra_fields or {}).get("subtype") or ""),
            needs_user_review=(extra_fields or {}).get("needs_user_review") or [],
            path=result["path"],
        )
        graph.index_edges(result["uid"], relations or [])
        _record(f"Add {type}: {title} ({result['uid']})", result["path"], into=result)
        graph.mark_fresh(_vault_root())
    return result


def propose_save(
    type: str,
    title: str,
    body: str,
    tags: list = None,
    domains: list = None,
    summary: str = None,
    author: str = "self",
    relations: list = None,
    references: list = None,
    extra_fields: dict = None,
) -> dict:
    """
    Check a draft node and describe it, without writing anything. Returns
    {draft, relations, duplicate, similar, errors, warnings, tag_warnings?}.

    `draft` is the fields as `save` would take them, ready to send back
    unchanged. `relations` adds the title of what each one points at, and
    `missing: True` for a target that is not in the vault. `duplicate` is the
    refusal `save` would give (an identical `source_url`), or None. `similar`
    is the list of nodes whose title merely resembles this one — surfaced as
    `[{"uid", "title", "type", "path"}]` so the preview can say "a similar
    title exists"; `save` itself attaches a `duplicate` review item for each
    one rather than refusing the save.
    `errors` holds what `save` would refuse
    the draft for, and a few things it would not (a blank title), found before
    the click rather than after it; it runs the checks together instead of
    stopping at the first. This check is advisory — `save` runs its own gates
    again and stays the authority.
    """
    root = _vault_root()
    errors: list[str] = []
    warnings: list[str] = []
    extra = dict(extra_fields or {})

    try:
        _validate_review_shape(extra.get("needs_user_review"))
    except ValueError as exc:
        errors.append(str(exc))

    # A type inside extra_fields would override the frontmatter's type after the gate
    # checked the `type` argument, so it must agree with it (write_vault and save refuse
    # the mismatch outright; here it is reported before the click).
    extra_type = extra.get("type")
    if extra_type is not None and extra_type != type:
        errors.append(
            f"extra_fields.type ({extra_type!r}) must match the type argument ({type!r}); "
            "pass the type as the `type` argument, not inside extra_fields."
        )

    # 'body' is not a frontmatter field; write_item reroutes it, so the draft says where it lands.
    if "body" in extra:
        misrouted = extra.pop("body")
        if body:
            warnings.append("'body' was passed inside extra_fields; the body argument won.")
        else:
            body = misrouted or ""
            warnings.append("'body' was passed inside extra_fields; it was used as the body.")

    if not (title or "").strip():
        errors.append("The title is empty.")

    registry = get_registry(root)
    known_type = type in registry.type_names()
    if not known_type:
        errors.append(f"Unknown type '{type}'. Must be one of: {sorted(registry.type_names())}")
    else:
        try:
            errors += validate_required_fields(registry.get(type), extra, subtype=extra.get("subtype"))
        except Exception as exc:        # e.g. an unhashable subtype: a draft the card should show, not a tool failure
            errors.append(f"The fields could not be checked: {exc}")

    relation_registry = get_relation_registry(root)
    for rel in relations or []:
        rel_type = rel.get("type")
        if rel_type and not relation_registry.is_valid(rel_type):
            errors.append(
                f"Unknown relation type '{rel_type}'. "
                f"Call read_meta(file='relation-dictionary') to see valid types."
            )

    asset_issues = has_asset_issues(extra.get("has_asset"), get_scheme_registry(root))
    errors += [m for severity, _, m in asset_issues if severity == "error"]
    warnings += [m for severity, _, m in asset_issues if severity == "warning"]

    given_uid = extra.get("uid")
    if given_uid:
        if not UID_RE.fullmatch(str(given_uid)):
            errors.append(f"uid '{given_uid}' is not a valid uid (8 lowercase hex characters).")
        elif find_uid(root, str(given_uid)) is not None:
            errors.append(f"uid '{given_uid}' already belongs to a node in the vault.")

    duplicate = None
    similar = []
    if known_type and (title or "").strip():
        duplicate = _refuse_duplicate(title, extra.get("source_url"), "write_vault", url_only=True)
        # `similar` holds title-only matches: the node a URL match already
        # surfaced as `duplicate` is a refusal, not a mere similarity.
        dup_path = duplicate.get("path") if duplicate else None
        similar = [
            _similar_entry(p) for p in _title_duplicates(root, title)
            if dup_path is None or str(p) != dup_path
        ]

    # Titles for the relation targets. A graph that cannot be read leaves them unknown
    # rather than failing the draft: the title is a courtesy, not a gate.
    try:
        known = graph.get(root).nodes
    except Exception:
        known = None
    resolved = []
    for rel in relations or []:
        uid = str(rel.get("uid", ""))
        attrs = known.get(uid) if known is not None else None
        resolved.append({
            "uid": uid,
            "type": rel.get("type"),
            "title": (attrs or {}).get("title") or None,
            "node_type": (attrs or {}).get("type") or None,
            "missing": bool(known is not None and attrs is None),
        })
        if resolved[-1]["missing"]:
            warnings.append(f"Relation target '{uid}' is not in the vault; the link would point at nothing.")

    # Only what is set: write_vault declares `summary: str = None`, so an explicit null fails its
    # schema, and the draft is documented as ready to send back unchanged.
    draft = {"type": type, "title": title, "body": body or "", "author": author}
    for key, value in (("tags", tags), ("domains", domains), ("relations", relations),
                       ("references", references), ("extra_fields", extra)):
        if value:
            draft[key] = value
    if summary is not None:             # an empty summary is a choice, and save stores it as given
        draft["summary"] = summary
    out = {
        "draft": draft,
        "relations": resolved,
        "duplicate": duplicate,
        "similar": similar,
        "errors": errors,
        "warnings": warnings,
    }
    # The same advice save gives after a write, given before it: a tag that names a node, or
    # repeats the type, belongs somewhere else. There is no uid yet, so nothing is excluded.
    _attach_tag_warnings(out, _name_index(bool(tags)), tags, type, extra.get("subtype"), "", relations)
    return out


def _name_index(wanted: bool = True) -> dict | None:
    """tag_hygiene's name index for a write that may need it, or None. A save
    with no tags does not want it — it never loaded the graph before, and
    still does not.

    Taken *before* the write, on purpose: the graph decides it is stale from
    the vault directory's mtime, and the write about to happen bumps it. An
    index taken afterwards re-parsed the whole vault on every save, so a
    batch ingest of N files was N full rebuilds. Before the write the graph
    is fresh from the previous call's mark_fresh, and the lookup is a walk
    over nodes already in memory.

    Building the index loads the whole vault, and one hand-edited node
    elsewhere (a bare string under `relations`) is enough to make that
    raise. Tags are advisory, and the write must not fail for it, so any
    error here means no index and no warnings — the caller skips them."""
    if not wanted:
        return None
    try:
        return graph.name_index(_vault_root())
    except Exception:
        return None


def _attach_tag_warnings(result: dict, index: dict | None, tags, node_type, subtype, uid, relations=None) -> None:
    """Warn — never block — when a tag has a better home: it names a
    project/entity/topic (a relation), or repeats the node's own type or
    subtype. The write has already happened; the caller decides.

    `uid` is stringified: the index stores str(uid), and a hand-written
    all-digit uid loads as int, which would make a node fail to recognise
    itself and be told to link to itself."""
    if index is None:
        return
    try:
        warnings = tag_hygiene.check_tags(tags, node_type, subtype, index, self_uid=str(uid), relations=relations)
    except Exception:
        return
    if warnings:
        result["tag_warnings"] = [w.message for w in warnings]


@_serialized
def delete(path: str) -> dict:
    """
    Delete a vault item. Accepts an absolute path, a path relative to vault_root,
    or an 8-character hex UID.
    Returns {deleted: True, path: str} or raises FileNotFoundError.
    """
    p = _resolve_vault_path(path)
    if not p.exists():
        raise FileNotFoundError(f"Vault file not found: {p}")
    # Read uid before deleting so we can drop the node from the graph
    fm, _ = load_frontmatter(p.read_text(encoding="utf-8"))
    uid = fm.get("uid") if fm else None
    label = f"{(fm or {}).get('title') or p.stem} ({uid or p.name})"
    # The delete commit can only remove what history already holds. A file it
    # has never seen (the first write on a vault, or one made by hand since)
    # would leave nothing to restore, so commit its current content first.
    # When history is up to date this is a no-op.
    _before_write(p)
    fs_retry.unlink(p)      # missing_ok is harmless: the file was found above
    if uid:
        graph.drop_node(uid)
    out = {"deleted": True, "path": str(p)}
    _record(f"Delete {label}", p, into=out)
    return out


def overridden_delete(path: str) -> Optional[dict]:
    """{commit, date, subject} when the newest change to the node is an edit that
    won over a delete on another computer (see node_merge), else None. Any later
    change to the node clears it: the user has seen the node and kept working.
    Commits are told apart by the second they were made in, so a change made in
    the same second as the override does not clear it. A node whose file is gone
    is never flagged. Accepts a UID or a path. Never raises: no history, or no
    such node, is None."""
    try:
        _resolve_vault_path(path)
        recent = history(path, 20)
    except (OSError, ValueError, vault_history.HistoryError):
        return None
    if not recent:
        return None
    # The dates carry each computer's own UTC offset, so compare moments, not text.
    try:
        moment = {c["commit"]: datetime.fromisoformat(c["date"]) for c in recent}
    except ValueError:
        return None
    newest = max(moment.values())
    for c in recent:
        if moment[c["commit"]] == newest and c["subject"].startswith(node_merge.OVERRIDE_SUBJECT):
            return c
    return None


@_serialized
def delete_overridden(path: str) -> dict:
    """Delete a node again after an edit won over its delete. Refuses (ValueError)
    for any node that is not in that state, so this is not a general delete.
    Raises FileNotFoundError when there is no such node."""
    p = _resolve_vault_path(path)
    if not p.exists():
        raise FileNotFoundError(f"Vault file not found: {p}")
    if overridden_delete(path) is None:
        raise ValueError(
            "This node was not restored by an edit that won over a delete, so it is not deleted here. "
            "Use delete_vault for an ordinary delete."
        )
    return delete(path)


@_serialized
def patch(path: str, updates: dict, body: str = None) -> dict:
    """
    Patch frontmatter fields in an existing vault item.
    `updates` is merged into the existing frontmatter; `updated_at` is always bumped.
    If `body` is provided, it replaces the existing body.
    Accepts an absolute path, a path relative to vault_root, or an
    8-character hex UID.
    Returns {uid, path, type, title}.
    """
    p = _resolve_vault_path(path)
    if "needs_user_review" in (updates or {}):
        proposed = updates.get("needs_user_review")
        _validate_review_shape(proposed)
        if proposed is None:
            proposed = []
        # Review items are removed only through resolve_review_item, so a patch
        # that would drop one or more of them is refused here — even a same-length
        # replacement. Compare as multisets of date-normalized keys so a proposal
        # that keeps every current item (and may add more) passes, while one that
        # loses any current item is refused.
        #
        # The guard reads the note's *current* value through _current_review_items,
        # which returns [] unless it is a well-formed list of mappings. A malformed
        # current value (a mapping, string, bool, or list of non-mappings) has no
        # items to protect, so the guard is skipped and the patch repairs it with
        # the proposed valid list.
        current = _current_review_items(p)
        current_counts = Counter(_review_item_key(i) for i in current)
        proposed_counts = Counter(_review_item_key(i) for i in proposed)
        dropped = current_counts - proposed_counts
        if dropped:
            raise ValueError(
                "patch_vault cannot remove needs_user_review items: this patch would "
                f"drop {sum(dropped.values())} review item(s). "
                "Call resolve_review_item to remove one item at a time."
            )
    _before_write(p)
    index = _name_index()   # before the write: see _name_index. The merged tags are checked,
                            # so a patch that only sets the subtype still wants the index.
    result = _patch_item(str(p), updates, body)
    if result.get("uid"):
        _attach_tag_warnings(result, index, result.get("tags"), result.get("type"), result.get("subtype"), result["uid"], result.get("relations"))
        graph.index_node(
            result["uid"],
            type=result.get("type", ""),
            title=result.get("title", ""),
            tags=result.get("tags", []),
            domains=result.get("domains", []),
            summary=result.get("summary", ""),
            state=result.get("state", "active"),
            source_url=result.get("source_url", ""),
            subtype=result.get("subtype", ""),
            aliases=result.get("aliases", []),
            language=result.get("language", ""),
            needs_user_review=result.get("needs_user_review") or [],
            path=str(p),
        )
        graph.index_edges(result["uid"], result.get("relations", []))
        _record(f"Update {result.get('title') or p.stem} ({result['uid']})", p, into=result)
        graph.mark_fresh(_vault_root())
    return result


def check_duplicate(type: str, title: str, url: str = None) -> dict:
    """
    Check whether a similar vault item already exists.
    Returns {"duplicate": False} or {"duplicate": True, "path": str, "name": str}.

    This is the title-or-url check: it is what save_asset refuses on, and what
    the agent can call before drafting content. A note save (save/propose_save)
    refuses only on an identical source_url; a title-only similarity is saved
    with a `duplicate` review item, not refused.
    """
    registry = get_registry(_vault_root())
    if type not in registry.type_names():
        raise ValueError(
            f"Unknown type: {type!r}. Must be one of: {sorted(registry.type_names())}"
        )
    dup = _check_duplicate(_vault_root(), title, url)
    if dup:
        return {"duplicate": True, "path": str(dup), "name": dup.name}
    return {"duplicate": False}


def get(path: str, commit: Optional[str] = None) -> str:
    """
    Read a vault file. Accepts an absolute path, a path relative to vault_root,
    or an 8-character hex UID.
    With `commit`, returns the file as it was right after that commit (no asset
    content is appended); the file may since have changed or been deleted.
    Raises FileNotFoundError if the file does not exist.
    When the node has has_asset: true, asset content is appended inline (text files
    under the size threshold) or as a path reference (binary/large files).
    """
    if commit is not None:
        return _through_paths(path, lambda p: vault_history.show(_vault_root(), commit, p))
    p = _resolve_vault_path(path)
    if not p.exists():
        raise FileNotFoundError(f"Vault file not found: {p}")

    text = p.read_text(encoding="utf-8")

    fm, _ = load_frontmatter(text)
    if fm:
        uid = fm.get("uid")
        has_asset = fm.get("has_asset")
        if uid and isinstance(has_asset, list) and has_asset:
            resolved = None
            last_err = None
            for variant in has_asset:
                if not isinstance(variant, dict):
                    continue
                for loc in variant.get("locations", []):
                    if not isinstance(loc, dict):
                        continue
                    try:
                        resolved = dispatch_resolve(loc, _loci_root())
                        break
                    except (FileNotFoundError, ValueError) as e:
                        last_err = e
                if resolved:
                    break
            if resolved:
                size = resolved["size_bytes"]
                mime = resolved["mime_type"]
                apath = resolved["path"]
                if size <= ar.SIZE_THRESHOLD_BYTES and mime.startswith("text/"):
                    content = Path(apath).read_text(encoding="utf-8", errors="replace")
                    text += (
                        f"\n\n---\nasset_path: {apath}\n"
                        f"asset_mime_type: {mime}\n"
                        f"asset_size_bytes: {size}\n---\n\n"
                        f"{content}"
                    )
                else:
                    text += (
                        f"\n\nasset_path: {apath}\n"
                        f"asset_mime_type: {mime}\n"
                        f"asset_size_bytes: {size}"
                    )
            else:
                err_msg = str(last_err) if last_err else "no locations defined"
                text += f"\n\nasset_content: null\nasset_error: {err_msg}"

    return text


def _context_char_limit(max_tokens: int) -> int:
    """Translate a rough token budget into a conservative text-size limit.

    This is a model-independent estimate (four characters per token), not a
    tokenizer guarantee. It is used only to choose between a full read and an
    outline, and to keep individual heading chunks bounded.
    """
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1:
        raise ValueError("max_tokens must be a positive integer")
    return max_tokens * 4


def _chunk_excerpt(text: str, limit: int = 180) -> str:
    """Return a compact preview, omitting a leading Markdown heading."""
    lines = text.strip().splitlines()
    if lines and re.match(r"^ {0,3}#{1,6}(?:[ \t]+|$)", lines[0]):
        lines = lines[1:]
    excerpt = " ".join(" ".join(lines).split())
    if len(excerpt) > limit:
        return excerpt[:limit].rstrip() + "…"
    return excerpt


def _node_context_text(text: str) -> tuple[dict, str]:
    """Return parsed frontmatter and body for a note read or history snapshot."""
    frontmatter, body = load_frontmatter(text)
    return frontmatter or {}, body


def _node_chunks(text: str, body: str, max_chars: int) -> list[dict]:
    """The chunking an outline and a chunk read must agree on."""
    chunks = split_markdown_sections(body, max_chars)
    if not chunks:
        # A node with no body at all (frontmatter only): chunk the file instead,
        # so the outline still offers something to read. Split the frontmatter
        # off first — its `---` fence must not be read as a setext underline.
        frontmatter_text, _ = split_frontmatter(text)
        chunks = split_markdown_sections(frontmatter_text or text, max_chars)
    return chunks


def _outline_hash(text: str, max_chars: int) -> str:
    """Identify an outline by its text *and* its budget.

    Chunk ids are positions in a split that depends on max_chars, so the same id
    means different text at a different budget. Folding the budget into the hash
    is what makes a chunk reference safe: a follow-up read with another
    max_tokens is refused rather than silently answered with the wrong section.
    """
    digest = hashlib.sha256()
    digest.update(f"{max_chars}\n".encode("utf-8"))
    digest.update(text.encode("utf-8"))
    return digest.hexdigest()


# How an outline page is sized. A descriptor costs its excerpt, its heading
# path, and about this many characters of ids, numbers and JSON keys — measured
# at ~85, rounded up so page_size does not over-allocate.
_DESCRIPTOR_OVERHEAD_CHARS = 110
# The floor: an outline that lists one chunk at a time, or describes it with
# nothing, is bounded but useless. Below this the budget cannot be honoured, so
# the outline spends up to this much and the docstring says so.
_MIN_PAGE_CHUNKS = 8
_MIN_HEADING_CHARS = 24
_MIN_EXCERPT_CHARS = 40
_MAX_EXCERPT_CHARS = 180
# Deep nesting multiplies a descriptor's cost, so a path keeps its last levels
# (the ones that locate the chunk) and elides the rest.
_MAX_PATH_DEPTH = 3
OUTLINE_FLOOR_CHARS = _MIN_PAGE_CHUNKS * (
    _DESCRIPTOR_OVERHEAD_CHARS + _MIN_HEADING_CHARS + _MIN_EXCERPT_CHARS
) + 600     # + the node's own fields: uid, title, summary, hash, counters


def _elide(text: str, limit: int) -> str:
    """Shorten to limit characters, marking that something was cut."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[:max(1, limit - 1)].rstrip() + "…"


def _outline_heading_path(heading_path: list, limit: int) -> list:
    """A heading path bounded in both depth and width.

    An unbounded path is the one descriptor field no excerpt limit touches: a
    note with long titles, or six levels of nesting, otherwise produces an
    outline many times the budget it was asked for.
    """
    path = list(heading_path)
    if len(path) > _MAX_PATH_DEPTH:
        path = ["…"] + path[-_MAX_PATH_DEPTH:]
    if not path:
        return path
    share = max(1, limit // len(path))
    return [_elide(part, share) for part in path]


def get_context(
    path: str,
    max_tokens: int = 4000,
    commit: Optional[str] = None,
    chunk_offset: int = 0,
) -> dict:
    """Read a node in full when small, or return its summary and chunk outline.

    Token counts are approximate (characters divided by four), independent of
    any particular model tokenizer. An outline describes heading-aware chunks
    with short excerpts; read selected content with get_chunk(), passing back
    `outline_hash` and the same `max_tokens`.

    The outline is paged and every descriptor is bounded, so a heading-dense
    note cannot flood the context this exists to protect: `chunks_total` counts
    every chunk and `next_chunk_offset` (None on the last page) asks for the
    rest. The outline fits `max_tokens` except for a floor of about
    OUTLINE_FLOOR_CHARS characters — below that a page would describe its chunks
    with nothing and be useless, so the floor wins over the budget.
    """
    max_chars = _context_char_limit(max_tokens)
    if not isinstance(chunk_offset, int) or isinstance(chunk_offset, bool) or chunk_offset < 0:
        raise ValueError("chunk_offset must be a non-negative integer")
    text = get(path, commit)
    frontmatter, body = _node_context_text(text)
    result = {
        "mode": "full" if len(text) <= max_chars else "outline",
        "uid": frontmatter.get("uid"),
        "title": frontmatter.get("title", ""),
        "summary": frontmatter.get("summary", ""),
        "size_chars": len(text),
        "estimated_tokens": _estimated_tokens(text),
        "max_tokens": max_tokens,
    }
    if result["mode"] == "full":
        result["content"] = text
        return result

    chunks = _node_chunks(text, body, max_chars)
    if chunk_offset and chunk_offset >= len(chunks):
        raise ValueError(
            f"chunk_offset {chunk_offset} is past the last chunk "
            f"({len(chunks)} in total); read the outline from 0 again"
        )
    # Split the budget between how many chunks a page lists and how much each
    # descriptor may say, so neither axis can grow without the other shrinking.
    page_size = max(_MIN_PAGE_CHUNKS, max_chars // (_DESCRIPTOR_OVERHEAD_CHARS * 2))
    share = max(0, max_chars // page_size - _DESCRIPTOR_OVERHEAD_CHARS)
    heading_limit = max(_MIN_HEADING_CHARS, share // 3)
    excerpt_limit = min(_MAX_EXCERPT_CHARS, max(_MIN_EXCERPT_CHARS, share - heading_limit))
    page = chunks[chunk_offset:chunk_offset + page_size]
    next_offset = chunk_offset + len(page)
    result["outline_hash"] = _outline_hash(text, max_chars)
    result["chunks_total"] = len(chunks)
    result["chunk_offset"] = chunk_offset
    result["next_chunk_offset"] = next_offset if next_offset < len(chunks) else None
    result["chunks"] = [
        {
            "id": chunk["id"],
            "heading_path": _outline_heading_path(chunk["heading_path"], heading_limit),
            "part": chunk["part"],
            "parts": chunk["parts"],
            "estimated_tokens": chunk["estimated_tokens"],
            "excerpt": _chunk_excerpt(chunk["text"], excerpt_limit),
        }
        for chunk in page
    ]
    return result


def get_chunk(
    path: str,
    chunk_id: str,
    outline_hash: str,
    max_tokens: int = 4000,
    commit: Optional[str] = None,
) -> dict:
    """Read one chunk named by an outline, refusing a stale outline reference.

    `outline_hash` covers both the node text and the outline's budget, so a
    changed node *or* a max_tokens that differs from the outline's is refused —
    the chunk id would otherwise point at a different section.
    """
    max_chars = _context_char_limit(max_tokens)
    text = get(path, commit)
    if _outline_hash(text, max_chars) != outline_hash:
        raise ValueError(
            "Outline is stale: the node changed, or max_tokens differs from the "
            "outline's. Call read_vault_context again and use its outline_hash."
        )

    frontmatter, body = _node_context_text(text)
    for chunk in _node_chunks(text, body, max_chars):
        if chunk["id"] == chunk_id:
            return {
                "chunk_id": chunk_id,
                "uid": frontmatter.get("uid"),
                "title": frontmatter.get("title", ""),
                "summary": frontmatter.get("summary", ""),
                "heading_path": chunk["heading_path"],
                "part": chunk["part"],
                "parts": chunk["parts"],
                "estimated_tokens": chunk["estimated_tokens"],
                "content": chunk["text"],
            }
    raise ValueError(f"Unknown chunk id for this node: {chunk_id}")


def resolve_asset(uid: str, format: str = None) -> dict:
    """
    Resolve an asset UID to its file path and metadata.
    Returns {path, mime_type, format, size_bytes}.
    """
    vault_root = _vault_root()
    loci_root = _loci_root()

    g = graph.get(vault_root)
    if not g.has_node(uid):
        raise FileNotFoundError(f"No vault node for asset UID: {uid}")
    node_path = g.nodes[uid].get("path")
    if not node_path:
        raise FileNotFoundError(f"No file path in vault node: {uid}")

    text = Path(node_path).read_text(encoding="utf-8")
    fm, _ = load_frontmatter(text)
    if fm is None:
        raise FileNotFoundError(f"No valid frontmatter in vault node: {node_path}")
    has_asset = fm.get("has_asset")

    if not isinstance(has_asset, list) or not has_asset:
        raise FileNotFoundError(f"Node {uid} has no asset locations")

    if format:
        variant = next(
            (v for v in has_asset if isinstance(v, dict) and v.get("format") == format),
            None,
        )
        if variant is None:
            raise ValueError(f"No {format!r} format for asset {uid}")
    else:
        variant = next(
            (v for v in has_asset if isinstance(v, dict) and v.get("primary")),
            next((v for v in has_asset if isinstance(v, dict)), None),
        )
        if variant is None:
            raise FileNotFoundError(f"Node {uid} has no valid asset variants")

    failed = []
    for loc in variant.get("locations", []):
        if not isinstance(loc, dict):
            continue
        try:
            result = dispatch_resolve(loc, loci_root)
            return {
                "path": result["path"],
                "mime_type": result["mime_type"],
                "format": variant.get("format"),
                "size_bytes": result["size_bytes"],
            }
        except (FileNotFoundError, ValueError) as e:
            failed.append(str(e))

    raise FileNotFoundError(f"Asset {uid} not reachable. Tried: {failed}")


def find_unregistered_assets() -> list:
    """Return relative paths of files in assets/ with no vault node has_asset local location."""
    loci_root = _loci_root()
    vault_root = _vault_root()
    ad = loci_root / "assets"
    if not ad.exists():
        return []

    registered: set[str] = set()
    for vf in vault_root.glob("*.md"):
        if is_appledouble(vf):
            continue
        try:
            fm, _ = load_frontmatter(vf.read_text(encoding="utf-8"))
            if fm is None:
                continue
            has_asset = fm.get("has_asset")
            if not isinstance(has_asset, list):
                continue
            for variant in has_asset:
                if not isinstance(variant, dict):
                    continue
                for loc in variant.get("locations", []):
                    if not isinstance(loc, dict) or loc.get("scheme") != "local":
                        continue
                    raw = loc.get("path", "")
                    if not raw:
                        continue
                    p = Path(raw)
                    if p.is_absolute():
                        try:
                            raw = p.relative_to(loci_root).as_posix()    # frontmatter paths use /
                        except ValueError:
                            pass
                    registered.add(raw.replace("\\", "/"))   # nodes written on Windows by older versions
        except Exception:
            continue

    return [
        f"assets/{f.name}"
        for f in sorted(ad.iterdir())
        if f.is_file()
        and not f.name.startswith(".")
        and f"assets/{f.name}" not in registered
    ]


@_serialized
def save_asset(
    format: str,
    mime_type: str,
    title: str,
    content: bytes = None,
    source_path: str = None,
    summary: str = None,
    tags: list = None,
    domains: list = None,
    relations: list = None,
    node_type: str = "document",
    subtype: str = None,
    author: str = None,
    published_at: str = None,
    language: str = None,
    allow_duplicate: bool = False,
) -> dict:
    """
    Save a new asset with its vault proxy node using the crash-safe write sequence.
    Returns {uid, asset_path, vault_path}.

    Refuses on a title or source_url match (the title-or-url check
    `check_duplicate` uses), unlike note `save`/`write_vault`, which refuses
    only on an identical `source_url` and saves a title-only match with a
    `duplicate` review item. Returns {duplicate: True, uid, path, name} before
    anything touches disk. Pass allow_duplicate=True once the user has chosen
    to save a second copy anyway.

    Provide either content (bytes) or source_path — not both.

    Args:
        content: Raw file bytes.
        source_path: Absolute path to a file on disk; bytes are read here.
        node_type: Vault node type for the proxy node ('document' or 'asset').
        subtype: For asset nodes — subtype field (e.g. 'book').
        author: Author name (included in extra_fields for asset nodes).
        published_at: Publication date string.
        language: ISO 639-1 language code.
    """
    if content is None and source_path is None:
        raise ValueError("Provide either content or source_path.")
    if content is not None and source_path is not None:
        raise ValueError("Provide either content or source_path, not both.")
    if not allow_duplicate:
        refusal = _refuse_duplicate(title, None, "save_asset")
        if refusal:
            return refusal
    if content is None:
        if not Path(source_path).is_absolute():
            raise ValueError("source_path must be an absolute path.")
        content = Path(source_path).read_bytes()
    from loci.tools.write_file import free_filename

    uid = _generate_uid()
    loci_root = _loci_root()
    vault_root = _vault_root()

    asset_rel_path = f"assets/{uid}.{format}"
    asset_final = loci_root / asset_rel_path
    asset_tmp = ar.assets_dir(loci_root) / f".{uid}.{format}.tmp"

    # The same choice _write_item makes below. Under allow_duplicate the title's
    # plain filename is taken, and recovery decides whether the proxy node was
    # written by checking this path — recording the first node's file would
    # make it skip the write and leave the asset with no node.
    vault_path = vault_root / free_filename(vault_root, title)

    has_asset_list = [
        {
            "format": format,
            "mime_type": mime_type,
            "primary": True,
            "locations": [{"scheme": "local", "path": asset_rel_path}],
        }
    ]

    # A document without a stated subtype is a note. Decide once, so the file,
    # the graph index, and the recovery intent all say the same thing.
    effective_subtype = subtype or ("note" if node_type == "document" else "")

    # The proxy node's frontmatter is fixed here, before the intent is written,
    # so that crash recovery (mcp_server._write_vault_proxy) can write the very
    # same node rather than reconstruct it from a subset of the arguments.
    extra_fields: dict = {"uid": uid, "has_asset": has_asset_list, "status": "evergreen"}
    if effective_subtype:
        extra_fields["subtype"] = effective_subtype
    if node_type == "asset":
        extra_fields["storage"] = "digital"
    if author:
        extra_fields["author"] = author
    if published_at:
        extra_fields["published_at"] = published_at
    if language:
        extra_fields["language"] = language

    vault_node = {
        "type": node_type,
        "title": title,
        "summary": summary,
        "tags": tags or [],
        "domains": domains or [],
        "relations": relations or [],
        "has_asset": has_asset_list,
        "subtype": effective_subtype,
        "extra_fields": extra_fields,
    }

    index = _name_index(bool(tags))   # before any write: see _name_index
    ar.assets_dir(loci_root).mkdir(parents=True, exist_ok=True)
    ar.pending_dir(loci_root).mkdir(parents=True, exist_ok=True)

    # Step 1: Write intent file
    intent_path = ar.write_intent(
        loci_root, uid, format, mime_type,
        str(asset_tmp), asset_rel_path, str(vault_path), vault_node,
    )

    # Steps 2+3: Stage to tmp, rename to final (atomic)
    asset_tmp.write_bytes(content)
    asset_tmp.rename(asset_final)

    # Step 6: Write vault proxy node
    with contextlib.redirect_stdout(io.StringIO()):
        result = _write_item(
            type=node_type,
            title=title,
            body=f"# {title}\n",
            tags=tags,
            domains=domains,
            summary=summary,
            relations=relations,
            extra_fields=extra_fields,
            skip_duplicate_check=True,
        )
    if "errors" in result:
        raise ValueError("; ".join(result["errors"]))
    graph.index_node(
        uid,
        type=node_type,
        title=title,
        tags=tag_hygiene.as_tag_list(tags),
        domains=domains or [],
        summary=summary or "",
        state="active",
        subtype=effective_subtype,
        needs_user_review=[],
        path=result["path"],
    )
    graph.index_edges(uid, relations or [])

    # Step 7: Delete intent file
    intent_path.unlink()
    commit_into: dict = {}
    _record(f"Add {node_type}: {title} ({uid})", result["path"], into=commit_into)
    graph.mark_fresh(_vault_root())

    out = {"uid": uid, "asset_path": str(asset_final), "vault_path": result["path"]}
    out.update(commit_into)
    _attach_tag_warnings(out, index, tags, node_type, effective_subtype, uid, relations)
    return out


# ---------------------------------------------------------------------------
# Inbox API
# ---------------------------------------------------------------------------

def _leftover_warning(stage_root: Path) -> dict | None:
    """A warning when the old inbox folder still holds files."""
    leftovers = legacy_leftovers(stage_root)
    if not leftovers:
        return None
    return {
        "path": f"{LEGACY_INBOX_DIR}/",
        "error": f"Not read: {len(leftovers)} item(s) are still in the old folder. "
                 f"Move them to {stage_root.name}/.",
    }


def scan_inbox() -> dict:
    """
    Scan loci-inbox/, classify files, write .inbox-plan.yaml.
    Returns plan summary.

    Classification: ebooks and PDFs are always "file" (copied as asset nodes);
    text documents and articles are "content" when 1 MiB or smaller, and "file"
    otherwise. Files over ~1MB are opaque assets, not text to extract, so they
    route through execute_inbox_file_batch rather than get_inbox_content_batch.
    """
    from loci.tools.inbox_scanner import scan_stage
    from loci.tools.inbox_plan import write_plan

    stage_root = _stage_root()
    vault_root = _vault_root()

    scan_result = scan_stage(stage_root)
    items = scan_result["items"]
    summary = scan_result["summary"]
    extraction_warnings = scan_result["extraction_warnings"]
    leftover = _leftover_warning(stage_root)
    if leftover:
        extraction_warnings.append(leftover)

    plan = write_plan(stage_root, vault_root, items)

    result = {
        "status": "pending",
        "total_files": summary["total_files"],
        "total_content": summary["total_content"],
        "runs_estimated": summary["runs_estimated"],
        "plan_path": str(stage_root / ".inbox-plan.yaml"),
    }
    if extraction_warnings:
        result["extraction_warnings"] = extraction_warnings
    return result


def get_inbox_plan() -> dict:
    """
    Return current plan dict, or {'status': 'no-plan'} if none exists.
    """
    from loci.tools.inbox_plan import read_plan, get_pending_batch

    stage_root = _stage_root()
    plan = read_plan(stage_root)
    leftover = _leftover_warning(stage_root)
    extra = {"extraction_warnings": [leftover]} if leftover else {}
    if plan is None:
        return {"status": "no-plan", **extra}

    budget = plan.get("budget_per_run", {})
    file_batch = get_pending_batch(plan, "file", budget.get("files", 50))
    content_batch = get_pending_batch(plan, "content", budget.get("content", 10))

    return {
        "status": plan.get("status"),
        "budget_per_run": budget,
        "progress": plan.get("progress"),
        "next_file_items": file_batch[:3],   # preview only
        "next_content_items": content_batch[:3],  # preview only
        **extra,
    }


def approve_inbox_plan() -> dict:
    """
    Set plan status to approved.
    Raises ValueError if no plan or already in-progress/done.
    """
    from loci.tools.inbox_plan import approve_plan

    stage_root = _stage_root()
    return approve_plan(stage_root)


def execute_inbox_file_batch() -> dict:
    """
    Process next file-category batch from approved plan.
    For each item: read file from the inbox, save as asset node, delete the inbox file,
    update plan item to done.

    An item whose title already exists in the vault is parked as `duplicate`
    (inbox file kept, nothing written) unless the plan item carries
    `allow_duplicate: true`; the caller re-queues it with update_inbox_item.
    Returns {processed: [...], failed: [...], duplicates: [...], remaining: int}.
    """
    from loci.tools.inbox_plan import read_plan, get_pending_batch, update_item_status

    stage_root = _stage_root()
    vault_root = _vault_root()

    plan = read_plan(stage_root)
    if plan is None:
        raise ValueError("No plan file found. Run scan_inbox first.")
    if plan.get("status") not in ("approved", "in-progress"):
        raise ValueError(
            f"Plan is not approved. Current status: {plan.get('status')!r}. "
            "Call approve_inbox_plan() first."
        )

    budget = plan.get("budget_per_run", {}).get("files", 50)
    batch = get_pending_batch(plan, "file", budget)

    # Check if a "Library" topic node exists
    library_uid = None
    try:
        results = graph.search("Library")
        for node in results:
            if node.get("type") == "topic" and node.get("title", "").strip() == "Library":
                library_uid = node.get("uid")
                break
    except Exception:
        pass

    processed = []
    failed = []
    duplicates = []

    for item in batch:
        item_path = item.get("path", "")
        file_path = stage_root / item_path

        try:
            if not file_path.exists():
                raise FileNotFoundError(f"Inbox file not found: {file_path}")

            content = file_path.read_bytes()
            title = item.get("title", file_path.stem)

            # The subtype already says what the file is; repeating it as a
            # tag is what tag-repeats-type warns about.
            tags = []
            domains = ["personal-library"]

            relations = []
            if library_uid:
                relations = [{"uid": library_uid, "type": "belongs-to"}]

            # The plan does not run a duplicate check, so approving it is not
            # consent to a second copy. A refusal parks the item rather than
            # failing it, and the per-item flag is the "save anyway".
            result = save_asset(
                content=content,
                format=item["format"],
                mime_type=item["mime_type"],
                title=title,
                node_type="asset",
                subtype=item.get("subtype", "book"),
                author=item.get("author"),
                language=item.get("language"),
                tags=tags,
                domains=domains,
                relations=relations,
                allow_duplicate=bool(item.get("allow_duplicate")),
            )

            if result.get("duplicate"):
                existing = {"existing_uid": result["uid"], "existing_path": result["path"], "existing_name": result["name"]}
                update_item_status(stage_root, item_path, "duplicate", existing)
                duplicates.append({"path": item_path, "title": title, **existing})
                continue

            update_item_status(
                stage_root,
                item_path,
                "done",
                {"uid": result["uid"], "vault_path": result["vault_path"], "asset_path": result["asset_path"]},
            )
            # Delete the inbox file after plan is updated; if unlink fails the
            # item is already marked done so a retry won't re-process it.
            try:
                file_path.unlink()
            except OSError:
                pass
            entry = {"path": item_path, "uid": result["uid"], "title": title}
            if result.get("tag_warnings"):
                entry["tag_warnings"] = result["tag_warnings"]
            processed.append(entry)

        except Exception as e:
            try:
                update_item_status(stage_root, item_path, "failed", {"error": str(e)})
            except Exception:
                pass
            failed.append({"path": item_path, "error": str(e)})

    # Count remaining
    plan = read_plan(stage_root)
    remaining = plan["progress"]["files"]["pending"] if plan else 0

    return {"processed": processed, "failed": failed, "duplicates": duplicates, "remaining": remaining}


def get_inbox_content_batch() -> dict:
    """
    Return next content-category batch for Claude to process.
    Reads each file's content (text files only).
    Does NOT update plan status.
    Returns {items: [...], remaining: int}.
    """
    from loci.tools.inbox_plan import read_plan, get_pending_batch

    stage_root = _stage_root()

    plan = read_plan(stage_root)
    if plan is None:
        raise ValueError("No plan file found. Run scan_inbox first.")
    if plan.get("status") not in ("approved", "in-progress"):
        raise ValueError(
            f"Plan is not approved. Current status: {plan.get('status')!r}. "
            "Call approve_inbox_plan() first."
        )

    budget = plan.get("budget_per_run", {}).get("content", 10)
    batch = get_pending_batch(plan, "content", budget)

    items_with_content = []
    for item in batch:
        item_path = item.get("path", "")
        file_path = stage_root / item_path

        item_copy = dict(item)
        try:
            if file_path.exists():
                item_copy["content"] = file_path.read_text(encoding="utf-8", errors="replace")
            else:
                item_copy["content"] = None
                item_copy["content_error"] = f"File not found: {file_path}"
        except Exception as e:
            item_copy["content"] = None
            item_copy["content_error"] = str(e)

        items_with_content.append(item_copy)

    remaining = plan["progress"]["content"]["pending"]

    return {"items": items_with_content, "remaining": remaining}


def update_inbox_item(path: str, status: str, uid: str = None, allow_duplicate: bool = None) -> dict:
    """
    Update a plan item's status. Content items: after Claude processes one.
    File items parked as `duplicate`: status="skipped" drops the item;
    status="pending" with allow_duplicate=True re-queues it for the next file
    batch, which then saves a second copy.
    """
    from loci.tools.inbox_plan import update_item_status, read_plan

    stage_root = _stage_root()
    result_data = {"uid": uid} if uid else None
    update_item_status(stage_root, path, status, result_data, allow_duplicate=allow_duplicate)

    plan = read_plan(stage_root)
    return {
        "updated": True,
        "path": path,
        "status": status,
        "progress": plan.get("progress") if plan else None,
    }


def list_items(type: str = None) -> dict:
    """
    List items in the vault, optionally filtered by type.
    Reads frontmatter from each file to determine type.
    Returns {type_name: [filename, ...], ...}.
    """
    vault_root = _vault_root()
    result: dict = {}
    for path in sorted(vault_root.glob("*.md")):
        if node_merge.is_conflicted_copy(path) or is_appledouble(path):
            continue    # a sync tool's copy of a node, or macOS's `._` companion: not a node
        fm, _ = load_frontmatter(path.read_text(encoding="utf-8"))
        if fm is None:
            continue
        node_type = fm.get("type")
        if not node_type:
            continue
        if type and node_type != type:
            continue
        result.setdefault(node_type, []).append(path.name)
    return result


def _rewrite_yaml_entries(path: Path, list_key: str, change) -> None:
    """Rewrite a YAML list file, preserving the comment header.
    `change` receives the entry list and returns the new one.
    Assumes all leading comment/blank lines form the header; inline comments are not preserved."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    header_end = 0
    for i, line in enumerate(lines):
        if line.startswith("#") or not line.strip():
            header_end = i + 1
        else:
            break
    header = "".join(lines[:header_end])
    data = yaml.safe_load(text) or {list_key: []}
    entries = change(list(data.get(list_key) or []))
    dumped = yaml.dump(
        {list_key: entries},
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    )
    fs_retry.write_utf8(path, header + dumped)


def _append_yaml_entry(path: Path, list_key: str, entry: dict) -> None:
    """Append an entry to a YAML list file, preserving the comment header."""
    _rewrite_yaml_entries(path, list_key, lambda entries: entries + [entry])


@_serialized
def define_type(
    name: str,
    extends: str,
    description: str,
    fields: list[dict] = None,
) -> dict:
    """
    Validate and append a new user-defined type to ontology-user.yaml.
    Returns {"defined": True, "name": str, "extends": str} on success,
    or {"defined": False, "errors": [...]} on validation failure.
    """
    from loci.tools.type_registry import reset_registry
    vault_root = _vault_root()
    result = get_registry(vault_root).validate_user_type(name, extends, fields)
    if not result["valid"]:
        return {"defined": False, "errors": result["errors"]}

    user_path = vault_root / "meta" / "ontology-user.yaml"
    _before_write(user_path)
    if not user_path.exists():
        raise FileNotFoundError(f"User ontology not found: {user_path}")

    entry: dict = {"name": name, "extends": extends, "description": description}
    if fields:
        field_list = [
            {k: v for k, v in {
                "name": f["name"],
                "type": f.get("type", "string"),
                "values": f.get("values"),
            }.items() if v is not None}
            for f in fields
        ]
        if field_list:
            entry["fields"] = {"optional": field_list}

    _append_yaml_entry(user_path, "types", entry)
    reset_registry()
    _record(f"Define type: {name}", user_path)
    return {"defined": True, "name": name, "extends": extends}


@_serialized
def define_relation(
    name: str,
    description: str,
    group: str = "",
    inverse_of: str = None,
    symmetric: bool = False,
) -> dict:
    """
    Validate and append a new user-defined relation to relation-dictionary-user.yaml.
    A relation must name an inverse or be symmetric (lint checks this). When inverse_of
    names a user relation that has neither, that relation is updated to name this one back.
    Returns {"defined": True, "name": str, "warnings": [...]} on success,
    or {"defined": False, "errors": [...], "warnings": [...]} on failure.
    """
    from loci.tools.relation_registry import reset_relation_registry
    vault_root = _vault_root()
    registry = get_relation_registry(vault_root)
    result = registry.validate_user_relation(
        name, group=group, description=description, inverse_of=inverse_of
    )
    if symmetric and inverse_of:
        result["errors"].append("a relation cannot be both 'symmetric' and have 'inverse_of'")
        result["valid"] = False
    if not result["valid"]:
        return {"defined": False, "errors": result["errors"], "warnings": result["warnings"]}

    user_path = vault_root / "meta" / "relation-dictionary-user.yaml"
    _before_write(user_path)
    if not user_path.exists():
        raise FileNotFoundError(f"User relation dictionary not found: {user_path}")

    entry: dict = {"name": name, "description": description}
    if group:
        entry["group"] = group
    if inverse_of:
        entry["inverse_of"] = inverse_of
    if symmetric:
        entry["symmetric"] = True

    # Name this relation on its inverse when that is a user relation with no inverse yet.
    other = registry.get(inverse_of) if inverse_of else None
    back_ref = (
        other is not None
        and not other.inverse_of
        and not other.symmetric
        and not registry.is_canonical(inverse_of)
    )

    def add_entry(entries: list) -> list:
        if back_ref:
            for e in entries:
                if e.get("name") == inverse_of:
                    e["inverse_of"] = name
        return entries + [entry]

    _rewrite_yaml_entries(user_path, "relations", add_entry)
    reset_relation_registry()
    _record(f"Define relation: {name}", user_path)
    return {"defined": True, "name": name, "warnings": result["warnings"]}


def history_status() -> dict:
    """
    {state, detail} for the vault's change history: 'on', 'ready' (the first
    write starts it), 'off' or 'error' (the last write could not be recorded).
    Shown in the MCP startup notice and by /api/health.
    """
    return vault_history.status(_vault_root())


def conflicted_copies() -> list:
    """
    The "(conflicted copy …)" notes a sync tool left in the vault, each with what
    resolving it would do (see node_merge.describe). Empty when there are none.
    A copy that cannot be read is listed with kind "error" and the reason.
    """
    root = _vault_root()
    out = []
    for copy in node_merge.conflicted_copies(root):
        try:
            out.append(node_merge.describe(root, copy.name))
        except Exception as e:      # one unreadable copy must not hide the others
            if not isinstance(e, (node_merge.MergeError, ValueError, OSError, yaml.YAMLError)):
                log.warning("describing %s failed: %s", copy.name, e)
            out.append({"copy": copy.name, "original": node_merge.original_name(copy.name),
                        "kind": "error", "detail": str(e)})
    return out


@_serialized
def fix_duplicate_uid(path: str) -> dict:
    """
    Give a note a new uid because another, older note already holds its uid (a
    file dropped in by hand with a copied header). Call it only after the user
    agrees: it changes the file. Relations that point at the old uid mean the
    older node, so none of them is rewritten.
    Raises ValueError when the path is outside the vault or is a folder, when the
    file is not a readable note (not text, no frontmatter or invalid YAML, no uid),
    or when it is not the newer holder of a shared uid.
    Returns {path, old_uid, new_uid, commit}.
    """
    root = _vault_root()
    p = Path(path)
    p = p if p.is_absolute() else root / p
    if not p.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"{p.name} is outside the vault; nothing was changed.")
    if p.is_dir():
        raise ValueError(f"{p.name} is a folder, not a note; nothing was changed.")
    if not p.is_file():
        raise FileNotFoundError(f"Vault file not found: {p}")
    # Only a node the linter can flag: the same rule find_uid and the linter use.
    if (p.suffix != ".md" or p.parent.name in NON_NODE_DIRS
            or node_merge.is_conflicted_copy(p)):
        raise ValueError(f"{p.name} is not a note that can hold a uid; nothing was changed.")
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"{p.name} is not a text note; nothing was changed.") from e
    fm, _ = load_frontmatter(text)
    if fm is None:
        raise ValueError(f"{p.name} has no readable frontmatter (it is missing, not closed, not valid YAML, or not a mapping); "
                         "nothing was changed.")
    old = str(fm.get("uid") or "")
    if not old:
        raise ValueError(f"{p.name} has no uid in its frontmatter; nothing was changed.")
    elder = find_uid(root, old)
    if elder is None or elder.resolve() == p.resolve():
        raise ValueError(f"{p.name} is not the newer holder of a shared uid; nothing was changed.")
    new = _generate_uid()
    while find_uid(root, new):
        new = _generate_uid()
    header, _ = split_frontmatter(text)
    start = text.index(header)
    fixed = re.sub(r"(?m)^uid:.*$", f"uid: {new}", header, count=1)
    if fixed == header:     # the key is written in a form the line match does not know
        raise ValueError(f"{p.name} has no plain `uid:` line to change; nothing was changed.")
    out = {"path": str(p), "old_uid": old, "new_uid": new}
    _before_write(p)
    _apply_files({p: (text[:start] + fixed + text[start + len(header):]).encode("utf-8")},
                 f"New uid {new} for {p.name}: {old} belongs to an older node", out)
    _reindex_quietly(p)
    return out


def conflict_count() -> int:
    """How many conflicted copies the vault holds. A directory listing, cheap enough for /api/health."""
    return len(node_merge.conflicted_copies(_vault_root()))


@_serialized
def resolve_conflicted_copy(copy: str, choices: list = None, token: str = None) -> dict:
    """
    Merge a conflicted copy into the note it came from and delete the copy, as one
    recorded change. `choices` holds "a" (the kept file) or "b" (the copy) for each
    clash `conflicted_copies` listed for it, in order; only a `conflict` takes them.
    `token` is required: the one `conflicted_copies` listed. The merge is refused if
    either file has changed since. Raises node_merge.MergeError.
    """
    return node_merge.resolve(_vault_root(), copy, choices, token)


@_serialized
def resolve_review_item(path: str, item: dict, user_confirmed: bool = False) -> dict:
    """
    Remove one review item from a note's `needs_user_review` list, as a single
    recorded change (history_vault shows it; undo_last_vault_change undoes it).

    `item` is a dict identifying the item to remove, in the same shape a note's
    `needs_user_review` list holds (keys such as `item`, `uid`, `reason`,
    `added`). The resolver matches by VALUE, not position: it canonicalizes the
    passed item to a key — (item kind, uid, reason, date-only `added`) — and
    removes the first stored item whose key equals it. `added` is compared by
    date only (`str(value)[:10]`), so time and timezone are ignored; pass the
    item exactly as the note stores it (or re-read the note first), and a
    no-match refuses with a prompt to re-read.

    This is the canonical resolver for the review field: later PRs call it once
    the user has acted on an item — accepted a suggested relation, resolved a
    duplicate, completed a task, or reviewed a node. It removes exactly one
    item and deletes the `needs_user_review` field entirely when the list
    becomes empty.

    Raises ValueError unless user_confirmed=True (nothing is written without the
    user's yes), when the stored `needs_user_review` is not a list, or when no
    stored item matches `item`. Raises FileNotFoundError when there is no such
    note. Returns {path, uid, removed, remaining, commit}.
    """
    if not user_confirmed:
        raise ValueError(
            "Ask the user first. Show them the review item, then call again "
            "with user_confirmed=True once they agree. Nothing was changed."
        )
    p = _resolve_vault_path(path)
    if not p.exists():
        raise FileNotFoundError(f"Vault file not found: {p}")
    if p.is_dir():
        raise ValueError(f"{p.name} is a folder, not a note; nothing was changed.")
    text = p.read_text(encoding="utf-8")
    fm, body = load_frontmatter(text)
    if fm is None:
        raise ValueError(
            f"{p.name} has no readable frontmatter (it is missing, not closed, "
            "not valid YAML, or not a mapping); nothing was changed."
        )
    uid = str(fm.get("uid") or "")
    stored = fm.get("needs_user_review")
    if stored is None:
        items = []
    elif isinstance(stored, list):
        items = list(stored)
    else:
        raise ValueError(
            f"{p.name}'s needs_user_review is not a list (it is a "
            f"{type(stored).__name__}); nothing was changed."
        )
    target = _review_item_key(item)
    for position, candidate in enumerate(items):
        if _review_item_key(candidate) == target:
            removed = items.pop(position)
            break
    else:
        raise ValueError(
            "No stored review item matches the item you passed. Re-read the note "
            "and pass the item exactly as it is stored. Nothing was changed."
        )
    if items:
        # Normalize any date/datetime an unquoted `added` parsed into, so the
        # items written back serialize cleanly (and to strings, not date objects).
        fm["needs_user_review"] = json_safe(items)
    else:
        fm.pop("needs_user_review", None)
    fm["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # yaml.safe_load converts datetime strings to Python datetime objects; convert
    # them back to strings so yaml.dump preserves the canonical format (see patch_item).
    for key, val in fm.items():
        if isinstance(val, datetime):
            fm[key] = val.strftime("%Y-%m-%dT%H:%M:%SZ")
    content = serialize_frontmatter(fm) + "\n" + body.lstrip("\n")
    out = {"path": str(p), "uid": uid, "removed": json_safe(removed), "remaining": len(items)}
    _before_write(p)
    _apply_files({p: content.encode("utf-8")},
                 f"Resolve review item on {p.name}", out)
    _reindex_quietly(p)
    return out


# ---------------------------------------------------------------------------
# Review list — the single source both the web page and the chat card read, and
# the answer-application logic they call. Part 2 of the agent-behaviors plan.
# ---------------------------------------------------------------------------

# The answer labels per review-item kind, in render order. The surface shows
# these and sends one back verbatim; for a relation the surface fills the
# "<type>" placeholder (with the target's type or name) before showing it.
# "Someone else" is a relation-only fourth answer: it opens the free-form box
# (not the candidate picker) and stores the typed name as an edit the daily run
# turns into a new entity and links.
REVIEW_ANSWERS = {
    "relation": ["Yes", "Another <type>", "Remove the link", "Someone else"],
    "duplicate": ["Keep both", "Merge"],
    "task": ["Yes, keep", "Edit", "Delete"],
    "node": ["Yes, it is this type", "Change type", "Delete"],
    # Derived, never stored on a note: offered for a closed note (done task,
    # finished reading log, ended event, …) that has been closed and untouched
    # for ARCHIVE_AFTER_DAYS and has no active parent task.
    "archive": ["Archive", "Keep"],
}

# The question each review-item kind asks, shown above the item's `reason`.
# A `task` item is a type-doubt on a task/project note, so it always asks the
# task/project question. A `node` item can sit on ANY note type (a task, a
# project, or something else the agent was unsure about), so its question is
# chosen by the note's type: a task/project keeps the task/project question,
# every other type asks the neutral one — see _node_question, which review_list
# selects per entry.
_TASK_PROJECT_QUESTION = "Do you want this task or project?"
_KEEP_NOTE_QUESTION = "Do you want to keep this note?"
REVIEW_QUESTIONS = {
    "relation": "What does it belong to?",
    "duplicate": "Do I already have it?",
    "task": _TASK_PROJECT_QUESTION,
    "node": _KEEP_NOTE_QUESTION,
    "archive": "Archive this completed item?",
}


def _node_question(note_type: str) -> str:
    """The question a `node` item asks, by the note's type: a task/project keeps
    the task/project question, every other type gets the neutral one (a `node`
    item can sit on an entity the agent was unsure about, not only a task)."""
    return _TASK_PROJECT_QUESTION if note_type in ("task", "project") else _KEEP_NOTE_QUESTION


# ---------------------------------------------------------------------------
# Archive review candidates — a derived kind, never stored in needs_user_review.
# A closed note untouched for ARCHIVE_AFTER_DAYS is offered for archiving on
# every review_list walk; it disappears once archived (or once it stops being
# closed). Nothing is written until the user answers "Archive".
# ---------------------------------------------------------------------------

ARCHIVE_AFTER_DAYS = 90

# Status values that mean the note is closed (no longer open work). Read from
# any status-ish field (`status`, `log_status`, `read_status`, …): every type
# with a lifecycle uses one of these values, while open states (active, paused,
# todo, in-progress, draft, evergreen) are not in the set.
ARCHIVE_CLOSED_STATUSES = {
    "done": "Done",
    "cancelled": "Cancelled",
    "duplicate": "Duplicate",
    "completed": "Completed",
    "abandoned": "Abandoned",
    "finished": "Finished",
}
# A parent task holding one of these values is still open work, so its closed
# children are not offered for archiving.
ARCHIVE_OPEN_PARENT_STATUSES = {"todo", "in-progress"}


def _status_values(fm: dict) -> list[str]:
    """Every non-empty value of a status-ish field (`status` or `*_status`),
    lowercased. A reading-log carries both `status: evergreen` (from
    `document`) and `read_status: finished`, and either one may be the
    lifecycle field that matters."""
    out = []
    for key, value in fm.items():
        if not isinstance(key, str) or not (key == "status" or key.endswith("_status")):
            continue
        if value is None:
            continue
        text = str(value).strip().lower()
        if text:
            out.append(text)
    return out


def _closed_label(fm: dict) -> Optional[str]:
    """The display word for a closed status (`Done`, `Finished`, …), or None."""
    for value in _status_values(fm):
        if value in ARCHIVE_CLOSED_STATUSES:
            return ARCHIVE_CLOSED_STATUSES[value]
    return None


def _parse_moment(value) -> Optional[datetime]:
    """A frontmatter date or datetime as an aware UTC datetime, or None.

    YAML turns an unquoted `2026-10-19` into a `date` and a quoted ISO string
    stays a `str`; both are accepted. A naive value (no offset) is UTC. A value
    that cannot be converted (unparseable, or a sentinel like year 9999 whose
    offset conversion overflows) is None, never an exception: one odd timestamp
    must not fail the whole review walk."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return moment.astimezone(timezone.utc)
    except (OverflowError, ValueError, OSError):
        return None


def _local_date(value) -> Optional[str]:
    """The calendar date as written on the note (the local date of a datetime
    with an offset, or the date itself), ISO YYYY-MM-DD, else None. Used for the
    displayed closure date so an end_at like 2026-09-01T22:00-07:00 reads
    2026-09-01, not the UTC date."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        head = value.strip()[:10]
        try:
            date.fromisoformat(head)
        except ValueError:
            return None
        return head
    return None


def _closed_moment(fm: dict, now: datetime) -> tuple[Optional[str], Optional[datetime], Optional[datetime], Optional[str]]:
    """(label, age anchor, shown moment, closed date) when the note is closed,
    else (None, None, None, None).

    Closed comes from its lifecycle: a status-ish field holding a terminal
    value (`Done`, `Finished`, …) closes the note, with `updated_at` as both
    the age anchor and the shown moment, and an open status (todo, in-progress,
    draft, evergreen, …) means it is not closed. Only a note with NO status-ish
    field is timeline-only — an event, say: once `end_at` (or `start_at` when
    it has no end) is in the past it is "Ended". Its age anchor is the later of
    `updated_at` and the timeline end, its shown moment the timeline end itself
    (an edit after the event does not change when it ended), and the closed
    date the local date written on the note. The status gate keeps a task/note
    that merely carries an ad-hoc start_at/end_at from being offered while it is
    still open."""
    statuses = _status_values(fm)
    updated = _parse_moment(fm.get("updated_at"))
    if statuses:
        label = _closed_label(fm)
        if label:
            return label, updated, updated, _local_date(fm.get("updated_at"))
        return None, None, None, None
    raw_end = fm.get("end_at")
    if raw_end is not None and str(raw_end).strip():
        # A present end_at decides: if it cannot be parsed the event is not
        # treated as ended (never fall back to start_at under a bad end date).
        end_field = raw_end
        end = _parse_moment(raw_end)
    else:
        end_field = fm.get("start_at")
        end = _parse_moment(end_field)
    if end is None or end > now:
        return None, None, None, None
    moments = [m for m in (updated, end) if m is not None]
    return "Ended", (max(moments) if moments else None), end, _local_date(end_field)


def _archive_candidate(uid: str, meta: dict, parents: dict, now: datetime) -> Optional[tuple[str, str, dict]]:
    """(reason, added date, archive info) when `uid` is a closed active note
    eligible for the archive review entry, else None.

    Eligible when closed and untouched for ARCHIVE_AFTER_DAYS (anchor
    `updated_at`, or the later of that and the timeline end for an event) and
    no parent task (via belongs-to / is-part-of, or the inverse parent-of /
    has-part) is still todo/in-progress. An active project, topic or entity
    parent does not block. The reason's date and day count are from the closed
    date (the timeline end for an event), not from a later edit."""
    info = meta.get(uid)
    if not info or info["state"] != "active":
        return None
    label, anchor = info["closed_label"], info["anchor"]
    if not label or anchor is None:
        return None
    if now - anchor < timedelta(days=ARCHIVE_AFTER_DAYS):
        return None
    for parent_uid in parents.get(uid, ()):
        parent = meta.get(parent_uid)
        if parent and parent["state"] == "active" and parent["open_work"]:
            return None
    shown = info.get("shown") or anchor
    days = (now - shown).days
    day_word = "day" if days == 1 else "days"
    closed_on = info.get("closed_on") or shown.date().isoformat()
    reason = f"{label} {closed_on} ({days} {day_word} ago)"
    return reason, closed_on, {"label": label, "date": closed_on, "days": days}


def _apply_archive_answer(answer: str, note_uids: list) -> dict:
    """Apply an `archive` review answer. The kind is derived — there is no
    stored `needs_user_review` item — so the answer applies to the notes
    themselves: "Archive" patches `state: archived` and `archived_at` on every
    note in one undoable commit; "Keep" writes nothing and the entry returns on
    the next review."""
    note_uids = list(dict.fromkeys(note_uids))
    if answer == "Keep":
        return {
            "kind": "archive",
            "answer": answer,
            "kept": True,
            "note_uids": list(note_uids),
        }
    now = datetime.now(timezone.utc)
    paths: dict = {}
    contents: dict = {}
    for uid in note_uids:
        p = _resolve_vault_path(uid)
        if not p.exists():
            raise FileNotFoundError(f"Vault file not found: {p}")
        if p.is_dir():
            raise ValueError(f"{p.name} is a folder, not a note; nothing was changed.")
        fm, body = _read_note(p)
        label, _, _, _ = _closed_moment(fm, now)
        if label is None:
            raise ValueError(
                f"Note {uid} is not a closed item (no terminal status and no ended "
                "timeline); nothing was changed."
            )
        if str(fm.get("state") or "active").strip().lower() == "archived":
            raise ValueError(f"Note {uid} is already archived; nothing was changed.")
        paths[uid] = p
        contents[uid] = (fm, body)
    archived_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    writes: dict = {}
    notes: list = []
    for uid in note_uids:
        fm, body = contents[uid]
        fm["state"] = "archived"
        fm["archived_at"] = archived_at
        writes[paths[uid]] = _bump_and_serialize(fm, body)
        notes.append({
            "uid": uid,
            "path": str(paths[uid]),
            "state": "archived",
            "archived_at": archived_at,
        })
    out = {
        "kind": "archive",
        "answer": answer,
        "archived": True,
        "note_uids": list(note_uids),
        "notes": notes,
    }
    _commit_note_writes(writes, f"Archive {len(note_uids)} closed note(s)", out)
    return out


def _canonical_answer(kind: str, answer: str) -> str:
    """Normalize an answer to one of the kind's labels, or raise ValueError."""
    labels = REVIEW_ANSWERS[kind]
    lowered = (answer or "").strip().lower()
    for label in labels:
        if lowered == label.lower():
            return label
    # A surface may have filled the "<type>" placeholder before sending it back.
    if kind == "relation" and lowered.startswith("another"):
        return "Another <type>"
    raise ValueError(
        f"Unknown answer {answer!r} for a {kind} item; expected one of {labels}. "
        "Nothing was changed."
    )


def _read_note(p: Path) -> tuple[dict, str]:
    """A note's (frontmatter, body), raising ValueError when it has no readable
    frontmatter — the same refusal resolve_review_item gives."""
    text = p.read_text(encoding="utf-8")
    fm, body = load_frontmatter(text)
    if fm is None:
        raise ValueError(
            f"{p.name} has no readable frontmatter (it is missing, not closed, "
            "not valid YAML, or not a mapping); nothing was changed."
        )
    return fm, body


def _find_review_items(p: Path, kind: str, target_uid: Optional[str], reason: str) -> list:
    """Every stored review item matching kind + uid + reason, ignoring `added`
    (the caller does not carry it). Returns the full stored mappings, so a later
    resolve_review_item can match each by value including `added`. The list is
    empty when nothing matches or the note is unreadable."""
    try:
        fm, _ = load_frontmatter(p.read_text(encoding="utf-8"))
    except OSError:
        return []
    value = (fm or {}).get("needs_user_review")
    if isinstance(value, dict):
        items = [value]
    elif isinstance(value, list):
        items = value
    else:
        return []
    want_uid = str(target_uid or "")
    matches = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("item") or "") != kind:
            continue
        if str(item.get("uid") or "") != want_uid:
            continue
        if str(item.get("reason") or "") != reason:
            continue
        matches.append(item)
    return matches


def _find_review_item(p: Path, kind: str, target_uid: Optional[str], reason: str) -> Optional[dict]:
    """The note's stored review item matching kind + uid + reason, ignoring
    `added` (the caller does not carry it). Returns the full stored mapping, so a
    later resolve_review_item can match by value including `added`. Two items
    that differ only in `added` both match; this returns the first one."""
    matches = _find_review_items(p, kind, target_uid, reason)
    return matches[0] if matches else None


def _drop_review_items_from_fm(fm: dict, item: dict) -> Optional[list]:
    """Remove every item matching `item`'s kind + uid + reason from
    fm['needs_user_review'] in place, deleting the field when the list becomes
    empty. `added` is ignored, so two items that differ only in date (which
    review_list dedupes into one entry) are the same question and both go.
    Returns the removed items, or None when no stored item matches."""
    value = fm.get("needs_user_review")
    if isinstance(value, dict):
        items = [value]
    elif isinstance(value, list):
        items = list(value)
    else:
        items = []
    kind = str(item.get("item") or "")
    uid = str(item.get("uid") or "")
    reason = str(item.get("reason") or "")
    removed = []
    kept = []
    for candidate in items:
        if (
            isinstance(candidate, dict)
            and str(candidate.get("item") or "") == kind
            and str(candidate.get("uid") or "") == uid
            and str(candidate.get("reason") or "") == reason
        ):
            removed.append(candidate)
        else:
            kept.append(candidate)
    if not removed:
        return None
    if kept:
        fm["needs_user_review"] = json_safe(kept)
    else:
        fm.pop("needs_user_review", None)
    return removed


def _bump_and_serialize(fm: dict, body: str) -> bytes:
    """Bump `updated_at`, normalize datetimes, and serialize a note's frontmatter
    + body to the bytes a write stores."""
    fm["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for key, val in fm.items():
        if isinstance(val, datetime):
            fm[key] = val.strftime("%Y-%m-%dT%H:%M:%SZ")
    return (serialize_frontmatter(fm) + "\n" + body.lstrip("\n")).encode("utf-8")


def _commit_note_writes(writes: dict, message: str, out: dict) -> dict:
    """Commit a batch of note rewrites as one recorded change, then reindex each
    file. `writes` is {path: bytes}; `out` receives the single commit hash."""
    for p in writes:
        _before_write(p)
    _apply_files(writes, message, out)
    for p in writes:
        _reindex_quietly(p)
    return out


def _relation_candidates(target_uid: Optional[str], note_uids: list = None) -> dict:
    """Nodes of the SAME type as the target with a matching name, for a relation
    "Another <type>" answer: nodes whose title equals the target's, or shares its
    first word (the first-name case — "Another Matt"). Excludes the target
    itself and the entry's own notes (a note must not be offered as its own
    replacement). No write.

    A relation's other end must be the same kind of thing, so an `entity` target
    lists other entities, a `project` target lists other projects, and so on —
    not entities hardcoded. A target that has a subtype narrows further: a
    `person` target lists only other `person` entities, not a company sharing a
    first word. A target with no type (or no matching node) yields no
    candidates."""
    g = graph.get(_vault_root())
    target = g.nodes.get(target_uid) if target_uid and g.has_node(target_uid) else {}
    target_type = str(target.get("type") or "")
    target_subtype = str(target.get("subtype") or "")
    title = str(target.get("title") or "").strip()
    first = title.split()[0].lower() if title else ""
    excluded = {str(target_uid)} | {str(uid) for uid in (note_uids or [])}
    out = []
    for uid, attrs in g.nodes(data=True):
        if uid in excluded:
            continue
        if str(attrs.get("type") or "") != target_type:
            continue
        if target_subtype and str(attrs.get("subtype") or "") != target_subtype:
            continue
        t = str(attrs.get("title") or "")
        tl = t.strip().lower()
        if tl == title.lower() or (first and tl.split() and tl.split()[0] == first):
            out.append({"uid": uid, "title": t, "type": target_type})
    out.sort(key=lambda x: x["title"])
    return {"candidates": out}


def review_list(offset: int = 0, limit: int = 5) -> dict:
    """
    Every open review question, flattened from the notes' `needs_user_review`
    lists, plus the derived `archive` entries for closed notes old enough to
    offer for archiving. relation/duplicate items are deduplicated across
    notes: two notes carrying the same question (same target uid and reason)
    become one entry whose `notes` list holds both notes, so Loci asks once and
    corrects all of them. task/node items carry no target uid, so they are never
    merged across notes: each note's item is its own entry, and answering
    "Delete" removes exactly that one note.

    Read from a direct frontmatter walk (not the graph), so it always sees the
    files as they are; notes in any lifecycle state are included — a pending
    question does not disappear when its note is archived.

    An `archive` entry is never stored in `needs_user_review`: it is derived for
    an active note that is closed — a status-ish field holds a terminal value
    (done, cancelled, duplicate, completed, abandoned, finished), or a note
    with no status-ish field has an ended timeline (an event whose end_at /
    start_at is in the past) — and has been closed and untouched for
    ARCHIVE_AFTER_DAYS, with no parent task (via belongs-to / is-part-of or the
    inverse parent-of / has-part) still todo/in-progress. Its `reason` reads
    e.g. "Done 2026-04-28 (247 days ago)"; `target` is None, `notes` its single
    note, the answers are Archive / Keep, and `archive` carries
    {label, date, days} for localizing the reason.

    Returns {entries, total, offset, limit, next_offset}. `entries` is the page
    of at most `limit` items from `offset`; `next_offset` is None on the last
    page. Each entry:
        {kind, question, reason, added, target, notes, answers}
    - kind: relation | duplicate | task | node | archive
    - question: the English question the item asks (see REVIEW_QUESTIONS); a
      `node` item's question is chosen by its note's type (task/project vs. any
      other type)
    - reason, added: the item's reason and date-only `added` (the earliest across
      the merged notes; for archive, the closure date)
    - target: {uid, title, type, subtype} of the existing node a relation/duplicate
      item points at, else None
    - notes: [{uid, title, type, subtype}] of the notes carrying this question
    - answers: the answer labels for the kind

    Order: the stored questions first — by how many other notes use the item
    first (a relation/duplicate's target, or a task/node's own note),
    descending; then by `added` (oldest first), then reason, then kind —
    followed by the archive entries, oldest closed first.
    """
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")

    root = _vault_root()
    now = datetime.now(timezone.utc)
    nodes: dict = {}            # uid -> {uid, title, type}
    refs: dict = {}             # target uid -> set of note uids that link to it
    groups: dict = {}           # key -> [(added, uid)]; relation/duplicate key on target, task/node on note
    meta: dict = {}             # uid -> closure/state info for archive candidates
    parents: dict = {}          # child uid -> set of parent uids (structural edges)

    for md_file in sorted(root.rglob("*.md")):
        if (
            md_file.parent.name in NON_NODE_DIRS
            or node_merge.is_conflicted_copy(md_file)
            or is_appledouble(md_file)
        ):
            continue
        try:
            fm, _ = load_frontmatter(md_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            # A note that is gone, or one that is not UTF-8 (e.g. a stray binary
            # dropped into the vault), is skipped: one unreadable file must not
            # hide every other open question. The YAML parser raises ValueError
            # (not YAMLError) for a value it cannot build, e.g. an impossible
            # date like `added: 2026-02-30`, so that is caught here too.
            continue
        if not fm or not fm.get("uid"):
            continue
        uid = str(fm["uid"])
        nodes[uid] = {
            "uid": uid,
            "title": str(fm.get("title") or ""),
            "type": str(fm.get("type") or ""),
            "subtype": str(fm.get("subtype") or ""),
        }
        # A hand-edited `relations: 5` (not a list) must not crash the walk: scan
        # only when it is a list.
        relations = fm.get("relations")
        if isinstance(relations, list):
            for rel in relations:
                if isinstance(rel, dict) and rel.get("uid"):
                    target_uid = str(rel["uid"])
                    refs.setdefault(target_uid, set()).add(uid)
                    rel_type = str(rel.get("type") or "")
                    if rel_type in ("belongs-to", "is-part-of"):
                        parents.setdefault(uid, set()).add(target_uid)
                    elif rel_type in ("parent-of", "has-part"):
                        parents.setdefault(target_uid, set()).add(uid)
        closed_label, anchor, shown, closed_on = _closed_moment(fm, now)
        meta[uid] = {
            "state": str(fm.get("state") or "active").strip().lower(),
            "closed_label": closed_label,
            "anchor": anchor,
            "shown": shown,
            "closed_on": closed_on,
            # A parent still open as a task (its `status` is todo/in-progress)
            # blocks; a log's log_status or a project's active/paused does not.
            "open_work": str(fm.get("status") or "").strip().lower() in ARCHIVE_OPEN_PARENT_STATUSES,
        }
        value = fm.get("needs_user_review")
        if isinstance(value, dict):
            review_items = [value]
        elif isinstance(value, list):
            review_items = value
        else:
            review_items = []
        for item in review_items:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("item") or "")
            # `archive` is derived only; a hand-written stored `archive` item
            # cannot be answered through its branch and is ignored.
            if kind not in REVIEW_ANSWERS or kind == "archive":
                continue
            target_uid = str(item["uid"]) if item.get("uid") else None
            reason = str(item.get("reason") or "")
            added = str(item.get("added") or "")[:10]
            if kind in ("relation", "duplicate"):
                # Same target = same question across notes: merge them.
                key = (kind, target_uid, reason)
            else:
                # task/node carry no target uid; key on the note so two
                # different notes with the same generic reason stay separate.
                key = (kind, uid, reason)
            groups.setdefault(key, []).append((added, uid))

    entries = []
    for (kind, target_uid, reason), members in groups.items():
        note_uids = sorted({uid for _, uid in members})
        added = ""
        for a, _ in members:
            if a and (not added or a < added):
                added = a
        notes_list = [nodes[uid] for uid in note_uids if uid in nodes]
        target = None
        ref_count = 0
        if kind in ("relation", "duplicate") and target_uid:
            target = nodes.get(target_uid) or {"uid": target_uid, "title": "", "type": "", "subtype": ""}
            ref_count = len(refs.get(target_uid, set()) - set(note_uids))
        else:
            # task/node items carry no target; count the links to the note
            # itself, so an item other notes use sorts before an unused one.
            ref_count = sum(len(refs.get(uid, set())) for uid in note_uids)
        entries.append({
            "kind": kind,
            "question": _node_question(notes_list[0]["type"]) if kind == "node" and notes_list else REVIEW_QUESTIONS[kind],
            "reason": reason,
            "added": added,
            "target": target,
            "notes": notes_list,
            "answers": list(REVIEW_ANSWERS[kind]),
            "_ref_count": ref_count,
        })

    def sort_key(entry):
        return (
            -entry["_ref_count"],
            entry["added"] or "\uffff",
            entry["reason"],
            entry["kind"],
        )

    entries.sort(key=sort_key)
    for entry in entries:
        entry.pop("_ref_count", None)

    # Derived archive entries follow the stored questions, oldest closed first.
    archive_entries = []
    for uid in meta:
        candidate = _archive_candidate(uid, meta, parents, now)
        if candidate is None:
            continue
        reason, added, archive_info = candidate
        archive_entries.append({
            "kind": "archive",
            "question": REVIEW_QUESTIONS["archive"],
            "reason": reason,
            "added": added,
            "target": None,
            "notes": [nodes[uid]],
            "answers": list(REVIEW_ANSWERS["archive"]),
            "archive": archive_info,
        })
    archive_entries.sort(key=lambda e: (e["added"], e["notes"][0]["uid"]))
    entries.extend(archive_entries)

    total = len(entries)
    page = entries[offset:offset + limit]
    next_offset = offset + limit if offset + limit < total else None
    return {
        "entries": page,
        "total": total,
        "offset": offset,
        "limit": limit,
        "next_offset": next_offset,
    }


def stored_edits() -> list[dict]:
    """Every stored edit waiting on the daily run: the notes whose
    `needs_user_review` items carry an `edit` field, set by the web app's
    `apply_review_answer` with `store_edit=True` — an edit the user typed where
    no agent was present to apply it. The daily run (PR 5) applies each one and
    resolves the item.

    Read from a direct frontmatter walk (not the graph), so it always sees the
    files as they are, and includes notes in any lifecycle state. Returns one
    entry per item — a note can carry several:
        {uid, path, title, type, subtype, item}
    `item` is the stored review item exactly as the note holds it, including its
    `edit` value (a string for a task "Edit", ``{"type": ...}`` for a node
    "Change type", or ``{"entity": <name>}`` for a relation "Someone else" /
    "Another <type>").
    """
    root = _vault_root()
    out: list[dict] = []
    for md_file in sorted(root.rglob("*.md")):
        if (
            md_file.parent.name in NON_NODE_DIRS
            or node_merge.is_conflicted_copy(md_file)
            or is_appledouble(md_file)
        ):
            continue
        try:
            fm, _ = load_frontmatter(md_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            # A note that is gone, or one that is not UTF-8, is skipped: one
            # unreadable file must not hide every other stored edit.
            continue
        if not fm or not fm.get("uid"):
            continue
        value = fm.get("needs_user_review")
        if isinstance(value, dict):
            items = [value]
        elif isinstance(value, list):
            items = value
        else:
            items = []
        for item in items:
            if not isinstance(item, dict) or "edit" not in item:
                continue
            out.append({
                "uid": str(fm["uid"]),
                "path": str(md_file),
                "title": str(fm.get("title") or ""),
                "type": str(fm.get("type") or ""),
                "subtype": str(fm.get("subtype") or ""),
                "item": json_safe(item),
            })
    return out


def daily_summary() -> dict:
    """The daily run's starting point (read-only): what to collect and what is
    waiting for the user.

    Returns:
        queued_transcripts  the session-end transcript paths session_queue read,
                            one per finished chat since the last drain
        read_at             the ISO timestamp the queue was read at; pass it back
                            to clear_session_queue's `as_of` so a transcript
                            recorded again mid-run survives the clear
        transcript_notes    {transcript path: conversation note uid}, the notes
                            a previous run already made for each transcript, so
                            a chat that finishes on several days keeps ONE note
        last_success        the ISO timestamp of the last successful daily run,
                            or None when there has been none (the daily skill
                            records it with record_daily_run at the end)
        stored_edits        the notes carrying a stored edit (see stored_edits)
        review_list         the full open review list (review_list with a wide
                            limit), the same the review_list tool shows
    """
    from loci.tools import session_queue

    read_at = datetime.now(timezone.utc).isoformat()
    return {
        "queued_transcripts": session_queue.read(),
        "read_at": read_at,
        "transcript_notes": session_queue.read_notes(),
        "last_success": session_queue.last_success(),
        "stored_edits": stored_edits(),
        "review_list": review_list(offset=0, limit=1000),
    }


def _review_remaining(fm: dict) -> int:
    """How many review items remain on `fm` after a resolve."""
    value = fm.get("needs_user_review")
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict):
        return 1
    return 0


def _set_item_edit(fm: dict, item: dict, edit_value) -> None:
    """Add an `edit` field to the stored review item matching `item` (by value)
    and leave the item unresolved, in place. The daily run (PR 5) applies it.

    `edit_value` is what the daily run reads:
      - task "Edit"              — the raw text (a string)
      - node "Change type"       — ``{"type": ...}``
      - relation "Someone else"  — ``{"entity": <name>}``: create the entity, link it
    """
    value = fm.get("needs_user_review")
    if isinstance(value, dict):
        items = [value]
    elif isinstance(value, list):
        items = list(value)
    else:
        items = []
    target = _review_item_key(item)
    for candidate in items:
        if isinstance(candidate, dict) and _review_item_key(candidate) == target:
            candidate["edit"] = edit_value
            break
    else:
        raise ValueError(
            "No stored review item matches the question. Re-read the review list "
            "and pass the entry exactly as it is listed. Nothing was changed."
        )
    fm["needs_user_review"] = json_safe(items)


def _repoint_relations(fm: dict, target_uid: Optional[str], extra: str) -> None:
    """Re-point the note's relation edge from `target_uid` to `extra`, appending a
    `relates-to` edge when no edge to `target_uid` exists. The edge list is then
    de-duplicated on (uid, type), so a note that already linked to `extra` keeps
    one edge, not two."""
    relations = [dict(r) for r in (fm.get("relations") or []) if isinstance(r, dict)]
    repointed = False
    for rel in relations:
        if str(rel.get("uid") or "") == str(target_uid or ""):
            rel["uid"] = extra
            repointed = True
    if not repointed:
        relations.append({"uid": extra, "type": "relates-to"})
    # Drop later duplicates with the same uid+type, keeping the first occurrence.
    seen = set()
    deduped = []
    for rel in relations:
        key = (str(rel.get("uid") or ""), str(rel.get("type") or ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(rel)
    fm["relations"] = deduped


def _drop_relation_edge(fm: dict, target_uid: Optional[str]) -> None:
    """Drop the note's relation edge to `target_uid`."""
    relations = [dict(r) for r in (fm.get("relations") or []) if isinstance(r, dict)]
    fm["relations"] = [r for r in relations if str(r.get("uid") or "") != str(target_uid or "")]


def _apply_instruction(kind: str, target_uid: Optional[str], reason: str, note_uids: list, paths: dict, edit_value) -> dict:
    """The store_edit=False (MCP/agent) answer for an edit: no write — return the
    edit and an instruction to apply it, then resolve every matching item on each
    note. Each note carries its full list of matching items (each with its
    `added`), so the agent can call resolve_review_item once per returned item
    without re-reading the note. A note carrying two same-key items (same kind +
    target + reason, different dates) lists both, so resolving one no longer
    leaves the other behind to reappear."""
    notes = [
        {
            "uid": uid,
            "path": str(paths[uid]),
            "items": json_safe(_find_review_items(paths[uid], kind, target_uid, reason)),
        }
        for uid in note_uids
    ]
    return {
        "edit": edit_value,
        "apply": True,
        "note_uids": list(note_uids),
        "kind": kind,
        "target_uid": target_uid,
        "notes": notes,
        "message": (
            "Apply this change to the note(s), then clear the question: patch "
            "each note with the edit, then call resolve_review_item once for EACH "
            "item in the note's `items` list (pass its uid or path and that item) "
            "to remove every review item. Nothing was stored."
        ),
    }


def _store_edit_answer(kind, normalized, target_uid, reason, note_uids, paths, items, edit_value, store_edit) -> dict:
    """An answer that records (store_edit=True) or hands off (store_edit=False) an
    edit. Storing writes every note in one commit and leaves the items unresolved."""
    if not store_edit:
        return _apply_instruction(kind, target_uid, reason, note_uids, paths, edit_value)
    writes: dict = {}
    notes: list = []
    for uid in note_uids:
        p = paths[uid]
        fm, body = _read_note(p)
        _set_item_edit(fm, items[uid], edit_value)
        writes[p] = _bump_and_serialize(fm, body)
        notes.append({"uid": uid, "path": str(p), "edit": edit_value})
    out = {
        "stored_edit": True,
        "edit": edit_value,
        "kind": kind,
        "answer": normalized,
        "target_uid": target_uid,
        "note_uids": list(note_uids),
        "notes": notes,
    }
    _commit_note_writes(writes, f"Store review edit on {len(note_uids)} note(s)", out)
    return out


def _validate_relink_target(extra: str) -> str:
    """Return the 8-hex uid `extra` names, raising ValueError when it is not an
    existing note's uid — a relation "Yes" + extra re-points the edge to it."""
    uid = str(extra or "").strip()
    if not UID_RE.fullmatch(uid):
        raise ValueError(
            f"relation 'Yes' extra must be the 8-hex uid of an existing note, got {extra!r}. "
            "Nothing was changed."
        )
    try:
        target = _resolve_vault_path(uid)
    except FileNotFoundError as exc:
        raise ValueError(
            f"relation 'Yes' extra must be the 8-hex uid of an existing note: {exc}"
        ) from None
    if not target.exists():
        raise ValueError(
            f"relation 'Yes' extra must be the 8-hex uid of an existing note; no note has uid {uid!r}. "
            "Nothing was changed."
        )
    return uid


def _present(value) -> bool:
    """A single-value frontmatter field is 'present' when it names something:
    a non-blank string, a non-empty list/mapping, or True. None, '', [] and
    False are not present."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (list, tuple, dict)):
        return len(value) > 0
    return bool(str(value).strip())


def _dedup_by_key(items, key):
    """Concatenate `items` dropping later duplicates by `key`, order preserved."""
    seen = set()
    out = []
    for item in items:
        k = key(item)
        if k in seen:
            continue
        seen.add(k)
        out.append(item)
    return out


def _dedup_strings(items):
    """Union a list of scalar fields (tags/domains/aliases) as strings, dropping
    blanks and later duplicates, order preserved."""
    seen = set()
    out = []
    for item in items:
        if item is None:
            continue
        s = str(item)
        if not s.strip():
            continue
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _relation_key(rel: dict) -> tuple:
    return (str(rel.get("uid") or ""), str(rel.get("type") or ""))


def _reference_key(ref) -> tuple:
    """Hashable key for one `references` entry: a mapping by its url, else its
    canonical sorted fields; a non-mapping (a plain string URL) by its value."""
    if not isinstance(ref, dict):
        return ("value", repr(ref))
    url = str(ref.get("url") or "").strip()
    if url:
        return ("url", url)
    return ("fields", tuple(sorted((str(k), str(v)) for k, v in ref.items())))


def _review_items_list(fm: dict) -> list:
    """A note's `needs_user_review` as a list of mappings, [] otherwise."""
    value = fm.get("needs_user_review")
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _carried_review_items(fm: dict, item: dict) -> list:
    """The review items a merge carries onto the target: a duplicate's questions
    EXCEPT the one being resolved (matched by kind+uid+reason, ignoring `added`)
    and EXCEPT `task`/`node` items — "Merge" is the answer to those questions, so
    moving them onto the target would leave a "Delete" item that deletes the
    surviving original. `relation` items (and any other kind) move over."""
    kind = str(item.get("item") or "")
    uid = str(item.get("uid") or "")
    reason = str(item.get("reason") or "")
    return [
        candidate for candidate in _review_items_list(fm)
        if not (
            str(candidate.get("item") or "") == kind
            and str(candidate.get("uid") or "") == uid
            and str(candidate.get("reason") or "") == reason
        )
        and str(candidate.get("item") or "") not in ("task", "node")
    ]


def _asset_locations(has_asset) -> frozenset:
    """The file locations a `has_asset` value names, as hashable keys. A legacy
    boolean `true`, None, or a list with no locations yields nothing — the note
    carries no comparable file reference."""
    if not has_asset or has_asset is True or not isinstance(has_asset, list):
        return frozenset()
    locs = set()
    for variant in has_asset:
        if not isinstance(variant, dict):
            continue
        for loc in variant.get("locations") or []:
            if isinstance(loc, dict) and loc.get("scheme"):
                locs.add(tuple(sorted((str(k), str(v)) for k, v in loc.items())))
    return frozenset(locs)


def _append_body(base: str, extra: str) -> str:
    """Append one note's body to another with the `\\n\\n---\\n\\n` separator;
    a blank side contributes nothing and adds no separator."""
    base = (base or "").strip()
    extra = (extra or "").strip()
    if not base:
        return extra
    if not extra:
        return base
    return base + "\n\n---\n\n" + extra


def _repoint_inbound(dup_uids: set, target_uid: str, exclude: set) -> dict:
    """{path: bytes} for every note whose `relations` reference one of `dup_uids`,
    whose `needs_user_review` item `uid` (or a stored `edit.entity`) references
    one of `dup_uids`, or whose `subject_uid`, `parent_topic`, `author`,
    `organization`, or `affiliations[].organization` references one of `dup_uids`,
    with that uid changed to `target_uid` (relations de-duped by uid+type, review
    items by their canonical key). `author`, `organization` and
    `affiliations[].organization` are re-pointed only when the value is an 8-hex
    uid — a plain name is left alone. Skips the notes in `exclude` (the
    duplicates being deleted and the target, whose relations and review items are
    rebuilt by the merge itself)."""
    writes: dict = {}
    root = _vault_root()
    for md_file in sorted(root.rglob("*.md")):
        if (
            md_file.parent.name in NON_NODE_DIRS
            or node_merge.is_conflicted_copy(md_file)
            or is_appledouble(md_file)
        ):
            continue
        try:
            fm, body = load_frontmatter(md_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not fm or not fm.get("uid"):
            continue
        if str(fm["uid"]) in exclude:
            continue
        changed = False

        relations = fm.get("relations")
        if isinstance(relations, list):
            new_relations = []
            seen = set()
            for rel in relations:
                if not isinstance(rel, dict):
                    new_relations.append(rel)
                    continue
                r = dict(rel)
                if str(r.get("uid") or "") in dup_uids:
                    r["uid"] = target_uid
                    changed = True
                key = _relation_key(r)
                if key in seen:
                    continue
                seen.add(key)
                new_relations.append(r)
            fm["relations"] = new_relations

        review = _review_items_list(fm)
        if review:
            new_review = []
            seen = set()
            for item in review:
                it = dict(item)
                if str(it.get("uid") or "") in dup_uids:
                    it["uid"] = target_uid
                    changed = True
                # A stored relation edit can name a deleted duplicate as the
                # entity to link ("Another <type>" with the duplicate picked):
                # re-point it too, or the daily run links the deleted uid later.
                edit = it.get("edit")
                if isinstance(edit, dict) and str(edit.get("entity") or "") in dup_uids:
                    edit = dict(edit)
                    edit["entity"] = target_uid
                    it["edit"] = edit
                    changed = True
                key = _review_item_key(it)
                if key in seen:
                    continue
                seen.add(key)
                new_review.append(it)
            fm["needs_user_review"] = new_review

        subject_uid = fm.get("subject_uid")
        if subject_uid is not None and str(subject_uid) in dup_uids:
            fm["subject_uid"] = target_uid
            changed = True

        # `parent_topic` is a uid too: re-point it the same way as `subject_uid`,
        # so another topic does not keep pointing at a deleted duplicate.
        parent_topic = fm.get("parent_topic")
        if parent_topic is not None and str(parent_topic) in dup_uids:
            fm["parent_topic"] = target_uid
            changed = True

        # A few other fields can hold a node uid as well — `author` and
        # `organization` accept an "entity UID", and each `affiliations` entry's
        # `organization` accepts a name OR uid. Re-point only a value that is an
        # 8-hex uid naming a deleted duplicate; a plain name is never touched.
        # (`assignee`/`participants` are deliberately skipped: the field
        # dictionary does not clearly say they hold ids.)
        for key in ("author", "organization"):
            value = fm.get(key)
            if value is not None and _UID_RE.fullmatch(str(value)) and str(value) in dup_uids:
                fm[key] = target_uid
                changed = True

        affiliations = fm.get("affiliations")
        if isinstance(affiliations, list):
            new_affiliations = []
            for aff in affiliations:
                if not isinstance(aff, dict):
                    new_affiliations.append(aff)
                    continue
                a = dict(aff)
                org = a.get("organization")
                if (
                    org is not None
                    and _UID_RE.fullmatch(str(org))
                    and str(org) in dup_uids
                ):
                    a["organization"] = target_uid
                    changed = True
                new_affiliations.append(a)
            fm["affiliations"] = new_affiliations

        if changed:
            writes[md_file] = _bump_and_serialize(fm, body)
    return writes


# Frontmatter fields a merge never copies from a duplicate: identity/metadata
# that names the note itself rather than what it holds. `author` is NOT here —
# it has its own carry-over rule (`_carry_author`): a real author on the
# duplicate replaces a default on the target, and two differing real authors
# keep the target's with the duplicate's preserved in the body.
_MERGE_SKIP_FIELDS = frozenset({
    "uid", "type", "created_at", "updated_at", "archived_at",
    "state", "path", "title",
})

# Single-value fields with their own rule (the target wins when present, else a
# duplicate's) — they are not subject to the general carry-over's conflict note.
_MERGE_SINGLE_FIELDS = ("summary", "source_url", "has_asset")

# List-of-dict fields merged by a canonical key (relations/references/
# needs_user_review), not by value, so two otherwise-equal dicts don't both stay.
# `references` also carries non-mapping entries (a plain string URL), unioned by
# value; `_reference_key` handles both shapes.
_MERGE_DICT_LIST_FIELDS = ("relations", "references", "needs_user_review")

# Ordered list fields whose order and repeats matter (`steps`): the target's list
# is kept verbatim and a differing duplicate is recorded in the body, never unioned.
_MERGE_ORDERED_LIST_FIELDS = frozenset({"steps"})


def _as_list(value) -> list:
    """A frontmatter field as a list whatever shape it holds: a list/tuple is
    copied, a scalar (a bare `domains: work` string) becomes one item, and None
    becomes []. Without this, `list("work")` splits into characters and a scalar
    target value is dropped by a list union."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _value_key(item) -> tuple:
    """A hashable equality key for one list item: a mapping by its canonical
    sorted-items key, anything else by its repr (value equality)."""
    if isinstance(item, dict):
        return ("dict", tuple(sorted((str(k), str(v)) for k, v in item.items())))
    return ("value", repr(item))


def _union_list(base, extra) -> list:
    """Append only the items of `extra` not already in `base`. `base` is kept
    verbatim — its own order and its own duplicates are never touched — and
    `extra` items are appended in order. Items compare by `_value_key`; None and
    blank strings in `extra` are dropped (but never removed from `base`)."""
    seen = {_value_key(item) for item in base if item is not None}
    out = list(base)
    for item in extra:
        if item is None:
            continue
        if isinstance(item, str) and not item.strip():
            continue
        key = _value_key(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _fmt_carried_value(value) -> str:
    """A scalar/dict value as the body note renders it (a string verbatim, a bool
    as true/false, anything else by str())."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def _carried_note(key, value) -> str:
    """The lossless body note for a value the merge keeps from the target but
    must not drop: a differing scalar, or a differing ordered list (`steps`)."""
    return f"Merged from a duplicate: {key}: {_fmt_carried_value(value)}"


def _author_is_default(value) -> bool:
    """Whether `author` is the default ("self", blank, or None) — a value that
    names the saver rather than the content, so it never wins over a real one."""
    if value is None:
        return True
    return str(value).strip() in ("", "self")


def _carry_author(merged_fm, dup_author, body_notes) -> None:
    """Carry a duplicate's `author` losslessly. The default ("self", blank, or
    None) is never a real value: a real author replaces a default on the target,
    while two differing real authors keep the target's and preserve the
    duplicate's in the body."""
    if _author_is_default(dup_author):
        return
    current = merged_fm.get("author")
    if _author_is_default(current):
        merged_fm["author"] = dup_author
    elif str(current) != str(dup_author):
        body_notes.append(_carried_note("author", dup_author))


def _merge_duplicates(target_uid, note_uids, paths, items, reason) -> dict:
    """Fold every duplicate note in `note_uids` into the existing note at
    `target_uid`, as ONE history commit (undo restores every file). A repeated
    uid is merged once.

    The carry-over is lossless: every frontmatter key of the duplicate that is
    not identity/metadata (`_MERGE_SKIP_FIELDS`) is carried. A scalar where a
    list is expected is first normalized to a one-item list; an ordered list
    (`steps`) keeps the target's unchanged and records a differing duplicate in
    the body, any other list is unioned by appending only new items (never
    touching the target's own order or duplicates), and list-of-dicts are merged
    by a canonical key (`references` also keeps non-mapping entries, by value). A
    scalar the target lacks is taken from the duplicate; a scalar both notes hold
    but disagree on is kept from the target and preserved as a
    `Merged from a duplicate:` note in the body rather than dropped — including a
    differing `summary`/`source_url`. `author` carries its own rule: a real author
    replaces a default (`self`, blank, or None) on the target, and two differing
    real authors keep the target's with the duplicate's preserved in the body.
    The duplicate's title is added to the target's `aliases`. `has_asset` keeps
    its single-value rule (judged by its real file locations). Relations that
    would self-loop back to the target or dangle at a deleted duplicate are
    dropped, and a `parent_topic` carried onto the target that points at the
    target itself is dropped too, as is the target's OWN `parent_topic` naming a
    deleted duplicate (re-pointing it would make the survivor its own parent);
    the duplicate's `task`/`node` review items are dropped ("Merge" answers them,
    so a moved "Delete" item would delete the surviving original) while its other
    review items move onto the target; the target's OWN stored `edit.entity`
    naming a deleted duplicate is re-pointed at the target (one already naming
    the target is dropped); every other note's inbound links, review items
    (including a stored `edit.entity`), `subject_uid`, `parent_topic`, `author`,
    `organization` and `affiliations[].organization` that point at a deleted
    duplicate are re-pointed at the target, and the transcript→note queue entries
    naming a deleted duplicate are re-pointed at the target too. A merge into an
    archived target that carries an active duplicate makes the survivor active,
    so the new content is not hidden.

    Refuses — nothing written — when the target is missing, when a duplicate's
    type or subtype differs from the target's, or when any two of the notes name
    different asset files.
    """
    if not target_uid:
        raise ValueError(
            "duplicate 'Merge' needs the existing note's uid as target_uid. Nothing was changed."
        )
    target_uid = str(target_uid)
    # A repeated uid in `note_uids` must not be merged twice (which would append
    # its body and fields a second time); de-dupe first, order preserved.
    note_uids = list(dict.fromkeys(str(uid) for uid in note_uids))
    if target_uid in set(note_uids):
        raise ValueError(
            "duplicate 'Merge' target must not be one of the notes being merged. Nothing was changed."
        )

    target_path = _resolve_vault_path(target_uid)
    if not target_path.exists() or target_path.is_dir():
        raise FileNotFoundError(f"Vault file not found: {target_path}")
    target_fm, target_body = _read_note(target_path)
    target_type = str(target_fm.get("type") or "")
    target_subtype = str(target_fm.get("subtype") or "")

    # Read every duplicate and check every refusal before writing anything, so a
    # refusal leaves the whole vault (and the duplicates) untouched.
    dups: list = []   # (uid, path, fm, body)
    asset_sets: set = set()
    target_locs = _asset_locations(target_fm.get("has_asset"))
    if target_locs:
        asset_sets.add(target_locs)
    for uid in note_uids:
        p = paths[uid]
        fm, body = _read_note(p)
        dup_type = str(fm.get("type") or "")
        if dup_type != target_type:
            raise ValueError(
                f"cannot merge {uid}: its type {dup_type!r} differs from the "
                f"target's {target_type!r}. Nothing was changed."
            )
        dup_subtype = str(fm.get("subtype") or "")
        if dup_subtype != target_subtype:
            raise ValueError(
                f"cannot merge {uid}: its subtype {dup_subtype!r} differs from the "
                f"target's {target_subtype!r}. Nothing was changed."
            )
        dup_locs = _asset_locations(fm.get("has_asset"))
        if dup_locs:
            asset_sets.add(dup_locs)
        dups.append((uid, p, fm, body))

    # The merge keeps a single `has_asset` value, so every note that names files
    # must name the same ones. Comparing each duplicate only against the target
    # would let two duplicates with different files slip past when the target has
    # none, so collect the non-empty location set of the target AND every
    # duplicate and refuse the whole merge when any two differ.
    if len(asset_sets) > 1:
        raise ValueError(
            "cannot merge: the notes name different asset files, so merging "
            "would lose a file. Nothing was changed."
        )

    # --- build the merged target ---
    merged_fm = dict(target_fm)
    merged_body = target_body or ""
    dup_uids = {uid for uid, _, _, _ in dups}
    target_title = str(target_fm.get("title") or "").strip()

    # List-of-dict fields, merged by canonical key (relations/references/
    # needs_user_review); relations and review items also need post-loop drops.
    relations = [dict(r) for r in _as_list(target_fm.get("relations")) if isinstance(r, dict)]
    references = _as_list(target_fm.get("references"))
    review = _review_items_list(target_fm)

    # Plain lists, merged by value.
    tags = tag_hygiene.as_tag_list(target_fm.get("tags"))
    domains = _as_list(target_fm.get("domains"))
    aliases = _as_list(target_fm.get("aliases"))

    body_notes: list[str] = []

    for uid, p, fm, body in dups:
        merged_body = _append_body(merged_body, body)
        relations.extend(dict(r) for r in _as_list(fm.get("relations")) if isinstance(r, dict))
        references.extend(_as_list(fm.get("references")))
        review.extend(_carried_review_items(fm, items[uid]))
        tags.extend(tag_hygiene.as_tag_list(fm.get("tags")))
        domains.extend(_as_list(fm.get("domains")))
        aliases.extend(_as_list(fm.get("aliases")))

        # The duplicate's title becomes an alias of the target (lossless: a name
        # that used to find the duplicate still finds the surviving note).
        dup_title = str(fm.get("title") or "").strip()
        if dup_title and dup_title.lower() != target_title.lower():
            aliases.append(dup_title)

        # `author` carries its own rule, not the generic scalar one: a real
        # author replaces a default on the target, and two differing real
        # authors keep the target's with the duplicate's preserved in the body.
        _carry_author(merged_fm, fm.get("author"), body_notes)

        # Every other key is carried losslessly. An ordered list (`steps`) keeps
        # the target's unchanged and records a differing duplicate in the body;
        # any other list is unioned by appending only new items (never touching
        # the target's own order or duplicates); a scalar the target lacks is
        # taken, and a scalar both notes hold but disagree on is kept from the
        # target and recorded in the body instead of dropped.
        for key, value in fm.items():
            if (
                key in _MERGE_SKIP_FIELDS
                or key in _MERGE_SINGLE_FIELDS
                or key in _MERGE_DICT_LIST_FIELDS
                or key in ("tags", "domains", "aliases")
                or key == "author"
            ):
                continue
            if key in _MERGE_ORDERED_LIST_FIELDS:
                base = _as_list(merged_fm.get(key))
                extra = _as_list(value)
                if not base:
                    merged_fm[key] = extra
                elif extra != base:
                    body_notes.append(_carried_note(key, extra))
            elif isinstance(value, list):
                base = _as_list(merged_fm.get(key))
                merged_fm[key] = _union_list(base, _as_list(value))
            elif _present(value):
                if not _present(merged_fm.get(key)):
                    merged_fm[key] = value
                elif merged_fm.get(key) != value:
                    body_notes.append(_carried_note(key, value))

    # Drop relations the merge itself makes invalid: a self-loop (a duplicate
    # pointing back at the target) or a dangling edge to a deleted duplicate.
    relations = [
        r for r in relations
        if str(r.get("uid") or "") != target_uid and str(r.get("uid") or "") not in dup_uids
    ]
    merged_fm["relations"] = _dedup_by_key(relations, _relation_key)
    merged_fm["tags"] = _dedup_strings(tags)
    merged_fm["domains"] = _dedup_strings(domains)
    merged_fm["aliases"] = _dedup_strings(aliases)
    merged_fm["references"] = _dedup_by_key(references, _reference_key)

    # Review items that point at the target itself or at a deleted duplicate are
    # self/dangling now that the duplicate is gone; drop them.
    review = [
        it for it in review
        if str(it.get("uid") or "") != target_uid and str(it.get("uid") or "") not in dup_uids
    ]
    merged_fm["needs_user_review"] = _dedup_by_key(review, _review_item_key)

    # The target's OWN review items can still carry a stored `edit.entity` that
    # names a deleted duplicate — `_repoint_inbound` skips the target, so that
    # value is never re-pointed there. Re-point it here: a duplicate uid becomes
    # the target uid, while an `edit.entity` already naming the target (carried
    # over from a duplicate) is a self-reference and is dropped.
    review = _review_items_list(merged_fm)
    if review:
        new_review = []
        for item in review:
            it = dict(item)
            edit = it.get("edit")
            if isinstance(edit, dict) and "entity" in edit:
                entity = str(edit["entity"] or "")
                if entity in dup_uids:
                    edit = dict(edit)
                    edit["entity"] = target_uid
                    it["edit"] = edit
                elif entity == target_uid:
                    edit = dict(edit)
                    edit.pop("entity", None)
                    if edit:
                        it["edit"] = edit
                    else:
                        it.pop("edit", None)
            new_review.append(it)
        merged_fm["needs_user_review"] = new_review
    if not merged_fm["needs_user_review"]:
        merged_fm.pop("needs_user_review", None)

    # A topic must not be its own parent: carrying a duplicate's `parent_topic`
    # that pointed back at the target would make the survivor its own parent. The
    # target's OWN `parent_topic` naming a deleted duplicate is re-pointed to the
    # target, which is likewise a self-parent, so both cases drop the field.
    parent_topic = merged_fm.get("parent_topic")
    if parent_topic is not None and (
        str(parent_topic) == target_uid or str(parent_topic) in dup_uids
    ):
        merged_fm.pop("parent_topic", None)

    # A merge into an archived target that carries an active duplicate must not
    # hide the new content: the survivor becomes active (and drops `archived_at`).
    if (
        str(merged_fm.get("state") or "") == "archived"
        and any(str(fm.get("state") or "active") == "active" for _, _, fm, _ in dups)
    ):
        merged_fm["state"] = "active"
        merged_fm["archived_at"] = None

    # Single-value fields: keep the target's when present, else a duplicate's.
    # `has_asset` is judged by its real file locations, not truthiness: a legacy
    # `has_asset: true` names nothing and must not win over a duplicate's location.
    def _field_present(field, value):
        if field == "has_asset":
            return bool(_asset_locations(value))
        return _present(value)

    for field in ("source_url", "summary", "has_asset"):
        if _field_present(field, merged_fm.get(field)):
            # The target wins. `summary`/`source_url` are single-valued, so a
            # duplicate that holds a DIFFERENT non-empty value is preserved in the
            # body rather than dropped. `has_asset` is judged by real file locations
            # and a conflicting file already refused the merge, so there is nothing
            # more to record.
            if field != "has_asset":
                target_val = merged_fm.get(field)
                for uid, p, fm, body in dups:
                    dup_val = fm.get(field)
                    if _present(dup_val) and dup_val != target_val:
                        body_notes.append(_carried_note(field, dup_val))
            continue
        for uid, p, fm, body in dups:
            if _field_present(field, fm.get(field)):
                merged_fm[field] = fm[field]
                break

    if body_notes:
        merged_body = _append_body(merged_body, "\n".join(body_notes))

    # --- re-point inbound links on every OTHER note, and delete the duplicates ---
    exclude = set(note_uids) | {target_uid}
    inbound_writes = _repoint_inbound(dup_uids, target_uid, exclude)

    writes: dict = {target_path: _bump_and_serialize(merged_fm, merged_body)}
    writes.update(inbound_writes)
    for uid, p, fm, body in dups:
        writes[p] = None

    out = {
        "kind": "duplicate",
        "answer": "Merge",
        "target_uid": target_uid,
        "note_uids": list(note_uids),
        "merged": True,
        "notes": [
            {"uid": uid, "path": str(p), "merged_into": target_uid, "removed": items[uid]}
            for uid, p, fm, body in dups
        ],
    }

    for p in writes:
        _before_write(p)
    title = str(target_fm.get("title") or "").strip() or target_uid
    _apply_files(writes, f"Merge {len(note_uids)} duplicate note(s) into {title}", out)
    for uid, p, fm, body in dups:
        graph.drop_node(uid)
    _reindex_quietly(target_path)
    for p in inbound_writes:
        _reindex_quietly(p)

    # The session-end queue maps a transcript to the conversation note the daily
    # run updates. An entry that names a note this merge just deleted would make
    # the next run re-create that note; re-point it at the surviving target.
    # Best effort: the queue is per-computer scratch beside config.yml, not part
    # of the vault's undoable commit, so a failure here never fails the merge.
    try:
        from loci.tools import session_queue

        session_queue.repoint_notes({uid: target_uid for uid in dup_uids})
    except OSError as exc:
        log.warning("could not re-point session queue notes after merge: %s", exc)
    return out


@_serialized
def apply_review_answer(
    kind: str,
    target_uid: Optional[str],
    answer: str,
    note_uids: list,
    reason: str,
    extra: Optional[str] = None,
    store_edit: bool = True,
) -> dict:
    """
    Apply one user answer to one review question on every note carrying it, as a
    single undoable commit. A deduplicated question (relation/duplicate) is
    answered for all of the entry's notes at once: the surface passes the entry's
    whole `note_uids` list, and the writes are committed together, so one
    undo_last_vault_change restores every note.

    This call IS the user's action — invoke it only on an explicit answer from
    the user. The HTTP endpoint guards it with the origin + token check, and the
    MCP tool requires user_confirmed=True; the writes here are one commit.

    Signature (the contract the review card and web page depend on):
        kind        one of relation | duplicate | task | node | archive
        target_uid  the uid a relation/duplicate item points at, else None
        answer      one of the labels review_list returned in `answers`
        note_uids   the uids of the entry's notes (all of them, in one call)
        reason      the item's reason (from the entry)
        extra       relation "Yes": a replacement target uid chosen from the
                    candidates an "Another <type>" call returned — re-points the
                    link. relation "Another <type>": the typed name of an entity
                    not offered as a candidate. relation "Someone else": the new
                    entity's name. task "Edit": the edit text. node
                    "Change type": the requested type. Omitted otherwise.
        store_edit  True (the web app): an edit answer ("Edit", "Change type",
                    "Someone else", "Another <type>" with a name) is stored on
                    the item as `edit`, unresolved. False (the MCP/agent path):
                    those answers are not stored; instead the call returns
                    {"edit", "apply": true, "note_uids", "kind", "target_uid"}
                    and the agent applies the change and resolves the items.

    Answer map:
        relation  "Yes"                 keep the link: resolve the item(s)
                  "Yes" + extra         re-point the relation edge to `extra`,
                                        then resolve (one commit)
                  "Another <type>"      return {"candidates": [...]}, no write;
                                        "Another <type>" + extra — store
                                        {"entity": extra} as an edit, unresolved
                                        (store_edit) or return the edit to apply
                  "Remove the link"     drop the relation edge, then resolve
                                        (one commit)
                  "Someone else" + extra  store {"entity": extra} as an edit,
                                        unresolved — {"stored_edit": True}, or
                                        return the edit to apply
        duplicate "Keep both"           resolve the item(s)
                  "Merge"               merge every note in `note_uids` into
                                        `target_uid` (append bodies, losslessly
                                        carry the frontmatter, re-point inbound
                                        links and review items, delete the
                                        duplicates) — one commit; refuses on a
                                        type or subtype mismatch or two
                                        different asset files, nothing written
        task      "Yes, keep"           resolve the item(s)
                  "Delete"              delete the note (the item goes with it);
                                        single-note, task items never merge
                  "Edit"                store the text as `edit` on the item(s),
                                        unresolved — {"stored_edit": True}, or
                                        return the edit to apply
        node      "Yes, it is this type" resolve the item(s)
                  "Change type"         store {"type": ...} as `edit`, unresolved,
                                        or return the edit to apply
                  "Delete"              delete the note (the item goes with it);
                                        single-note
        archive   "Archive"             patch state: archived + archived_at: now
                                        on every note in `note_uids` — one commit.
                                        A derived kind: no stored review item
                                        exists on the note; refuses a note that
                                        is not closed, already archived, or gone
                  "Keep"                write nothing: the entry stays on the
                                        review list and returns on the next review

    Any other answer raises ValueError.
    """
    kind = str(kind or "").strip().lower()
    if kind not in REVIEW_ANSWERS:
        raise ValueError(
            f"Unknown review kind {kind!r}; expected one of relation, duplicate, task, node, archive."
        )
    normalized = _canonical_answer(kind, answer)

    if isinstance(note_uids, str):
        raise ValueError("note_uids must be a list of note uids, not a single uid string.")
    if not isinstance(note_uids, (list, tuple)) or not note_uids:
        raise ValueError("note_uids must be a non-empty list of note uids.")
    note_uids = [str(uid) for uid in note_uids]

    # Archive is derived: there is no stored review item to match, so the
    # answer applies to the notes themselves.
    if kind == "archive":
        return _apply_archive_answer(normalized, note_uids)

    # Resolve every note and find its matching item before writing anything, so a
    # no-match on any note leaves every note untouched.
    paths: dict = {}
    items: dict = {}
    for uid in note_uids:
        p = _resolve_vault_path(uid)
        if not p.exists():
            raise FileNotFoundError(f"Vault file not found: {p}")
        if p.is_dir():
            raise ValueError(f"{p.name} is a folder, not a note; nothing was changed.")
        item = _find_review_item(p, kind, target_uid, reason)
        if item is None:
            raise ValueError(
                f"No stored review item matches the question on note {uid}. "
                "Re-read the review list and pass the entry exactly as it is "
                "listed. Nothing was changed."
            )
        paths[uid] = p
        items[uid] = item

    # A relation "Yes" + extra re-points the edge to `extra`: it must name an
    # existing note's uid, checked once before any write. A note cannot be
    # re-pointed at itself.
    if kind == "relation" and normalized == "Yes" and extra:
        extra = _validate_relink_target(extra)
        if extra in note_uids:
            raise ValueError(
                "relation 'Yes' extra must be a different note; a note cannot "
                "link to itself. Nothing was changed."
            )

    # Edits: store (web app) or hand off to apply (agent).
    if kind == "relation":
        if normalized == "Another <type>":
            if extra:
                return _store_edit_answer(kind, normalized, target_uid, reason, note_uids, paths, items, {"entity": str(extra)}, store_edit)
            return _relation_candidates(target_uid, note_uids)
        if normalized == "Someone else":
            if not str(extra or "").strip():
                raise ValueError(
                    "'Someone else' needs the new entity's name; type a name. "
                    "Nothing was changed."
                )
            return _store_edit_answer(kind, normalized, target_uid, reason, note_uids, paths, items, {"entity": str(extra)}, store_edit)
    if kind == "task" and normalized == "Edit":
        if not str(extra or "").strip():
            raise ValueError(
                "'Edit' needs the edit text; type the change. Nothing was changed."
            )
        return _store_edit_answer(kind, normalized, target_uid, reason, note_uids, paths, items, str(extra), store_edit)
    if kind == "node":
        if normalized == "Change type":
            if not str(extra or "").strip():
                raise ValueError(
                    "'Change type' needs the new type; type it. Nothing was changed."
                )
            return _store_edit_answer(kind, normalized, target_uid, reason, note_uids, paths, items, {"type": str(extra)}, store_edit)

    # Delete: task and node items are never merged, so exactly one note.
    if kind in ("task", "node") and normalized == "Delete":
        if len(note_uids) != 1:
            raise ValueError("Delete applies to a single note; task/node items are never merged across notes.")
        return delete(note_uids[0])

    # Merge: fold every duplicate into the target, as one commit.
    if kind == "duplicate" and normalized == "Merge":
        return _merge_duplicates(target_uid, note_uids, paths, items, reason)

    # Everything left resolves the item(s) — and, for relation answers, re-points
    # or drops the relation edge — on every note, committed together as one change.
    writes: dict = {}
    notes: list = []
    for uid in note_uids:
        p = paths[uid]
        item = items[uid]
        fm, body = _read_note(p)
        entry = {"uid": uid, "path": str(p)}
        if kind == "relation":
            if normalized == "Yes" and extra:
                _repoint_relations(fm, target_uid, extra)
                entry["from"] = target_uid
                entry["to"] = extra
            elif normalized == "Remove the link":
                _drop_relation_edge(fm, target_uid)
                entry["from"] = target_uid
        removed_items = _drop_review_items_from_fm(fm, item)
        if removed_items:
            entry["removed"] = removed_items[0]
            entry["removed_count"] = len(removed_items)
            entry["remaining"] = _review_remaining(fm)
        writes[p] = _bump_and_serialize(fm, body)
        notes.append(entry)

    out = {
        "kind": kind,
        "answer": normalized,
        "target_uid": target_uid,
        "note_uids": list(note_uids),
        "notes": notes,
    }
    if kind == "relation" and normalized == "Yes" and extra:
        out["relinked"] = True
        out["from"] = target_uid
        out["to"] = extra
        message = f"Re-link review relation on {len(note_uids)} note(s)"
    elif kind == "relation" and normalized == "Remove the link":
        out["unlinked"] = True
        out["from"] = target_uid
        message = f"Remove review relation on {len(note_uids)} note(s)"
    else:
        out["resolved"] = True
        message = f"Resolve review item on {len(note_uids)} note(s)"
    _commit_note_writes(writes, message, out)
    return out


def _normalize_entity_name(name) -> str:
    """Case- and whitespace-insensitive key for an entity name, the same
    normalization the graph's mention resolver uses."""
    return re.sub(r"\s+", " ", str(name)).strip().lower()


class _AmbiguousEntityName(Exception):
    """More than one node of the requested kind matches the typed name exactly."""


def _exact_name_matches(name: str, type: Optional[str] = None, subtype: Optional[str] = None, exclude_uid: Optional[str] = None) -> list[str]:
    """The uids of nodes of the given kind whose title or alias equals `name`
    exactly (case- and whitespace-insensitive), in graph order. A partial hit
    ("John" inside "John Smith") is a different thing and is not returned.
    `exclude_uid` is never returned: a "Someone else" edit must not match the
    very node the user rejected."""
    types = [type] if type else ["entity"]
    graph.get(_vault_root())
    hits = [
        hit for hit in graph.resolve_mentions([name], types=types)["found"]
        if hit.get("via") in ("title", "alias")
    ]
    if exclude_uid:
        hits = [hit for hit in hits if str(hit.get("uid") or "") != str(exclude_uid)]
    if subtype:
        g = graph.get(_vault_root())
        hits = [
            hit for hit in hits
            if str((g.nodes.get(hit["uid"]) or {}).get("subtype") or "") == str(subtype)
        ]
    return [hit["uid"] for hit in hits]


def _existing_entity_uid(name: str, type: Optional[str] = None, subtype: Optional[str] = None, exclude_uid: Optional[str] = None) -> Optional[str]:
    """The uid of an existing node of the target's kind whose title or alias
    equals `name` (case- and whitespace-insensitive), or None when none exists.
    Raises `_AmbiguousEntityName` when MORE THAN ONE node matches exactly, so a
    caller never picks one of several and clears the review mark. `exclude_uid`
    (the rejected target) never counts as a match."""
    matches = _exact_name_matches(name, type, subtype, exclude_uid=exclude_uid)
    if len(matches) > 1:
        raise _AmbiguousEntityName(len(matches))
    return matches[0] if matches else None


def _build_entity_file(name: str, type: str = "entity", subtype: Optional[str] = None):
    """Construct the node `save` would write for a typed name, without writing
    it, so the node and the notes that link to it land in ONE commit. Returns
    (uid, path, content_bytes), or None when the type cannot be built as a valid
    node (an unknown type, or a required field with no sensible default)."""
    from loci.tools.write_file import free_filename

    registry = get_registry(_vault_root())
    type_def = registry.get(type)
    if type_def is None:
        return None
    uid = _generate_uid()
    root = _vault_root()
    path = root / free_filename(root, name)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    frontmatter = {
        "uid": uid,
        "type": type,
        "title": str(name),
        "author": "self",
        "state": "active",
        "created_at": now,
        "updated_at": now,
        "archived_at": None,
        "tags": [],
        "domains": [],
        "summary": None,
        "relations": [],
        "references": [],
    }
    subtype_field = next(
        (f for f in type_def.required_fields + type_def.optional_fields if f.name == "subtype"),
        None,
    )
    if subtype_field is not None and subtype_field.type == "enum":
        valid = set(subtype_field.values or [])
        frontmatter["subtype"] = subtype if subtype in valid else _field_default(subtype_field)
    for field in type_def.required_fields:
        if field.name == "subtype":
            continue    # set above
        if field.name not in frontmatter:
            frontmatter[field.name] = _field_default(field)
    errors = validate_required_fields(type_def, frontmatter, subtype=frontmatter.get("subtype"))
    if errors:
        return None
    content = serialize_frontmatter(frontmatter) + "\n" + f"# {name}\n"
    return uid, path, content.encode("utf-8")


def _target_note_kind(target_uid: Optional[str]) -> tuple:
    """The (type, subtype) of the note a relation edit's item points at, read
    straight from the note's frontmatter so a stale graph index cannot hide it.
    Returns ("", "") when the target cannot be found or read."""
    if not target_uid:
        return "", ""
    try:
        p = _resolve_vault_path(str(target_uid))
        if not p.exists() or p.is_dir():
            return "", ""
        fm, _ = load_frontmatter(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, FileNotFoundError):
        return "", ""
    if not fm:
        return "", ""
    return str(fm.get("type") or ""), str(fm.get("subtype") or "")


def _field_default(field) -> object:
    """A valid placeholder for one required field when a node is built or
    re-typed with no value given. An enum field takes its first listed value;
    array, boolean and datetime fields take an empty/neutral value. A required
    string (`source_url`, `subject_uid`) has no sensible placeholder, so it
    returns None — validation then fails and the edit is left unapplied."""
    if field.type == "enum":
        return (field.values or [""])[0]
    if field.type == "array":
        return []
    if field.type == "boolean":
        return False
    if field.type == "datetime":
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None     # string


def _enum_member(value, valid: set) -> bool:
    """True when `value` is a member of `valid`; False when it is not, or when it
    is unhashable (a hand-edited list or dict under an enum field) and cannot be
    compared."""
    try:
        return value in valid
    except TypeError:
        return False


def _change_type_valid(fm: dict, new_type: str) -> Optional[str]:
    """Mutate `fm` in place to carry `new_type` with a valid field shape,
    returning None on success or an error string when it cannot be made valid
    (an unknown type, or required fields with no sensible default).

    The change drops a `subtype` the new type does not allow — a task's
    `subtype: chore` does not ride along onto a project, which has no subtype —
    and fills the new type's required fields. `fm['type']` is only set when the
    result validates, so a failure leaves the note untouched."""
    registry = get_registry(_vault_root())
    type_def = registry.get(new_type)
    if type_def is None:
        return f"unknown type {new_type!r}"
    subtype_field = next(
        (f for f in type_def.required_fields + type_def.optional_fields if f.name == "subtype"),
        None,
    )
    valid_subtypes = (
        set(subtype_field.values or [])
        if subtype_field is not None and subtype_field.type == "enum"
        else None
    )
    if fm.get("subtype") is not None and (
        valid_subtypes is None or not _enum_member(fm["subtype"], valid_subtypes)
    ):
        fm.pop("subtype", None)
    for field in type_def.required_fields:
        current = fm.get(field.name)
        if field.type == "enum":
            valid = set(field.values or [])
            if current is None or not _enum_member(current, valid):
                fm[field.name] = _field_default(field)
        elif current is None:
            fm[field.name] = _field_default(field)
    try:
        errors = validate_required_fields(type_def, fm, subtype=fm.get("subtype"))
    except Exception as exc:    # e.g. an unhashable enum value: leave it for the user, not a crash
        return f"the fields could not be checked: {exc}"
    if errors:
        return "; ".join(errors)
    fm["type"] = new_type
    return None


@_serialized
def apply_stored_edits() -> dict:
    """Apply the stored edits `stored_edits()` returns, as ONE commit per edit
    group, and return ``{"applied": N, "unapplied": [...]}``.

    This is the correct application of the edits the web app stored with
    ``apply_review_answer(..., store_edit=True)`` — the wrong-link and
    duplicate-entity bugs the agent hit by applying them by hand are what this
    fixes:

      * ``{"entity": <name>}`` (relation "Someone else" / "Another <type>"):
        grouped by normalized name AND by the item's target uid. For each group
        an existing node of the TARGET's kind (type and subtype) with that name
        is reused first — even when the kind is ask-first, because linking to an
        existing node needs no creation. Only when none exists is ONE such node
        created, and then never one per note and never a hardcoded person: a
        target whose kind is ask-first (e.g. `project`) or cannot be built
        safely is NOT created, and the entries are returned under `unapplied`
        with their review items intact, so the user decides. A name that matches
        more than one existing node of that kind is likewise returned under
        `unapplied` rather than picking one and clearing the mark. Every note in
        the group then has its relation edge whose uid equals the item's uid
        re-pointed to the resolved node (duplicates dropped), and the review
        item is resolved. The old target uid edge is never left behind.
      * ``{"type": X}`` (node "Change type"): the note's `type` is changed to X
        only when X is a known type and the result can be made valid — an
        unknown type, or one whose required fields have no sensible default, is
        returned under `unapplied` with the item intact. On a valid change the
        note's `subtype` is dropped when the new type does not allow it, and the
        new type's required fields are filled in.
      * a plain string (task "Edit"): returned under ``unapplied`` as
        ``{"uid", "item", "edit", "reason"}`` for the agent to map to the
        concrete field it names (``due_date``, ``status``, or ``title``) and
        resolve the review item itself.

    Every ``unapplied`` entry carries a ``reason`` string saying why this tool
    did not apply it — a string edit that names a field the agent maps and
    applies, an ask-first or unbuildable target with no existing node to link
    to, an ambiguous name, or an invalid type change — so the daily skill can
    report it and keep the item for the user. An existing ask-first node IS
    linked: only creating one is refused.

    These edits are decisions the user already stored via the review UI, so the
    call needs no user confirmation: applying them follows the user's stored
    instruction rather than deciding it.
    """
    entity_groups: dict = {}   # (normalized name, target uid) -> {"name", "target_uid", "notes": [...]}
    type_edits: list = []      # [(entry, new_type), ...]
    unapplied: list = []

    for entry in stored_edits():
        edit = entry["item"].get("edit")
        if isinstance(edit, dict) and "entity" in edit:
            name = str(edit["entity"])
            target_uid = str(entry["item"].get("uid") or "")
            key = (_normalize_entity_name(name), target_uid)
            group = entity_groups.setdefault(
                key, {"name": name, "target_uid": target_uid, "notes": []}
            )
            group["notes"].append(entry)
        elif isinstance(edit, dict) and "type" in edit:
            type_edits.append((entry, str(edit["type"])))
        elif isinstance(edit, str):
            unapplied.append({
                "uid": entry["uid"],
                "item": entry["item"],
                "edit": edit,
                "reason": "a task 'Edit' is a prose edit the agent applies, not this tool",
            })

    applied = 0
    entity_uid_cache: dict = {}   # (name, type, subtype) -> uid, so one name never makes two of the same kind
    created_files: dict = {}      # uid -> (path, bytes) for nodes created this call

    for key in sorted(entity_groups):
        group = entity_groups[key]
        name = group["name"]
        target_uid = group["target_uid"]
        target_type, target_subtype = _target_note_kind(target_uid)
        if not target_type:
            reason = "the target note could not be read, so its kind is unknown"
            for note in group["notes"]:
                unapplied.append({
                    "uid": note["uid"], "item": note["item"], "edit": {"entity": name}, "reason": reason,
                })
            continue
        cache_key = (_normalize_entity_name(name), target_type, target_subtype)
        entity_uid = entity_uid_cache.get(cache_key)
        # The rejected target must never be reused: if the cached uid for this
        # name is the very node this group's user rejected, resolve again
        # excluding it (which either finds a different node or creates a new one).
        if entity_uid is None or entity_uid == target_uid:
            # Search for an existing node FIRST, whatever the kind: an exact
            # match is a link to a node that already exists, which needs no
            # creation and so no ask-first permission.
            try:
                entity_uid = _existing_entity_uid(name, target_type, target_subtype, exclude_uid=target_uid)
            except _AmbiguousEntityName:
                for note in group["notes"]:
                    unapplied.append({
                        "uid": note["uid"], "item": note["item"], "edit": {"entity": name},
                        "reason": "more than one existing node of the target's kind matches the name",
                    })
                continue
            if entity_uid is None:
                # No existing node to link to: creation is needed, and an
                # ask-first kind (or one that cannot be built safely) is not
                # created without asking.
                if not behavior_rules.save_is_automatic(target_type, target_subtype or None):
                    for note in group["notes"]:
                        unapplied.append({
                            "uid": note["uid"], "item": note["item"], "edit": {"entity": name},
                            "reason": f"{target_type} is an ask-first kind, so Loci does not create it without asking",
                        })
                    continue
                built = _build_entity_file(name, target_type, target_subtype)
                if built is None:
                    for note in group["notes"]:
                        unapplied.append({
                            "uid": note["uid"], "item": note["item"], "edit": {"entity": name},
                            "reason": f"a {target_type} node could not be built from the name "
                                      "(a required field has no sensible default)",
                        })
                    continue
                entity_uid, entity_path, entity_bytes = built
                created_files[entity_uid] = (entity_path, entity_bytes)
            entity_uid_cache[cache_key] = entity_uid

        writes: dict = {}
        notes: list = []
        for note in group["notes"]:
            p = _resolve_vault_path(note["uid"])
            if not p.exists():
                raise FileNotFoundError(f"Vault file not found: {p}")
            fm, body = _read_note(p)
            _repoint_relations(fm, target_uid, entity_uid)
            _drop_review_items_from_fm(fm, note["item"])
            writes[p] = _bump_and_serialize(fm, body)
            notes.append({"uid": note["uid"], "path": str(p), "linked_to": entity_uid})

        entity_file = created_files.pop(entity_uid, None)   # write it exactly once
        out = {
            "entity": name,
            "entity_uid": entity_uid,
            "created_entity": entity_file is not None,
            "note_uids": [n["uid"] for n in notes],
            "notes": notes,
        }
        if entity_file is not None:
            writes[entity_file[0]] = entity_file[1]
        _commit_note_writes(writes, f"Apply stored relation edit: link to {name} ({entity_uid})", out)
        applied += len(notes)

    for entry, new_type in type_edits:
        p = _resolve_vault_path(entry["uid"])
        if not p.exists():
            raise FileNotFoundError(f"Vault file not found: {p}")
        fm, body = _read_note(p)
        error = _change_type_valid(fm, new_type)
        if error is not None:
            unapplied.append({
                "uid": entry["uid"], "item": entry["item"], "edit": {"type": new_type}, "reason": error,
            })
            continue
        _drop_review_items_from_fm(fm, entry["item"])
        out = {"uid": entry["uid"], "path": str(p), "type": new_type}
        _commit_note_writes({p: _bump_and_serialize(fm, body)}, f"Apply stored type edit on {p.name}", out)
        applied += 1

    return {"applied": applied, "unapplied": unapplied}


def app_version() -> str:
    """
    The installed distribution's version.

    Read from package metadata rather than by parsing pyproject.toml: an
    installed Loci has no pyproject.toml next to it, and this is what
    /api/health reports to the UI. pyproject.toml is still the single source
    of truth — the build backend copies `version` into the metadata this reads.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("loci-vault")
    except PackageNotFoundError:  # pragma: no cover — running from a bare tree
        return "unknown"


# A line of the user's `vault/skills/loci-save.md` overlay blocks automatic
# saving only when it names a save/write/record action AND a
# confirm/approve/ask/consent/yes/wait/until word. Matched case-insensitively
# after normalising curly apostrophes, so hand-written prose is caught however
# it is capitalised or quoted — and "don't write summaries longer than five
# lines" (no confirm word) is not mistaken for a rule against automatic saving.
# Word boundaries keep "ask" from matching inside "task". "before", "check" and
# "перед" are deliberately *not* confirm words: on their own they flag rules
# FOR automatic saving ("Check for duplicates before saving", "Before saving,
# search for duplicates"), not rules against it.
#
# A line that says the opposite — save *without* asking, never ask, don't ask —
# must not be flagged: it is a rule FOR automatic saving, not against it. The
# tell is which verb the negation lands on. "save … without asking", "never ask",
# "don't ask" or "не спрашивай" negate the *asking* and mean automatic saving,
# while "do not write … without asking" negates the *save* and still blocks —
# the user is asking to be asked. So a line is dropped only when it negates
# asking without also negating the save.
_BLOCKING_SAVE_VERB_RE = re.compile(
    r"\b(?:save|saves|saving|saved|write|writes|writing|wrote|written|"
    r"record|records|recording|recorded|сохран\w*|запис\w*|запиш\w*)\b",
    re.IGNORECASE,
)

_BLOCKING_CONFIRM_RE = re.compile(
    r"\b(?:confirm|confirmation|confirmed|approve|approval|approved|"
    r"ask|asking|asked|consent|yes|wait|waiting|until|unless|till|"
    r"подтверж\w*|спроси\w*|спрашив\w*|соглас\w*)\b"
    r"|пока не|без моего"
    r"|check\s+with\s+me\b"
    r"|I\s+say\s+so\b"
    r"|my\s+(?:ok|okay)\b",
    re.IGNORECASE,
)

_BLOCKING_NEGATED_SAVE_RE = re.compile(
    r"\b(?:do\s+not|don'?t|never|не)\b\s+"
    r"\b(?:save|saves|saving|saved|write|writes|writing|wrote|written|"
    r"record|records|recording|recorded|сохран\w*|запис\w*|запиш\w*)\b",
    re.IGNORECASE,
)

_BLOCKING_NEGATED_ASK_RE = re.compile(
    r"without\s+(?:asking|ask|confirm\w*|check\w*)\b"
    r"|never\s+(?:ask\w*|confirm\w*|check\w*)\b"
    r"|(?:do\s+not|don'?t)\s+ask\w*\b"
    r"|не\s+(?:спрашив\w*|спроси\w*|подтвержд\w*)\b"
    r"|без\s+(?:вопрос\w*|запрос\w*|спрос\w*)\b",
    re.IGNORECASE,
)


def _blocking_overlay_lines(root: Optional[Path]) -> list[str]:
    """Lines of the user's `vault/skills/loci-save.md` that block automatic saving.

    Read from the overlay file itself, never the packaged seed: a missing vault
    or a missing overlay means there is nothing to change, so the result is
    empty and setup reports the item done.
    """
    if root is None:
        return []
    overlay = skill_assembly.overlay_path(root, "loci-save")
    if not overlay.is_file():
        return []
    try:
        text = overlay.read_text(encoding="utf-8")
    except OSError:  # pragma: no cover — an unreadable overlay reads as absent
        return []
    result = []
    for line in text.splitlines():
        normalised = line.replace("\u2019", "'").replace("\u2018", "'")
        if (
            _BLOCKING_SAVE_VERB_RE.search(normalised)
            and _BLOCKING_CONFIRM_RE.search(normalised)
            and not (
                _BLOCKING_NEGATED_ASK_RE.search(normalised)
                and not _BLOCKING_NEGATED_SAVE_RE.search(normalised)
            )
        ):
            result.append(line)
    return result


def setup_status() -> dict:
    """
    What Loci can determine about setup for the connected app.

    The setup card and its text fallback render from this. `vault` says whether
    a vault is configured and where; `automatic_saving` and `ask_first` are the
    effective save policy (resolved the same way the review gate reads it);
    `review_forced` is the global `review_before_save` force, surfaced top-level
    so the Settings page can reflect it without parsing `automatic-saving`;
    `version` is the running Loci; `types` is the full type vocabulary in
    registry order (the settings card's ask-first checkboxes); `items` is the
    checklist the card shows.

    Three items Loci cannot determine on its own — the agent instructions live
    in the app's own memory, the daily summary is a scheduled task the agent
    creates, and the write_vault permission lives in the app's own settings —
    carry `done: null` and a `detail` naming what the user or agent must do.
    The three Loci can determine (`vault`, `automatic_saving`, `old-rules`)
    carry a real `done` and their current value in `detail`.
    """
    root, _pinned = resolve_configured_root()
    vault_set = root is not None
    vault_path = str(root) if root is not None else None

    policy = behavior_rules.load(root)
    automatic = behavior_rules._as_bool(policy.get("automatic_saving", False))
    raw_ask_first = policy.get("ask_first")
    if isinstance(raw_ask_first, list):
        ask_first = [str(x) for x in raw_ask_first]
    elif raw_ask_first:
        ask_first = [str(raw_ask_first)]
    else:
        ask_first = []

    saving_detail = "Automatic saving is on" if automatic else "Automatic saving is off"
    if ask_first:
        saving_detail += f"; ask-first: {', '.join(ask_first)}"

    from loci import review_gate

    review_forced = review_gate.review_required()

    blocking_lines = _blocking_overlay_lines(root)

    items = [
        {
            "id": "vault",
            "label": "Vault location",
            "done": vault_set,
            "detail": vault_path
            if vault_set
            else "Point Loci at a vault directory with set_vault_root.",
        },
        {
            "id": "automatic-saving",
            "label": "Automatic saving",
            "done": automatic and not review_forced,
            "detail": (
                "The `review_before_save` setting is on, so Loci asks before saving "
                "every type and this file is ignored. Unset `review_before_save` (or "
                "`LOCI_REVIEW_BEFORE_SAVE`) to turn automatic saving back on."
                if review_forced
                else saving_detail
            ),
        },
        {
            "id": "old-rules",
            "label": "Old rules",
            "done": not blocking_lines,
            "detail": "\n".join(blocking_lines)
            if blocking_lines
            else "No rules block automatic saving.",
        },
        {
            "id": "agent-instructions",
            "label": "Agent instructions",
            "done": None,
            "detail": "Save the agent-instructions text in this app's memory.",
        },
        {
            "id": "daily-summary",
            "label": "Daily summary",
            "done": None,
            "detail": 'Create a scheduled task that says "Read the Loci skill loci-daily and follow it".',
        },
        {
            "id": "app-permission",
            "label": "App permission",
            "done": None,
            "detail": "Allow the write_vault tool in this app's permissions.",
        },
    ]

    # The type vocabulary the settings card offers as its ask-first checkboxes,
    # in registry order (canonical first, then user-defined) — the same list the
    # Settings page reads through /api/types. The registry falls back to the
    # packaged references when no vault is configured, so this works with no
    # vault, exactly like the rest of setup_status.
    types = [td.name for td in get_registry(root).types()]

    return {
        "vault": {"set": vault_set, "path": vault_path},
        "automatic_saving": automatic,
        "ask_first": ask_first,
        "review_forced": review_forced,
        "version": app_version(),
        "types": types,
        "items": items,
    }


def set_vault_root(path: str, create: bool = True) -> dict:
    """
    Point Loci at the user's vault directory and make it usable in one call.

    Records the path, creates the directory when asked, seeds or upgrades the
    meta files, and clears the caches — so the next call works with no restart.
    Returns {vault_root, created, had_vault, configured_at}, plus `notice` when
    adopting the vault moved files the user owns. `had_vault` is True when the
    folder already held a vault (a `meta/` dir or a version marker) before the
    call, False otherwise. Raises ValueError on a path that
    cannot be used, and VaultNotReady when the deployment pins the root.
    """
    return _vault_init_set_vault_root(path, create)


def inspect_vault_path(path: str) -> dict:
    """
    Describe a candidate vault directory without writing anything.

    Returns {"exists": bool, "had_vault": bool, "empty": bool}: whether the
    folder already exists, whether it already holds a vault (a `meta/` dir or
    the meta-version marker), and whether it is empty. A missing folder counts
    as empty, so the UI treats it as "new"; an existing non-vault folder that
    is non-empty is what the UI asks the user to confirm before adopting.
    Read-only — the web app calls this before POST /api/vault-root so it can say
    what the folder is *before* creating or adopting it. Raises ValueError on a
    path that cannot be used.
    """
    raw = (path or "").strip()
    if not raw:
        raise ValueError("A vault path is required. Ask the user where the vault should live.")
    try:
        root = expand_user_path(raw)
    except (RuntimeError, KeyError):
        raise ValueError(
            f"Could not work out what {raw} expands to. Ask for a path starting with / or ~/."
        )
    if not root.is_absolute():
        raise ValueError(f"{root} is not an absolute path. Ask for one starting with / or ~/.")
    exists = root.exists()
    had_vault = (root / "meta").is_dir() or (root / "meta" / VERSION_MARKER).exists()
    empty = not exists or (root.is_dir() and not any(root.iterdir()))
    return {"exists": exists, "had_vault": had_vault, "empty": empty}


def read_meta(file: str) -> str:
    """
    Read a vault meta file.
    file: type-dictionary | type-decision | tag-dictionary | field-dictionary |
          relation-dictionary | relation-dictionary-user | foreign-definitions |
          ontology | ontology-user | scheme-dictionary | scheme-dictionary-user |
          ontology-guide | has-asset-guide | update-workflow | agent-instructions |
          behavior | config
    """
    if file == "config":
        cfg = load_config() or {}
        return f"app_version: {app_version()}\nvault_root: {cfg.get('vault_root', '')}\n"

    if file == "agent-instructions" and resolve_configured_root()[0] is None:
        # The setup card's "Copy text" runs before the user has chosen a vault,
        # so this file must answer pre-vault exactly like config: the packaged
        # copy. (With a vault, the file_map path below still reads
        # vault/meta/agent-instructions.md, falling back to this same file.)
        fallback = REFERENCES_DIR / "agent-instructions.md"
        if fallback.exists():
            return fallback.read_text(encoding="utf-8")
        raise FileNotFoundError(f"Meta file not found: {fallback}")

    vault_root = _vault_root()
    if file == "behavior":
        # The user's save policy is not a meta/ file: it lives in
        # vault/skills/behavior.yaml, seeded once from references/behavior.yaml.
        # Serve the effective policy the review gate actually enforces, resolved
        # the same way behavior_rules.load() resolves it (vault file first, the
        # packaged default underneath), so the ask-first list the agent reads is
        # the same one the server acts on — plus the current `review_before_save`
        # from review_gate.review_required(), the global force the gate also reads.
        from loci import review_gate
        from loci.tools import behavior_rules

        policy = behavior_rules.load(vault_root)
        policy["review_before_save"] = review_gate.review_required()
        return yaml.safe_dump(policy, sort_keys=False, allow_unicode=True)
    file_map = {
        "type-dictionary":           vault_root / "meta" / "type-dictionary.md",
        "type-decision":             vault_root / "meta" / "type-decision.md",
        "tag-dictionary":            vault_root / "meta" / "tag-dictionary.md",
        "field-dictionary":          vault_root / "meta" / "field-dictionary.md",
        "relation-dictionary":       vault_root / "meta" / "relation-dictionary.yaml",
        "relation-dictionary-user":  vault_root / "meta" / "relation-dictionary-user.yaml",
        "foreign-definitions":       vault_root / "meta" / "foreign-definitions.md",
        "ontology":                  vault_root / "meta" / "ontology.yaml",
        "ontology-user":             vault_root / "meta" / "ontology-user.yaml",
        "scheme-dictionary":         vault_root / "meta" / "scheme-dictionary.yaml",
        "scheme-dictionary-user":    vault_root / "meta" / "scheme-dictionary-user.yaml",
        "ontology-guide":            vault_root / "meta" / "ontology-guide.md",
        "has-asset-guide":           vault_root / "meta" / "has-asset-guide.md",
        "update-workflow":           vault_root / "meta" / "update-workflow.md",
        "agent-instructions":        vault_root / "meta" / "agent-instructions.md",
    }
    p = file_map.get(file)
    if not p:
        raise ValueError(f"Unknown meta file: {file!r}")
    if not p.exists():
        # Vaults that were never seeded fall back to the canonical copy in
        # references/ — every meta file keeps its basename there, so this
        # covers each key in file_map and any key added to it later. This is
        # the same fallback the registries apply when loading their YAML, so
        # what the model reads matches what write/lint validate against.
        fallback = REFERENCES_DIR / p.name
        if fallback.exists():
            return fallback.read_text(encoding="utf-8")
        raise FileNotFoundError(f"Meta file not found: {p}")
    return p.read_text(encoding="utf-8")


def fetch_url_metadata(url: str) -> dict:
    """
    Lightly fetch a URL and extract title, site name, and description.
    Used for bookmark saves — does not return full page content.
    Returns {url, title, site_name, description} or adds an "error" key on failure.
    """
    import httpx
    from html.parser import HTMLParser

    class _MetaParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.title = None
            self.site_name = None
            self.description = None
            self._in_title = False

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "title":
                self._in_title = True
            elif tag == "meta":
                name = attrs.get("name", "").lower()
                prop = attrs.get("property", "").lower()
                content = attrs.get("content", "")
                if prop == "og:title" and not self.title:
                    self.title = content
                elif prop == "og:site_name":
                    self.site_name = content
                elif prop == "og:description" and not self.description:
                    self.description = content
                elif name == "description" and not self.description:
                    self.description = content

        def handle_data(self, data):
            if self._in_title and not self.title:
                self.title = data.strip()

        def handle_endtag(self, tag):
            if tag == "title":
                self._in_title = False

    try:
        response = httpx.get(url, follow_redirects=True, timeout=10,
                             headers={"User-Agent": "Mozilla/5.0 (compatible; Loci/1.0)"})
        response.raise_for_status()
        parser = _MetaParser()
        parser.feed(response.text)
        return {
            "url": url,
            "title": parser.title or url,
            "site_name": parser.site_name,
            "description": parser.description,
        }
    except Exception as e:
        return {"url": url, "title": url, "site_name": None, "description": None, "error": str(e)}


def scan_directory(path: str, recursive: bool = False) -> dict:
    """
    Scan a directory for files and identify which already have vault nodes
    with a has_asset local location pointing to them.
    Returns {directory, total_files, unregistered: [...], registered: [...]}.
    """
    from loci.tools.directory_scanner import scan_directory as _scan_directory
    return _scan_directory(path, _vault_root(), recursive)


def read_skill(skill: str = "loci-save") -> str:
    """
    The assembled skill: packaged procedure plus the user's additions from
    vault/skills/<skill>.md. Works with no vault configured — the packaged
    half is what tells the model to ask for one — and says so in place of the
    additions. The procedure is the translation when `language` is set to one
    that ships (config.yml or LOCI_LANGUAGE) and the skill has been translated.
    """
    try:
        vault_root = _vault_root()
    except RuntimeError:
        vault_root = None
    return skill_assembly.assemble(skill, vault_root, get_language())


def validate_type(name: str, extends: str, fields: list[dict] = None) -> dict:
    """
    Validate a proposed user type definition without writing anything.
    Returns {"valid": bool, "errors": [...], "resolved_fields": {...}}.
    """
    return get_registry(_vault_root()).validate_user_type(name, extends, fields)


def lint_vault() -> dict:
    """
    Run the vault linter over all vault files.
    Returns {"errors": [...], "warnings": [...], "stats": {...}}.
    """
    return _lint_vault(_vault_root())


@_serialized
def update_behavior(automatic_saving: bool, ask_first: Optional[list] = None) -> dict:
    """
    Write the user's save policy — vault/skills/behavior.yaml — setting
    `automatic_saving` and `ask_first` to the given values while preserving the
    user's `types:` overrides and any other top-level keys already in the file.
    Creates the file when it is absent.

    `ask_first` is None means "leave the existing list as it is"; a fresh file
    then seeds the packaged default (["project"]). Pass [] to clear it.

    Returns {path, automatic_saving, ask_first}.
    """
    vault_root = _vault_root()
    p = vault_root / "skills" / "behavior.yaml"

    if ask_first is not None:
        valid = get_registry(vault_root).type_names()
        unknown = sorted({str(t) for t in ask_first if str(t) not in valid})
        if unknown:
            raise ValueError(
                f"Unknown ask-first type(s): {', '.join(unknown)}. "
                f"Valid types: {', '.join(sorted(valid))}."
            )

    if p.exists():
        try:
            loaded = yaml.safe_load(p.read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError) as e:
            raise ValueError(
                f"Cannot update vault/skills/behavior.yaml: it exists but could "
                f"not be read as YAML, so it was left unchanged ({e})."
            ) from e
        # An empty file (or one of comments only) parses to None — that is the
        # default, not a mapping, and the write below seeds it like a fresh file.
        if loaded is None:
            data = {}
        elif not isinstance(loaded, dict):
            raise ValueError(
                "Cannot update vault/skills/behavior.yaml: it exists but is not "
                "a YAML mapping, so it was left unchanged."
            )
        else:
            data = loaded
    else:
        data = {}

    if not data:
        data = {
            "automatic_saving": bool(automatic_saving),
            "ask_first": list(ask_first) if ask_first is not None else ["project"],
            "types": {},
        }
    else:
        data["automatic_saving"] = bool(automatic_saving)
        if ask_first is not None:
            data["ask_first"] = list(ask_first)
        data.setdefault("types", {})

    p.parent.mkdir(parents=True, exist_ok=True)
    _before_write(p)
    fs_retry.write_utf8(p, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    _record("Update behavior policy", p)
    return {
        "path": str(p),
        "automatic_saving": data["automatic_saving"],
        "ask_first": data.get("ask_first"),
    }


@_serialized
def write_skill(content: str, skill: str = "loci-save", append: bool = False) -> str:
    """
    Write the user's additions for a skill — vault/skills/<skill>.md, the
    file read_skill appends to the packaged procedure. Returns the path written.

    Only that file. The packaged procedure ships inside the wheel and is
    replaced on upgrade, so an edit there was lost on the next install; the
    overlay lives in the vault, which is the user's, and is never reseeded.

    The file may start with frontmatter declaring policy overrides:
    `overrides: [review_before_save]` — knobs: automatic_saving, ask_first,
    review_before_save. read_skill compares each declared override with the
    current save policy and states a disagreement above the additions; an
    unknown name is reported on read and by the write_skill tool, and a
    malformed block is shown as written. Replacing the file without an
    `overrides:` block keeps the declaration it already has; `overrides: []`
    clears it, and appending an `overrides:` block joins the top.
    """
    _before_write(skill_assembly.overlay_path(_vault_root(), skill))
    p = skill_assembly.write_overlay(_vault_root(), skill, content, append=append)
    _record(f"Update skill overlay: {skill}", p)
    return str(p)


@_serialized
def write_meta(file: str, content: str) -> str:
    """
    Overwrite a vault meta file. Returns the path written.
    file: tag-dictionary | foreign-definitions | ontology-user
    (type-dictionary, ontology, and config are read-only via this API)
    """
    vault_root = _vault_root()
    file_map = {
        "tag-dictionary":      vault_root / "meta" / "tag-dictionary.md",
        "foreign-definitions": vault_root / "meta" / "foreign-definitions.md",
        "ontology-user":       vault_root / "meta" / "ontology-user.yaml",
    }
    p = file_map.get(file)
    if not p:
        raise ValueError(
            f"Unknown or read-only meta file: {file!r}. "
            f"Writable files: tag-dictionary, foreign-definitions, ontology-user"
        )
    # read_meta falls back to references/ for a vault that was never seeded, so
    # the model can reach this call with no meta/ directory on disk. Create it
    # rather than failing the write with a bare FileNotFoundError.
    p.parent.mkdir(parents=True, exist_ok=True)
    _before_write(p)
    fs_retry.write_utf8(p, content)
    _record(f"Update meta: {file}", p)
    return str(p)


# ---------------------------------------------------------------------------
# Vault history: view and restore
# ---------------------------------------------------------------------------

def _history_path(ref: str) -> Path:
    """Path for a history request. Unlike _resolve_vault_path this also finds a
    node whose file is gone — a deleted node is exactly what history is for —
    by asking history which file last carried the uid."""
    try:
        return _resolve_vault_path(ref)
    except FileNotFoundError:
        uid = ref.strip()
        if _UID_RE.fullmatch(uid):
            found = vault_history.find_path(_vault_root(), uid)
            if found:
                return _vault_root() / found
        raise


def _history_node(ref: str) -> tuple[Optional[str], list[Path]]:
    """(uid, paths) of a history request. The paths are every path the node has
    had, the newest first: the file now (or the last one, for a deleted node),
    then the paths it had before a rename or move. The uid is None when it cannot
    be known (a file without one, or a path history never saw)."""
    root = _vault_root()
    first = _history_path(ref)
    uid = ref.strip() if _UID_RE.fullmatch(ref.strip()) else None
    if uid is None and first.is_file():
        try:
            fm, _ = load_frontmatter(first.read_text(encoding="utf-8"))
            uid = str((fm or {}).get("uid") or "") or None
        except (OSError, UnicodeDecodeError, ValueError):
            uid = None
    elif uid is None:
        # A path whose file is gone: renamed, moved or deleted. History knows
        # which note last lived there.
        try:
            uid = vault_history.uid_at_path(root, first)
        except vault_history.HistoryError:
            uid = None
    out = [first]
    for rel in (vault_history.paths_of(root, uid) if uid else []):
        if root / rel not in out:
            out.append(root / rel)
    return uid, out


def _through_paths(ref: str, read):
    """read(path) for the first path of the node that works: a commit from
    before a rename holds the note at its old path."""
    failure = None
    for p in _history_node(ref)[1]:
        try:
            return read(p)
        except vault_history.HistoryError as e:
            failure = failure or e
    raise failure


def _norm_uid(uid) -> str:
    """A uid as compared across a rename: text, trimmed, unquoted, lower case."""
    return str(uid or "").strip().strip("'\"").lower()


def _node_bytes_at(ref: str, commit: str) -> bytes:
    """The bytes of the node right after `commit`, from whichever of its paths held
    it then. A path that held another node at that commit is skipped, so a name
    reused after a rename never restores the wrong note. When the uid of the node
    cannot be found, even in the history, nothing is restored: the check that
    protects against a reused name would have nothing to compare."""
    root = _vault_root()
    uid, paths = _history_node(ref)
    if not uid:
        try:
            uid = vault_history.uid_at_path(root, paths[0])
        except vault_history.HistoryError:
            uid = None
    if not uid:
        raise vault_history.HistoryError(
            f"Cannot tell which node {paths[0].name} is (no uid in the file or in its history), "
            "so a restore could write another node's content there. Restore by uid instead."
        )
    want = _norm_uid(uid)
    failure = None
    for q in paths:
        try:
            data = vault_history.show_bytes(root, commit, q)
        except vault_history.HistoryError as e:
            failure = failure or e
            continue
        try:
            fm, _ = load_frontmatter(data.decode("utf-8", "replace"))
        except ValueError:      # a broken header: this path held something else then
            fm = None
        held = _norm_uid((fm or {}).get("uid"))
        # Asked for by path, a version of that path with no uid at all is returned
        # as it is: restore says "no uid" for it. Asked for by uid, or at an older
        # path, such a version may be another note.
        by_path = not _UID_RE.fullmatch(ref.strip())
        if held != want and not (not held and by_path and q == paths[0]):
            failure = failure or vault_history.HistoryError(
                f"{q.name} at {commit} holds a different node, not {uid}."
            )
            continue
        return data
    raise failure


def history(path: str, limit: int = 20) -> list:
    """
    Commits that touched a node, newest first: [{commit, author, date, subject}].
    Accepts a UID, absolute path or vault-relative path — also for a deleted node.
    A node that was renamed or moved shows the commits of all the paths it had.

    Records edits made outside Loci that are not committed yet (a rename made in
    Finder, say) first, so they show in the list rather than waiting for the
    next write.
    """
    root = _vault_root()
    # Record a rename or edit the watcher has not recorded yet, so the paths the
    # node has had are known before they are looked up. Under the write lock, as
    # restore() and the file watcher do, so the snapshot never reads a file that
    # another process is writing in place (fs_retry writes are not atomic).
    # TODO(perf): this scans the whole vault on every call — rename detection
    # needs both the old and new paths, so it cannot be limited to this node.
    # Same cost restore() pays; on Windows (ctime is not a change time) unchanged
    # files are re-read too. A uid→path (rename) index would let this skip the
    # walk; do not throttle it, or the snapshot would miss the rename it exists
    # to capture.
    with vault_history.write_lock(root):
        if vault_history.snapshot_outside(root):
            graph.invalidate()
    uid, (first, *others) = _history_node(path)
    return vault_history.history(root, first, limit, also=others, uid=uid)


def diff(path: str, commit: str) -> str:
    """The change `commit` made to the node, as a unified diff.

    Like history(), records pending outside edits first, so a commit from before
    an unrecorded rename is still found.
    """
    root = _vault_root()
    # Same as history(): record an unrecorded rename or edit under the write lock
    # before resolving paths. See the TODO(perf) note there.
    with vault_history.write_lock(root):
        if vault_history.snapshot_outside(root):
            graph.invalidate()
    return _through_paths(path, lambda p: vault_history.diff(root, commit, p))


def _reindex_quietly(p: Path) -> bool:
    """Re-index a file that was just written back. The files are the truth and
    the graph is a cache, so a failure here must not fail a restore that has
    already changed the file: log it and leave the graph stale, so the next
    query rebuilds it. Returns True when the graph is up to date."""
    try:
        _reindex_from_file(p)
        return True
    except Exception as e:
        log.warning("graph not updated after restoring %s: %s", p, e)
        return False


def _reindex_from_file(p: Path) -> None:
    """Bring the graph in line with a file written behind the write paths."""
    fm, _ = load_frontmatter(p.read_text(encoding="utf-8"))
    uid = (fm or {}).get("uid")
    if not uid:
        return
    graph.index_node(
        str(uid),
        type=fm.get("type", ""),
        title=fm.get("title", ""),
        tags=tag_hygiene.as_tag_list(fm.get("tags")),
        domains=fm.get("domains", []),
        summary=fm.get("summary", ""),
        state=fm.get("state", "active"),
        source_url=fm.get("source_url", ""),
        subtype=fm.get("subtype", ""),
        aliases=fm.get("aliases", []),
        language=fm.get("language", ""),
        needs_user_review=fm.get("needs_user_review") or [],
        path=str(p),
    )
    graph.index_edges(str(uid), fm.get("relations", []))
    graph.mark_fresh(_vault_root())


def _apply_files(writes: dict, message: str, into: dict, settled=()) -> None:
    """Write `writes` ({path: bytes, or None to delete}) and record them as one
    commit, all or nothing: if a write fails, or history cannot record the
    change, every file is put back as it was and the error is raised. Without
    that a failure would leave files that differ from HEAD, and the next write
    would commit them as an edit "outside Loci"."""
    before = {p: (p.read_bytes() if p.exists() else None) for p in writes}
    made: list[Path] = []       # folders this call creates, removed again on rollback
    for p in writes:
        if writes[p] is not None:
            for parent in p.parents:
                if parent.exists():
                    break
                made.append(parent)
    flagged = vault_history.error_stamp(_vault_root())
    try:
        for p, data in writes.items():
            if data is None:
                fs_retry.unlink(p)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                fs_retry.write_bytes(p, data)
        _record(message, *writes, into=into, settled=settled)
        # No commit is normal when the write changed no bytes. History says it
        # failed by flagging an error, and then the change must not stand. An
        # error flag that was already up before this write is not this write's.
        failure = vault_history.error_stamp(_vault_root())
        if "commit" not in into and failure and failure != flagged:
            raise vault_history.HistoryError(
                f"History could not record the change, so it was not made: {failure[0]}"
            )
    except BaseException:
        if "commit" in into:
            raise       # recorded: the files match HEAD, and putting them back would split the two
        for p, data in before.items():
            try:
                if data is None:
                    fs_retry.unlink(p)
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    fs_retry.write_bytes(p, data)
            except OSError as e:
                log.error("could not put %s back after a failed write: %s", p, e)
        for folder in sorted(set(made), key=lambda d: len(d.parts), reverse=True):
            try:
                folder.rmdir()
            except OSError:
                pass        # not empty or already gone
        raise


def _prune_empty_parents(path: Path, root: Path) -> None:
    """Remove the folders a deleted file leaves empty, up to but not including
    the vault root, so an undone save leaves no stray folder behind."""
    for parent in path.parents:
        if parent == root or root not in parent.parents:
            return
        try:
            parent.rmdir()
        except OSError:
            return      # not empty, or already gone


def restore(path: str, commit: str) -> dict:
    """
    Put a node back as it was right after `commit`. Restores the whole file —
    also a deleted one — and records the restore as a new commit, so history
    is never rewritten and a restore can itself be undone.

    A node that was renamed or moved since `commit` is written back to the path
    it has now (or had last, if it was deleted); the old path is not recreated.

    Edits made outside Loci and not yet committed are committed first (a rename
    among them), so the restore cannot lose them. Refuses when it cannot tell which
    node the path is (no uid in the file or its history): restore by uid then.
    Returns {restored: True, uid, path, from_commit, commit}, plus `warning`
    when the restored node has a type the registry no longer knows.
    """
    root = _vault_root()
    with vault_history.write_lock(root, required=True):
        # Record a rename or edit the watcher has not recorded yet, so the paths
        # the node has had are known before they are looked up.
        recorded = vault_history.snapshot_outside(root)
        if recorded:
            graph.invalidate()
        p = _history_path(path)
        old = _node_bytes_at(path, commit)      # a commit from before a rename holds it at the old path
        fm, _ = load_frontmatter(old.decode("utf-8", "replace"))   # before any write: a broken header must leave the file alone
        uid = (fm or {}).get("uid")
        if not uid:
            raise ValueError(
                f"{commit} holds no uid for {p.name}: restoring it would leave a node that cannot be "
                "found. Pick a commit where the node has a uid."
            )
        snapshot = recorded or vault_history.snapshot_external(root, [p])
        was_deleted = not p.exists()
        out = {"restored": True, "uid": uid, "path": str(p), "from_commit": commit,
               "was_deleted": was_deleted}
        try:
            _apply_files({p: old}, f"Restore {(fm or {}).get('title') or p.stem} ({uid or p.name}) to {commit}", out)
        except Exception as e:
            if snapshot:
                # The snapshot is a commit and stays: it holds the user's own edits.
                raise vault_history.HistoryError(
                    f"{e} Edits made outside Loci were saved as {snapshot} before the restore, "
                    "so the newest change is now that commit."
                ) from e
            raise
        _reindex_quietly(p)
        node_type = (fm or {}).get("type")
        if node_type and node_type not in get_registry(root).type_names():
            out["warning"] = (
                f"The restored node has type '{node_type}', which the registry does not know now. "
                "It is restored as it was. Define the type or change it with patch_vault."
            )
        if snapshot:
            out["external_edits_saved_as"] = snapshot
        return out


def last_change() -> dict:
    """
    What undo_last_change would undo, without doing it:
    {undoable: True, subject, commit, files}, or {undoable: False, reason} when
    the newest commit is the baseline, holds edits made outside Loci, or the
    vault has no history.
    """
    try:
        sha, subject, changes = vault_history.head_changes(_vault_root())
    except vault_history.HistoryError as e:
        return {"undoable": False, "reason": str(e)}
    except Exception as e:  # a damaged store must not turn the preview into a 500
        log.warning("last_change failed: %s", e)
        return {"undoable": False, "reason": f"The history store could not be read: {e}"}
    return {"undoable": True, "subject": subject, "commit": sha, "files": [rel for _, rel in changes]}


def undo_last_change(commit: str = None) -> dict:
    """
    Undo the newest commit: files it added are removed, files it changed or
    deleted are put back as they were before it. Recorded as a new commit.
    Refuses when the newest commit is the baseline.
    Pass `commit` (the hash last_change returned) to undo only that commit: if
    a newer one has landed since, nothing is undone and HistoryError is raised.
    Returns {undone: subject, files: [...], commit}.
    """
    root = _vault_root()
    shown = (commit or "").strip().lower()
    if shown and len(shown) < 7:
        raise vault_history.HistoryError(
            f"'{shown}' is too short to name a change: pass at least 7 characters of the commit hash."
        )
    if shown and not re.fullmatch(r"[0-9a-f]{7,40}", shown):
        raise vault_history.HistoryError(
            f"'{shown}' does not name a change: pass 7 to 40 hexadecimal characters of the commit hash."
        )
    with vault_history.write_lock(root, required=True):
        sha, subject, changes = vault_history.head_changes(root)
        if shown and not (vault_history.head_id(root) or sha).startswith(shown):
            raise vault_history.HistoryError(
                f"The vault changed since {shown} was shown: the newest change is now {sha} ({subject}). "
                "Nothing was undone."
            )
        paths = [root / rel for _, rel in changes]
        # Read every old version before touching a file.
        olds = {rel: vault_history.show_bytes(root, f"{sha}~1", rel) for status, rel in changes if status != "A"}
        uids = {rel: _frontmatter_uid(root / rel) for status, rel in changes
                if status == "A" and (root / rel).exists()}
        out = {"undone": subject, "undone_commit": sha, "files": [rel for _, rel in changes]}
        # A newer commit means another Loci process wrote since HEAD was read, and
        # undoing would overwrite its work. Checked before the snapshot and again
        # after it, because the snapshot is itself a commit.
        changed = "The vault changed while the undo was prepared. Run it again."
        if vault_history.head_short(root) != sha:
            raise vault_history.HistoryError(changed)
        snapshot = vault_history.snapshot_external(root, paths)
        if vault_history.head_short(root) != (snapshot or sha):
            raise vault_history.HistoryError(changed)
        writes = {root / rel: (None if status == "A" else olds[rel]) for status, rel in changes}
        try:
            _apply_files(writes, f"Undo: {subject} ({sha})", out)
        except Exception as e:
            if snapshot:
                # The snapshot is a commit and stays: it holds the user's own edits.
                raise vault_history.HistoryError(
                    f"{e} Edits made outside Loci were saved as {snapshot} before the undo, "
                    f"so the newest change is now {snapshot}, not {sha}."
                ) from e
            raise
        # The files are undone and committed. What follows only refreshes caches,
        # so a failure here must not report the undo as failed: a second click
        # would undo the next older change.
        try:
            fresh = True
            for status, rel in changes:
                target = root / rel
                if status == "A":
                    _prune_empty_parents(target, root)
                    if uids.get(rel):
                        graph.drop_node(uids[rel])
                elif rel.endswith(".md"):
                    fresh = _reindex_quietly(target) and fresh
            if fresh:
                graph.mark_fresh(root)
            if any(rel.startswith("meta/") for _, rel in changes):
                # The registries are cached; an undone meta file must take effect now.
                from loci.tools.relation_registry import reset_relation_registry
                from loci.tools.type_registry import reset_registry
                reset_registry()
                reset_relation_registry()
        except Exception as e:
            log.warning("undo of %s done, but the caches were not refreshed: %s", sha, e)
            out["warning"] = (
                "The change was undone, but the search index could not be refreshed. "
                "It rebuilds on the next query."
            )
        if snapshot:
            out["external_edits_saved_as"] = snapshot
        return out
