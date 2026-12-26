"""
tools/nx_graph.py
NetworkX-backed in-memory graph index for the Loci vault.

This module is intentionally prefixed nx_ to make the backend explicit.
When migrating to Kuzu, swap this file for kuzu_graph.py and update the
import in api.py — no other changes needed.

The graph is a module-level singleton, lazily built on first call to get().
It is rebuilt from scratch on each server startup (no persistence).
The vault markdown files are the source of truth.
"""

from __future__ import annotations

import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import networkx as nx

from loci.tools import tag_hygiene, vault_history
from loci.tools.frontmatter import load_frontmatter, uid_rank
from loci.tools.vault_init import NON_NODE_DIRS
from loci.tools.node_merge import is_conflicted_copy
from loci.tools.vault_files import is_appledouble

_graph: Optional[nx.DiGraph] = None
_vault_root: Optional[Path] = None
_built_at: float = 0.0  # newest folder/note change time observed at last build
_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _parse_frontmatter(path: Path) -> Optional[dict]:
    """Parse YAML frontmatter from a markdown file. Returns None on failure."""
    try:
        fm, _ = load_frontmatter(path.read_text(encoding="utf-8"))
        return fm
    except Exception:
        return None


def _date_str(val) -> str:
    """Normalise a frontmatter date value to an ISO string. YAML parses bare
    dates (e.g. 2024-01-15) as datetime.date objects, so we stringify them."""
    return str(val) if val else ""


def _vault_dir_mtime(vault_root: Path) -> float:
    """
    The newest change time seen in vault_root and its immediate subdirectories:
    the folders themselves and the notes (`*.md`) directly in them.

    Folders catch a note added or removed. Notes catch an edit made in place by
    another process (the MCP server writes, the UI server reads): an in-place
    write never touches its folder's mtime. It is still a single pass of
    `scandir`, about 2 ms for a thousand notes; on Windows the listing already
    carries the timestamps, so it costs no extra call per file.

    A note's `st_ctime` counts where it is the inode change time (POSIX), so an
    edit that restores the old mtime (rsync -t) is still seen. On Windows it is
    the creation time and adds nothing; there such an edit goes unnoticed here.

    Limits, all pre-existing in kind:
    - Depth: only the vault folder and its immediate subfolders are watched,
      while `_build` reads the whole tree (`rglob`), so a change in a folder two
      levels down is still not seen.
    - Cost grows with the number of notes: about 2 ms for 1,000, about 35 ms
      for 10,000 (a Mac), paid by every `get()`.
    - One watermark: see `mark_fresh` for what it cannot tell apart.
    """
    use_ctime = vault_history._ctime_is_change_time()

    def stamp(st) -> float:
        return max(st.st_mtime, st.st_ctime) if use_ctime else st.st_mtime

    latest = vault_root.stat().st_mtime
    folders = [vault_root]
    with os.scandir(vault_root) as entries:
        for entry in entries:
            try:
                if entry.is_dir():
                    folders.append(Path(entry.path))
                    latest = max(latest, entry.stat().st_mtime)
            except OSError:
                continue    # the folder went away between listing and stat
    for folder in folders:
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.endswith(".md") and not is_appledouble(entry.name) and entry.is_file():
                        latest = max(latest, stamp(entry.stat()))
        except OSError:
            continue    # the folder went away between the two listings
    return latest


def _build(vault_root: Path) -> nx.DiGraph:
    """
    Scan all vault markdown files and build a DiGraph.
    Nodes carry: type, title, tags, domains, summary, status, date fields,
    source_url, path.
    Edges carry: rel_type.
    """
    g = nx.DiGraph()
    rank: dict = {}     # uid -> uid_rank of the file that holds it

    for md_file in vault_root.rglob("*.md"):
        # Skip meta files and skill overlays — they are not vault items
        if md_file.parent.name in NON_NODE_DIRS or is_conflicted_copy(md_file) or is_appledouble(md_file):
            continue

        fm = _parse_frontmatter(md_file)
        if not fm or "uid" not in fm:
            continue

        uid = fm["uid"]

        # Two files with one uid: the older node keeps it, so a copy never hides it.
        mine = uid_rank(fm, md_file)
        if uid in rank:
            if rank[uid] <= mine:
                continue
            # The older file arrives second: drop what the copy added.
            g.remove_edges_from(list(g.out_edges(uid)))
        rank[uid] = mine

        has_asset_val = fm.get("has_asset")
        has_asset_present = (
            has_asset_val is True  # legacy boolean form
            or (isinstance(has_asset_val, list) and bool(has_asset_val))
        )
        has_asset_schemes: list = []
        if isinstance(has_asset_val, list):
            for variant in has_asset_val:
                if isinstance(variant, dict):
                    for loc in (variant.get("locations") or []):
                        if isinstance(loc, dict) and loc.get("scheme"):
                            s = loc["scheme"]
                            if s not in has_asset_schemes:
                                has_asset_schemes.append(s)

        g.add_node(
            uid,
            type=fm.get("type", ""),
            title=fm.get("title", ""),
            tags=tag_hygiene.as_tag_list(fm.get("tags")),
            domains=fm.get("domains") or [],
            summary=fm.get("summary", ""),
            language=fm.get("language", ""),
            aliases=fm.get("aliases") or [],
            source_url=str(fm.get("source_url") or ""),
            path=str(md_file),
            state=fm.get("state", "active"),
            status=fm.get("status", ""),
            subtype=fm.get("subtype", "") or "",
            due_date=_date_str(fm.get("due_date")),
            created_at=_date_str(fm.get("created_at")),
            updated_at=_date_str(fm.get("updated_at")),
            has_asset=has_asset_present,
            has_asset_schemes=has_asset_schemes,
            needs_user_review=fm.get("needs_user_review") or [],
        )

        for rel in fm.get("relations") or []:
            target_uid = rel.get("uid")
            rel_type = rel.get("type", "")
            if target_uid:
                g.add_edge(uid, target_uid, rel_type=rel_type)

    return g


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def get(vault_root: Path) -> nx.DiGraph:
    """
    Return the graph, building (or rebuilding) as needed.

    Rebuilds when:
    - the graph has never been built (_graph is None), or
    - a folder or a note under vault_root has a newer change time than when
      the graph was last built: files were added, removed or edited outside
      this server process (see _vault_dir_mtime).
    """
    global _graph, _vault_root, _built_at
    with _lock:
        current_mtime = _vault_dir_mtime(vault_root)
        if _graph is None or current_mtime > _built_at:
            _vault_root = vault_root
            _graph = _build(vault_root)
            _built_at = current_mtime
    return _graph


def name_index(vault_root: Path) -> dict:
    """tag_hygiene's name index over the graph — every active
    project/entity/topic and the names it answers to. Builds or refreshes the
    graph first: a save is often the first call a process makes, and a warning
    that depends on whether someone searched earlier is no warning at all."""
    g = get(vault_root)
    return tag_hygiene.build_name_index({"uid": uid, **attrs} for uid, attrs in g.nodes(data=True))


def index_node(uid: str, **attrs) -> None:
    """Add or update a node's attributes. Creates the node if it doesn't exist."""
    g = _graph
    if g is None:
        return
    if g.has_node(uid):
        g.nodes[uid].update(attrs)
    else:
        g.add_node(uid, **attrs)


def mark_fresh(vault_root: Path) -> None:
    """Record that the graph already reflects every write made so far.

    A write made by this process bumps the vault directory's mtime, and
    get() reads that as "files changed behind my back" — so the next call
    after a save re-parsed the whole vault, even though index_node had just
    applied that very write. Callers that write a file and then index it
    call this last; the graph stays incremental across a batch ingest.
    The graph keeps one watermark, so this cannot tell this process's write
    from another process's edit that landed between the last get() and now:
    if note A was edited elsewhere and this process then saves note B, the
    watermark moves past A's edit too and A is not re-read until the next
    change, or until the file watcher calls invalidate() (the UI server runs
    one). Another process writing within the same timestamp tick goes
    unnoticed as well."""
    global _built_at
    with _lock:
        if _graph is not None and _vault_root == vault_root:
            _built_at = max(_built_at, _vault_dir_mtime(vault_root))


def invalidate() -> None:
    """Make the next get() rebuild the graph. For a change another process or
    program made to a file in place, when get()'s timestamps cannot say so (an
    edit that restores the mtime on Windows). Normally get() sees such an edit
    from the note's own timestamp (see _vault_dir_mtime)."""
    global _built_at
    with _lock:
        _built_at = 0.0


def index_edges(uid: str, relations: list) -> None:
    """
    Replace all outgoing edges from uid with new ones derived from relations.
    relations: list of {uid: str, type: str} dicts (vault frontmatter format).
    """
    g = _graph
    if g is None:
        return
    # Remove all existing outgoing edges
    g.remove_edges_from(list(g.out_edges(uid)))
    # Add new edges
    for rel in relations or []:
        target_uid = rel.get("uid")
        rel_type = rel.get("type", "")
        if target_uid:
            g.add_edge(uid, target_uid, rel_type=rel_type)


def drop_node(uid: str) -> None:
    """Remove a node and all its incident edges."""
    g = _graph
    if g is None:
        return
    if g.has_node(uid):
        g.remove_node(uid)


def _review_item_matches(attrs: dict, neighbor_uid: str) -> bool:
    """True when the node's needs_user_review holds a `relation` item whose uid
    equals neighbor_uid — i.e. this edge is one the user has been asked to review.
    A field that is not a list (a hand-edited bool, string, or mapping) matches
    nothing, so it can never crash the iteration."""
    value = attrs.get("needs_user_review")
    if not isinstance(value, list):
        return False
    for item in value:
        if isinstance(item, dict) and item.get("item") == "relation" \
                and str(item.get("uid")) == str(neighbor_uid):
            return True
    return False


def neighbors(uid: str) -> list[dict]:
    """
    Return direct neighbors of uid with edge metadata.
    Includes both successors (outgoing) and predecessors (incoming).
    Each entry carries `needs_review`, True when the note on the "from" side
    has a `relation` item in needs_user_review whose uid equals the neighbor.
    """
    g = _graph
    if g is None or not g.has_node(uid):
        return []

    result = []
    for target in g.successors(uid):
        attrs = g.nodes[target]
        edge = g.edges[uid, target]
        result.append({
            "uid": target,
            "title": attrs.get("title", ""),
            "type": attrs.get("type", ""),
            "rel_type": edge.get("rel_type", ""),
            "direction": "out",
            "needs_review": _review_item_matches(g.nodes[uid], target),
        })
    for source in g.predecessors(uid):
        attrs = g.nodes[source]
        edge = g.edges[source, uid]
        result.append({
            "uid": source,
            "title": attrs.get("title", ""),
            "type": attrs.get("type", ""),
            "rel_type": edge.get("rel_type", ""),
            "direction": "in",
            "needs_review": _review_item_matches(g.nodes[source], uid),
        })
    return result


def related(uid: str, depth: int = 2) -> list[dict]:
    """
    Return all nodes within `depth` hops of uid (ego graph).
    Result includes distance from the origin node, excludes the origin itself.
    """
    g = _graph
    if g is None or not g.has_node(uid):
        return []

    ego = nx.ego_graph(g, uid, radius=depth, undirected=True)
    g_undirected = g.to_undirected()
    result = []
    for node in ego.nodes:
        if node == uid:
            continue
        try:
            distance = nx.shortest_path_length(g_undirected, uid, node)
        except nx.NetworkXNoPath:  # pragma: no cover
            distance = None  # pragma: no cover
        attrs = ego.nodes[node]
        result.append({
            "uid": node,
            "title": attrs.get("title", ""),
            "type": attrs.get("type", ""),
            "distance": distance,
            "summary": attrs.get("summary", ""),
        })
    return sorted(result, key=lambda x: (x["distance"] or 99, x["title"]))


def path(uid_from: str, uid_to: str) -> list[dict]:
    """
    Return the shortest path between two nodes as an ordered list.
    Returns an empty list if no path exists.
    """
    g = _graph
    if g is None:
        return []
    try:
        node_ids = nx.shortest_path(g, uid_from, uid_to)
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        try:
            node_ids = nx.shortest_path(g.to_undirected(), uid_from, uid_to)
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return []
    return [
        {
            "uid": n,
            "title": g.nodes[n].get("title", ""),
            "type": g.nodes[n].get("type", ""),
        }
        for n in node_ids
    ]


def find(
    node_type: str = None,
    tag: str = None,
    status: str = None,
    subtype: str = None,
    state: str = "active",
    due_before: str = None,
    due_after: str = None,
    created_after: str = None,
    updated_after: str = None,
    related_to: str = None,
    language: str = None,
    has_asset: bool = None,
    has_asset_scheme: str = None,
    needs_review: bool = None,
) -> list[dict]:
    """
    Filter nodes by any combination of supported attributes.
    All parameters are optional; at least one should be provided.
    Returns list of {uid, title, type, subtype, path, state, status, due_date, language}.

    subtype: exact match on the node's subtype field (bug, essay, book, person, …).
    state defaults to "active" — archived nodes are excluded unless state="archived"
    is passed explicitly. Pass state=None to include all nodes regardless of state.
    Date parameters accept ISO date strings (YYYY-MM-DD).
    related_to: uid — only return nodes connected to this uid by any edge.
    has_asset: True to return only nodes with an asset attached; False for nodes without.
    has_asset_scheme: scheme name — return only nodes with a location using this scheme (case-insensitive).
    needs_review: True to return only nodes whose needs_user_review list is non-empty;
                  False for nodes whose list is empty or absent.
    """
    g = _graph
    if g is None:
        return []

    # Pre-compute the neighbor set once when related_to is given.
    related_uids: set | None = None
    if related_to:
        if g.has_node(related_to):
            related_uids = set(g.successors(related_to)) | set(g.predecessors(related_to))
        else:
            return []

    result = []
    for uid, attrs in g.nodes(data=True):
        if node_type and attrs.get("type") != node_type:
            continue
        if tag and tag not in (attrs.get("tags") or []):
            continue
        if status and attrs.get("status") != status:
            continue
        if subtype and attrs.get("subtype") != subtype:
            continue
        if state is not None and attrs.get("state", "active") != state:
            continue
        if language and attrs.get("language") != language:
            continue
        if related_uids is not None and uid not in related_uids:
            continue
        if has_asset is not None:
            node_has_asset = attrs.get("has_asset", False)
            if has_asset and not node_has_asset:
                continue
            if not has_asset and node_has_asset:
                continue
        if has_asset_scheme:
            node_schemes = attrs.get("has_asset_schemes") or []
            if has_asset_scheme.lower() not in node_schemes:
                continue
        if needs_review is not None:
            node_review = attrs.get("needs_user_review")
            node_review = node_review if isinstance(node_review, list) else []
            if needs_review and not node_review:
                continue
            if not needs_review and node_review:
                continue

        node_due = attrs.get("due_date", "")
        if due_before and not (node_due and node_due <= due_before):
            continue
        if due_after and not (node_due and node_due >= due_after):
            continue

        node_created = attrs.get("created_at", "")
        if created_after and not (node_created and node_created >= created_after):
            continue

        node_updated = attrs.get("updated_at", "")
        if updated_after and not (node_updated and node_updated >= updated_after):
            continue

        result.append({
            "uid": uid,
            "title": attrs.get("title", ""),
            "type": attrs.get("type", ""),
            "subtype": attrs.get("subtype", ""),
            "path": attrs.get("path", ""),
            "state": attrs.get("state", "active"),
            "status": attrs.get("status", ""),
            "due_date": attrs.get("due_date", ""),
            "language": attrs.get("language", ""),
        })
    return sorted(result, key=lambda x: x["title"])


def recent(days: int = 30, limit: int = 20, state: str = "active") -> list[dict]:
    """
    Return the most recently updated vault nodes within the last N days.
    Sorted by updated_at descending. Nodes without updated_at are excluded.
    Returns list of {uid, title, type, subtype, path, updated_at, status}.

    state defaults to "active" — archived nodes are excluded unless state="archived"
    is passed explicitly. Pass state=None to include all nodes regardless of state.
    """
    g = _graph
    if g is None:
        return []

    cutoff_date = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    result = []
    for uid, attrs in g.nodes(data=True):
        if state is not None and attrs.get("state", "active") != state:
            continue
        updated = attrs.get("updated_at", "")
        if updated and updated[:10] >= cutoff_date:
            result.append({
                "uid": uid,
                "title": attrs.get("title", ""),
                "type": attrs.get("type", ""),
                "subtype": attrs.get("subtype", "") or "",
                "path": attrs.get("path", ""),
                "updated_at": updated,
                "status": attrs.get("status", ""),
            })
    result.sort(key=lambda x: x["updated_at"], reverse=True)
    return result[:limit]


def insights(limit: int = 10) -> list[dict]:
    """
    Surface vault nodes that bridge different domains — connected to nodes from
    domains other than their own. Sorted by breadth of cross-domain reach.
    Returns list of {uid, title, type, domains, connects_to_domains, degree}.
    """
    g = _graph
    if g is None:
        return []

    result = []
    for uid, attrs in g.nodes(data=True):
        if attrs.get("state", "active") != "active":
            continue
        own_domains = set(attrs.get("domains") or [])
        if not own_domains:
            continue

        neighbor_domains: set = set()
        for nb in list(g.successors(uid)) + list(g.predecessors(uid)):
            neighbor_domains.update(g.nodes[nb].get("domains") or [])

        # Nodes with multiple own domains require a neighbor outside ALL of them to qualify.
        cross = neighbor_domains - own_domains
        if cross:
            result.append({
                "uid": uid,
                "title": attrs.get("title", ""),
                "type": attrs.get("type", ""),
                "domains": sorted(own_domains),
                "connects_to_domains": sorted(cross),
                "degree": g.degree(uid),
            })

    result.sort(key=lambda x: (len(x["connects_to_domains"]), x["degree"]), reverse=True)
    return result[:limit]


def search(query: str, state: str = "active") -> list[dict]:
    """
    Case-insensitive substring search across node titles and summaries.
    Returns list of {uid, title, type, path, summary}.

    state defaults to "active" — archived nodes are excluded unless state="archived"
    is passed explicitly. Pass state=None to include all nodes regardless of state.
    """
    g = _graph
    if g is None:
        return []

    q = query.lower()
    result = []
    for uid, attrs in g.nodes(data=True):
        if state is not None and attrs.get("state", "active") != state:
            continue
        title = attrs.get("title", "")
        summary = attrs.get("summary", "") or ""
        aliases = attrs.get("aliases") or []
        tags = attrs.get("tags") or []
        if (
            q in uid.lower()
            or q in title.lower()
            or q in summary.lower()
            or any(q in alias.lower() for alias in aliases)
            or any(q in tag.lower() for tag in tags)
        ):
            result.append({
                "uid": uid,
                "title": title,
                "type": attrs.get("type", ""),
                "path": attrs.get("path", ""),
                "summary": summary,
            })
    return sorted(result, key=lambda x: x["title"])


def _normalize_name(name) -> str:
    # str() first: YAML reads `title: 2024` or `aliases: [2023]` as ints, and
    # one such node must not fail the whole call.
    return re.sub(r"\s+", " ", str(name)).strip().lower()


def resolve_mentions(
    names: list[str],
    types: Optional[list[str]] = None,
    state: str = "active",
) -> dict:
    """
    Match names the model pulled out of some content against vault nodes.

    A name is `found` when it equals a node's title or one of its aliases
    (case- and whitespace-insensitive). Failing that, a name that appears as a
    whole word inside a title or alias is still reported, marked
    `via: "partial"`, so "Loci" reaches "Loci — knowledge vault" — the model
    decides whether that is the same thing, not this function. Names that match
    nothing are returned in `missing`, in the order given.

    A name that matches several nodes yields one `found` entry per node; the
    skill is expected to ask which was meant rather than pick.
    """
    g = _graph
    if g is None:
        return {"found": [], "missing": list(names)}

    found: list[dict] = []
    missing: list[str] = []
    wanted_types = set(types) if types else None

    for name in names:
        needle = _normalize_name(name)
        if not needle:
            # A blank name matches nothing; report it rather than drop it, so
            # every name in comes out in exactly one of the two lists.
            missing.append(name)
            continue
        word_re = re.compile(r"(?<!\w)" + re.escape(needle) + r"(?!\w)")
        exact: list[dict] = []
        partial: list[dict] = []
        for uid, attrs in g.nodes(data=True):
            if state is not None and attrs.get("state", "active") != state:
                continue
            if wanted_types and attrs.get("type", "") not in wanted_types:
                continue
            candidates = [("title", attrs.get("title", "") or "")]
            candidates += [("alias", a) for a in (attrs.get("aliases") or []) if a]
            normalized = [(via, _normalize_name(text)) for via, text in candidates]
            via = next((v for v, hay in normalized if hay == needle), None)
            if via:
                exact.append(_mention_hit(name, uid, attrs, via))
            elif any(word_re.search(hay) for _, hay in normalized):
                partial.append(_mention_hit(name, uid, attrs, "partial"))
        hits = exact or partial
        if hits:
            found.extend(hits)
        else:
            missing.append(name)

    return {"found": found, "missing": missing}


def _mention_hit(name: str, uid: str, attrs: dict, via: str) -> dict:
    return {
        "name": name,
        "uid": uid,
        "title": attrs.get("title", ""),
        "type": attrs.get("type", ""),
        "path": attrs.get("path", ""),
        "summary": attrs.get("summary", "") or "",
        "via": via,
    }
