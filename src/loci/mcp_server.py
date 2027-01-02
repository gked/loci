"""
src/loci/mcp_server.py
Loci MCP server — stdio (Claude Code / Claude Desktop / Hermes) or SSE (remote).

Thin wrapper over api.py. All vault logic lives there.

Transport is selected by the LOCI_TRANSPORT environment variable:
  stdio (default) — spawned as a subprocess by Claude Code or Claude Desktop
  sse             — long-running HTTP server (uvicorn)

Claude Code registration (~/.claude.json, via CLI):
  claude mcp add --scope user loci uv -- run --directory /absolute/path/to/loci loci-mcp

Claude Desktop registration (~/Library/Application Support/Claude/claude_desktop_config.json,
or %APPDATA%\\Claude\\claude_desktop_config.json on Windows):
  {
    "mcpServers": {
      "loci": {
        "command": "uv",
        "args": ["run", "--directory", "/absolute/path/to/loci", "loci-mcp"]
      }
    }
  }

Hermes registration:
  loci register --target hermes     (or: hermes mcp add loci --command loci-mcp)

Run setup.py to register automatically. Restart Claude Code / Claude Desktop after any config change.
"""

import contextlib as _contextlib
import functools
import io as _io
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional


if __name__ == "__main__":      # `python -m` skips loci.launch, so lock before the other imports
    from loci.tools import update_lock

    update_lock.mark_running()

import anyio
import yaml

from loci import api as vault
from loci import review_gate
from loci.console import use_utf8_output
from loci.language import get_language
from loci.mcp_apps import (
    NODE_VIEW_URI,
    REVIEW_LIST_URI,
    SETTINGS_URI,
    SETUP_URI,
    SHOW_NOTE_URI,
    UI_EXTENSION,
    UI_MIME,
    node_view_html,
    review_list_html,
    settings_html,
    setup_html,
    show_note_html,
)
from loci.tools import nx_graph as graph
from loci.tools import behavior_rules
from loci import skill_assembly
from loci.tools.frontmatter import load_frontmatter
from loci.tools import notice_state
from loci.tools import update_check, update_lock
from loci.tools.node_merge import MergeError
from loci.tools.vault_history import HistoryError
from loci.tools import asset_registry as ar
from loci.tools.type_registry import TypeRegistry
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from loci.tools.vault_init import (
    REFERENCES_DIR,
    VaultNotReady,
    ensure_ready,
    set_vault_root as _set_vault_root,
)

# Pending notice, drained by list_vault. Filled in when the vault is first
# reached, not at import: an install that has never been configured has no
# vault to seed, lint, or recover into, and importing this module must not be
# where it finds that out. uvx runs the server before the user has answered a
# single question.
_startup_notice: str | None = None
_first_ready_work_done = False


def _run_first_ready_work() -> None:
    """
    The once-per-vault startup chores, run the first time a vault is reached.

    Each one is wrapped on its own: a vault that cannot be linted must still be
    readable, and a failed asset recovery must not take the linter down with
    it. None of them may raise into a tool call.
    """
    global _startup_notice, _first_ready_work_done
    _first_ready_work_done = True
    notices = [_startup_notice]

    # Catch manual edits made outside MCP. Only errors are surfaced here;
    # warnings are available via the lint_vault tool.
    try:
        _lint_errors = vault.lint_vault().get("errors", [])
        if _lint_errors:
            _error_summary = "; ".join(
                f"{e['path']}: [{e['code']}] {e['message']}"
                for e in _lint_errors[:5]
            )
            _overflow = f" (+{len(_lint_errors) - 5} more)" if len(_lint_errors) > 5 else ""
            notices.append(
                f"Vault linter found {len(_lint_errors)} error(s) — "
                f"call lint_vault for the full report. "
                f"First errors: {_error_summary}{_overflow}"
            )
    except Exception as _lint_exc:  # pragma: no cover
        print(f"[loci] Startup linter failed (skipped): {_lint_exc}", file=sys.stderr)

    # History is a convenience that fails quietly, so say when it is not running:
    # otherwise the first sign is a missing entry on the day it is needed.
    try:
        _history = vault.history_status()
        if _history["state"] in ("off", "error"):
            notices.append(f"Vault history is {_history['state']}: {_history['detail']}")
    except Exception as _history_exc:  # pragma: no cover
        print(f"[loci] History status unavailable (skipped): {_history_exc}", file=sys.stderr)

    # Recover any interrupted asset saves from previous runs.
    try:  # pragma: no cover
        _recovered = ar.recover_pending(
            vault._vault_root().parent, vault._vault_root(), _write_vault_proxy
        )
        if _recovered:
            print(
                f"[loci] Recovered {len(_recovered)} interrupted asset write(s): {_recovered}",
                file=sys.stderr,
            )
    except Exception as _e:  # pragma: no cover
        print(f"[loci] Asset recovery skipped: {_e}", file=sys.stderr)

    _startup_notice = "\n".join(filter(None, notices)) or None


def _write_vault_proxy(vault_root, uid, vault_node):
    """
    Finish an interrupted save_asset: write the proxy node its intent describes.

    The intent carries the node's `type` and the exact `extra_fields` the live
    path would have written. An intent from before those were recorded is a
    document with the fields that were recoverable then, `note` for subtype.
    """
    from loci.tools.write_file import write_item as _write_item

    extra_fields = vault_node.get("extra_fields") or {
        "uid": uid,
        "has_asset": vault_node.get("has_asset", []),
        "status": "evergreen",
        "subtype": vault_node.get("subtype") or "note",
    }
    with _contextlib.redirect_stdout(_io.StringIO()):
        result = _write_item(
            type=vault_node.get("type") or "document",
            title=vault_node.get("title", uid),
            body=f"# {vault_node.get('title', uid)}\n",
            tags=vault_node.get("tags"),
            domains=vault_node.get("domains"),
            summary=vault_node.get("summary"),
            relations=vault_node.get("relations"),
            extra_fields=extra_fields,
            skip_duplicate_check=True,
        )
    path = result.get("path", "")
    if path:
        vault._record(
            f"Recover {vault_node.get('type') or 'document'}: {vault_node.get('title', uid)} ({uid})",
            path)
    return path


def _check_ready() -> None:
    """
    Establish readiness, collecting anything the first call has to report.

    Seeding writes to the vault, which may be read-only or owned by another
    uid. That is a notice, not a failure: every read still works off the
    built-in reference copies, so the tool proceeds.
    """
    global _startup_notice
    try:
        notice = ensure_ready()
    except VaultNotReady:
        raise
    except Exception as exc:
        notice = (
            f"Vault meta files could not be seeded or updated: {exc}. "
            f"Loci is running on its built-in reference copies; check that the "
            f"vault directory is writable."
        )
        print(f"[loci] Vault meta setup failed (skipped): {exc}", file=sys.stderr)
    if notice:
        _startup_notice = "\n".join(filter(None, [_startup_notice, notice]))
    if not _first_ready_work_done:
        _run_first_ready_work()


def requires_vault(fn: Callable) -> Callable:
    """
    Refuse a tool that needs a vault until there is one.

    Applied under @mcp.tool() so FastMCP still reads the real signature
    through functools.wraps, leaving the published schema unchanged.

    Guarding is deliberately broad rather than letting each tool fail on its
    own terms. The registries fall back to the packaged reference copies when
    vault/meta/<file> is missing, so an unguarded read_meta or validate_type on
    a machine with no vault at all answers *plausibly* off those copies and the
    model never learns to ask. A wrong answer is worse than a refusal that says
    what to do next.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        _check_ready()
        return fn(*args, **kwargs)

    # An explicit marker, not functools.wraps' __wrapped__: test_readiness.py
    # asserts every vault-touching tool is guarded, and __wrapped__ is set by
    # any wraps-based decorator, so a tool wrapped by a cache or a timer would
    # pass that check while being completely unguarded.
    wrapper.__loci_guarded__ = True
    return wrapper


# Sent to the client when it connects, so a model that never loads the loci-save skill still
# gets the standing instructions: Loci is the long-term memory, recall and context flow through
# it, and a save happens without asking unless the note's type is ask-first. The skill stays the
# full procedure; these instructions are the one set of rules that must not depend on it being
# read. They come from references/agent-instructions.md — the same file read_meta serves under
# the `agent-instructions` key — so the handshake and the meta file stay one text. docs/usage.md
# pastes the same text by hand, and a unit test keeps that copy in step.
def _load_agent_instructions() -> str:
    """Read the packaged agent instructions once, at import, from the same
    references/ copy the registries load and read_meta serves."""
    return (REFERENCES_DIR / "agent-instructions.md").read_text(encoding="utf-8").strip()


INSTRUCTIONS = (
    "Loci is the user's knowledge vault. For the full save procedure, read the loci-save "
    "skill (read_skill).\n\n"
    + _load_agent_instructions()
)
mcp = FastMCP("loci", instructions=INSTRUCTIONS)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def generate_uid() -> str:
    """Generate a random 8-character hex UID for a new vault item."""
    return vault.generate_uid()


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def set_vault_root(path: str, create: bool = True) -> dict:
    """
    Point Loci at the user's vault directory. Returns {vault_root, created,
    had_vault, configured_at}, plus `notice` when adopting the vault moved files
    the user owns — pass it on to them verbatim. `had_vault` is True when the
    folder already held a vault (a `meta/` dir or a version marker) before the
    call, False otherwise.

    Call this when a tool has failed with LOCI_NOT_CONFIGURED, or when the user
    asks to move Loci to a different vault. It records the path, creates and
    seeds the directory, and takes effect immediately — no restart, and the
    call that failed can simply be retried.

    Ask the user for the path first. Never guess one and never offer a default:
    the vault holds everything they save, and a path they did not choose is a
    vault they will never find again. If they are unsure, ask whether they keep
    notes in a synced folder (Dropbox, Nextcloud, iCloud) and suggest a `vault`
    directory inside it — but let them confirm the full path.

    Args:
        path: Absolute path to the vault directory (~ is expanded).
        create: Create and seed the directory. Pass False to adopt a vault that
                already exists and nothing else: any other path — missing, or
                there but not a vault — fails without writing anything, so you
                can confirm it with the user first.

    Fails when the deployment sets LOCI_VAULT_ROOT: that is a managed install
    where the operator fixed the path, and it cannot be changed from chat.
    """
    global _startup_notice, _first_ready_work_done
    try:
        result = _set_vault_root(path, create)
    except ValueError as e:
        return {"error": str(e)}
    # A different vault has its own lint state and its own interrupted writes,
    # and the notice queued for the old one no longer describes anything.
    _startup_notice = None
    _first_ready_work_done = False
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def inspect_vault(path: str) -> dict:
    """Describe a candidate vault directory without writing anything. Returns
    {exists, had_vault, empty}. Read-only: call it before set_vault_root so the
    card can say whether the folder is new, already a vault, or a non-vault
    folder with files (which needs the user's confirmation)."""
    try:
        return vault.inspect_vault_path(path)
    except ValueError as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def check_duplicate(type: str, title: str, url: str = None) -> dict:
    """
    Check whether a similar vault item already exists.
    Returns {"duplicate": false} or {"duplicate": true, "path": "...", "name": "..."}.
    This matches on title OR source_url, and is the check save_asset refuses on.
    A note (write_vault / propose_save) refuses only on an identical source_url:
    a title-only similarity is not refused — the note is saved with a `duplicate`
    review item. A separate call is only needed to look before building the node —
    e.g. to decide between a new save and an update before drafting content.
    """
    return vault.check_duplicate(type, title, url)


# The one-time notice the first automatic save returns (write_vault, with no token and an
# automatic type). The agent relays it — and its "call again" tail — to the user in their
# language, then retries the save unchanged.
_AUTOMATIC_SAVING_NOTICE = (
    "Loci now saves automatically. Notes are saved without a confirmation prompt, "
    "except the types you set to ask first (project by default) and anything your app's "
    "own permission settings still stop. To turn automatic saving off, set "
    "`automatic_saving: false` in vault/skills/behavior.yaml. Your app's tool permissions "
    "have the last word. Call this same tool again to save the note."
)


def _with_url(result):
    """Add the note's web app address to a tool result that names a node.

    Never over SSE: that client may be on another computer, where a 127.0.0.1
    address is dead or opens someone else's Loci.
    """
    if os.environ.get("LOCI_TRANSPORT", "").lower() == "sse":
        return result
    if isinstance(result, dict) and result.get("uid") and not result.get("error"):
        url = vault.node_url(result["uid"])
        if url:
            result["url"] = url
    return result


def _offer_card(result, ctx):
    """Mark a save result whose note this client can show on the View card."""
    if (isinstance(result, dict) and result.get("uid") and not result.get("error")
            and not result.get("duplicate") and _client_supports_apps(ctx)):
        result["view_card"] = True
    return result


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def write_vault(
    type: str,
    title: str,
    body: str,
    tags: list[str] = None,
    domains: list[str] = None,
    summary: str = None,
    author: str = "self",
    relations: list[dict] = None,
    references: list[dict] = None,
    extra_fields: dict = None,
    allow_duplicate: bool = False,
    review_token: str = None,
    ctx: Context = None,
) -> dict:
    """
    Write a new item to the Loci vault. Do not call `settings` before a save: this tool
    applies the save policy itself, and refuses an ask-first save with what to do next.
    A `duplicate` result wrote nothing: ask the user before allow_duplicate=true. Never
    construct a `url`; give the user only the one a result carries.

    Whether a save needs a review first is governed
    by `behavior.yaml` (vault/skills/behavior.yaml): a type marked automatic saves straight
    through, while an ask-first type must come through propose_save — call it first, it
    shows the user the draft and they confirm (a card in clients that can render one);
    pass the review_token it returned, with the note unchanged, once the user has confirmed.
    Setting `review_before_save: true` (or LOCI_REVIEW_BEFORE_SAVE=true) forces that review
    for every note type, automatic ones included (files saved through save_asset are not gated).

    The first automatic save from each app returns a one-time notice (and writes nothing):
    `{"notice": <text>, "shown": false}`. Show that text to the user, then call write_vault
    again with the same note to save it. It fires once per computer, per app and per version,
    and not for a save carrying a review_token, for an ask-first type, or for a batch save.

    Returns {uid, path, type, title}, plus
    url (a link that opens the note in the Loci web app; present only while
    that app is running on this computer with the same vault; on a duplicate
    refusal it opens the existing node; when present, give it to the user as a
    [View note](url) link, and never construct one), view_card (true when this
    client can show the note with show_note) and
    tag_warnings when a tag names a project/entity/topic (belongs as a relation)
    or repeats the node's own type or subtype. The write has already happened;
    surface the warning and offer the fix.

    Checks for duplicates itself: if a node with the same extra_fields.source_url
    already exists, nothing is written and the result is
    {duplicate: true, uid, path, name, message} describing the existing node.
    Ask the user whether to update that node (patch_vault) or save a new one
    anyway, and in the latter case call again with allow_duplicate=true. A title
    that only resembles an existing note is NOT refused: the note is saved with
    a `duplicate` review item in needs_user_review pointing at the existing node.

    Args:
        type: document | article | bookmark | conversation | project | task | event | entity | procedure | skill | topic | asset | log
        title: Concise descriptive title
        body: Main content body (markdown)
        tags: 3-6 freeform lowercase hyphenated tags
        domains: One or more from: technology-engineering, science-research, business-strategy,
                 finance-economics, health-biology, philosophy-ethics, creativity-design,
                 personal-development, current-events-society
        summary: One-paragraph summary — what this is, why it matters, key insight
        author: "self" for user-produced content; entity name/UID for external
        relations: List of {uid: str, type: str} dicts
        references: List of {url: str, title: str, source_type: str} dicts
        extra_fields: Type-specific frontmatter fields. Do NOT put the body here —
                      'body' is not a frontmatter field. A 'body' key in
                      extra_fields is rerouted to the body argument and a
                      warning is returned. A 'uid' key (from generate_uid)
                      is honoured and reported back; one another node already
                      holds is refused with {errors: [...]}. Omit it to have
                      one generated.
        allow_duplicate: Write even though a similar node exists. Only after
                      the user has chosen "save as new".
        review_token: The token propose_save returned for this note.
    """
    extra_type = (extra_fields or {}).get("type")
    if extra_type is not None and extra_type != type:
        return {"error": (
            f"extra_fields.type ({extra_type!r}) must match the type argument ({type!r}). "
            "Pass the type as the `type` argument; a different type inside extra_fields "
            "would override it after the save gate has run."
        )}
    review_gate.check(
        dict(type=type, title=title, body=body, tags=tags, domains=domains, summary=summary,
             author=author, relations=relations, references=references, extra_fields=extra_fields),
        review_token,
    )
    if (
        review_token is None
        and not review_gate.batch_open()
        and behavior_rules.save_is_automatic(type, (extra_fields or {}).get("subtype"))
    ):
        # The first automatic save from this app at this version explains the change
        # instead of writing; the agent shows the notice and calls again. Only a bare
        # automatic note save qualifies: a save carrying a token, an ask-first type
        # (a `node` review item included), or a batch write must not be answered with it.
        app = _client_name(ctx) or "unknown"
        version = vault.app_version()
        if not notice_state.is_shown(app, version):
            notice_state.mark_shown(app, version)
            return {"notice": _AUTOMATIC_SAVING_NOTICE, "shown": False}
    try:
        result = vault.save(
            type=type, title=title, body=body, tags=tags, domains=domains,
            summary=summary, author=author, relations=relations,
            references=references, extra_fields=extra_fields,
            allow_duplicate=allow_duplicate,
        )
        if isinstance(result, dict) and result.get("uid") and not result.get("duplicate") and not result.get("errors"):
            review_gate.consume(review_token)       # spent by a write, not by a refusal: "save anyway" still works
    except HistoryError as e:
        review_gate.consume(review_token)           # the file is written before history records it
        return {"error": str(e)}
    finally:
        # check() reserved it; a refusal leaves it usable. Spent tokens are consumed first, so
        # there is no moment where a written note's token is valid and unreserved.
        review_gate.release(review_token)
    return _offer_card(_with_update(_with_url(result)), ctx)


def _with_update(result):
    """Mention a new version once, on a finished save, for users who never open
    the review list. Never inside a batch."""
    update = update_check.pending()
    if not (update and isinstance(result, dict) and result.get("uid")) or review_gate.batch_open():
        return result
    # "Restart to use it" is news of its own, after "it is available".
    seen = f"restart {update['installed']}" if update["restart_needed"] else update["latest"]
    if notice_state.is_shown("update-check", seen):
        return result
    notice_state.mark_shown("update-check", seen)
    return {**result, "update_notice": "Finish the current task first, then tell the user in one line: "
                                       + update_check.message(update)}


def _type_fields_help() -> str:
    """The extra_fields each packaged type requires, and every enum's values, for the
    write_vault description. Built from ontology.yaml so the two cannot drift."""
    def show(f):
        return f"{f.name} ({'|'.join(f.values) if f.values else f.type})"

    lines = []
    for td in TypeRegistry.load(REFERENCES_DIR / "ontology.yaml").types():
        parts = [", ".join(show(f) for f in td.required_fields) or "none"]
        optional = [show(f) for f in td.optional_fields if f.values]
        optional += [f"{show(f)} for subtype {name}" for name, fields in td.subtype_fields.items()
                     for f in fields if f.values]
        if optional:
            parts.append("optional " + ", ".join(optional))
        lines.append(f"      {td.name}: {'; '.join(parts)}")
    return ("\n    Required extra_fields by type, with the only values each enum takes:\n"
            + "\n".join(lines)
            + "\n    For a type the user defined, read_meta(file=\"ontology-user\").\n")


# Placed near the top, not appended: some clients cut a tool description at 2048 characters.
_write_tool = mcp._tool_manager.get_tool("write_vault")
_write_tool.description = _write_tool.description.replace(
    "one a result carries.\n", "one a result carries.\n" + _type_fields_help(), 1)


# Clients that declare the MCP Apps extension but do not render the card in every
# surface. The Dispatch/Agent-Native connector's phone app and desktop relay are
# such: the user would get a "shown" result and no Edit/Save buttons, which is
# worse than the chat flow. Add a name here when another client proves the same.
# Matched against the client's name and title with case, spaces and punctuation
# removed, so "Agent Native", "agent-native" and "Agent.Native" are one entry.
# This is a list of known clients, not a general test. For any other client that
# declares the extension and shows no card, the user sets `review_card: off`
# (LOCI_REVIEW_CARD=off in that client's MCP entry): see review_gate.card_allowed.
_CLIENTS_WITHOUT_REVIEW_CARD = ("dispatch", "agentnative")


def _client_name(ctx) -> str:
    """The client's self-reported name and title, lower-cased letters and digits only;
    '' if unreadable."""
    try:
        info = ctx.session.client_params.clientInfo
        text = " ".join(part for part in (info.name, info.title) if part)
    except Exception:
        return ""
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _client_supports_apps(ctx) -> bool:
    """
    True when the review card is on (`review_card: auto`, read at start-up by
    `apply_review_card_setting` and again here) and the connected client declared
    the MCP Apps extension and can render `text/html;profile=mcp-app`. A client that
    declares the extension but is a known non-rendering surface
    (`_CLIENTS_WITHOUT_REVIEW_CARD`) is False, so the server does not promise a card
    to a client known not to show it. Anything unreadable is False: a host that
    cannot be shown to render must get the text flow.

    The 1.x SDK has no helper for this and its ClientCapabilities has no
    `extensions` field, but it keeps unknown fields (`extra="allow"`), which is
    where a host's declaration lands.
    """
    if not (_review_card_on and review_gate.card_allowed()):
        return False
    if any(name in _client_name(ctx) for name in _CLIENTS_WITHOUT_REVIEW_CARD):
        return False
    try:
        extensions = (ctx.session.client_params.capabilities.model_extra or {}).get("extensions") or {}
        return UI_MIME in ((extensions.get(UI_EXTENSION) or {}).get("mimeTypes") or [])
    except Exception:
        return False


@mcp.resource(
    NODE_VIEW_URI,
    name="Node view",
    description="Interactive card for a node: shows it, lets the user edit it and save it.",
    mime_type=UI_MIME,
)
def node_view() -> str:
    return node_view_html()


# Kept so apply_review_card_setting can take the view out of resources/list while the card is
# off (a host may list resources to the user) and put it back when it is on.
_NODE_VIEW_RESOURCE = mcp._resource_manager._resources[NODE_VIEW_URI]


_REVIEW_SHOWN = (
    "The user is looking at this draft in a review card with Edit and Save buttons. "
    "Nothing has been written. Do not call write_vault: the user saves, or edits first, with "
    "the button, and a message will arrive when they do. Say in one line that the draft is "
    "ready to review, then stop and wait. If they reply in chat instead, treat it as feedback; "
    "if you then propose again, tell them the earlier card is out of date and not to click it. "
    "If the user says no card appeared, do not save around it: tell them to set review_card: off "
    "(LOCI_REVIEW_CARD=off in this client's Loci MCP entry) and restart the client, then propose again."
)
_REVIEW_SHOWN_DUPLICATE = (
    "The user is looking at this draft in a review card, and the card says a similar node "
    "already exists (`duplicate`) and lets them choose: save a new node anyway, or have you "
    "update the existing one. Nothing has been written. Do not ask about the duplicate in chat "
    "and do not call write_vault. Say the draft is ready to review, then stop and wait; a "
    "message will arrive with their choice. If they reply in chat instead and you propose again, "
    "tell them the earlier card is out of date and not to click it. "
    "If the user says no card appeared, do not save around it: tell them to set review_card: off "
    "(LOCI_REVIEW_CARD=off in this client's Loci MCP entry) and restart the client, then propose again."
)
_REVIEW_SHOWN_WITH_ERRORS = (
    "The draft has problems, listed in `errors` and shown on the card, so Save is disabled. "
    "Nothing has been written. Do not call write_vault. On the card the user can fix an empty "
    "title or remove a relation with its x; if the title is empty, supply one. For anything else "
    "(type, subtype, a relation's type, uid, has_asset) correct the fields yourself and call "
    "propose_save once more. Retry at most once: if errors remain, show them to the user in chat "
    "and ask what to change; never invent a value for a required field. If you propose again, "
    "tell the user the earlier card is out of date and not to click it. "
    "If the user says no card appeared, do not save around it: tell them to set review_card: off "
    "(LOCI_REVIEW_CARD=off in this client's Loci MCP entry) and restart the client, then propose again."
)
_REVIEW_UNSUPPORTED = (
    "For this client the review happens in chat (a card, if one is shown, cannot save). Nothing has been written. Show the draft to the "
    "user in chat (title, type, summary, tags, relations, body), ask them to confirm, then call "
    "write_vault with the fields in `draft`, unchanged, and the `review_token` (allow_duplicate=true "
    "only if they chose to save a duplicate). A `review_token` is issued only when `errors` is empty: "
    "if it is not, fix them once and call propose_save again; if any remain, show them to the "
    "user and ask what to change. Mention any `warnings` too, and show the draft's `similar` list "
    "(title-only matches) as a non-blocking heads-up."
)


# Both forms of the view link: the nested one is current, the flat one is the deprecated spelling
# that some hosts still read. A host that reads neither stays in text mode, with no error to show.
# Attached by apply_review_card_setting only while the card is on: a host renders the view for any
# tool that carries the link, whatever the result says.
_PROPOSE_SAVE_UI_META = {"ui": {"resourceUri": NODE_VIEW_URI}, "ui/resourceUri": NODE_VIEW_URI}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def propose_save(
    type: str,
    title: str,
    body: str,
    tags: list[str] = None,
    domains: list[str] = None,
    summary: str = None,
    author: str = "self",
    relations: list[dict] = None,
    references: list[dict] = None,
    extra_fields: dict = None,
    review_token: str = None,
    ctx: Context = None,
) -> CallToolResult:
    """
    Show the user a draft node for review before it is saved. Writes no node
    (like every tool here, the first call in an unseeded vault seeds its meta files).

    Call this whenever the user wants to see, preview or review a note before it is
    saved. When the result says `review: "shown"` the card is the preview, so do not
    describe the draft in chat as well.

    Takes the same fields as write_vault, whose description lists the extra_fields
    each type requires. Clients that can render it open a card
    showing the node as it will be stored, with Edit and Save buttons; the user
    saves (or edits, then saves) there, and a message normally tells you what happened (if the
    user says they saved and none arrived, read the node back to check).
    The card is experimental and off unless the user has turned it on; while it is off
    every client gets `review: "unsupported"`, so follow the result, not this paragraph.
    Other clients get `review: "unsupported"` and the draft, and the save goes
    through chat and write_vault with the `review_token` it returns. A client that declares the extension
    but does not render the card (Dispatch's phone or relay, for example) is treated as
    unsupported too; the server checks the client, not only its declaration. When review is "shown", do not call write_vault yourself: stop
    and wait for the message that follows the click.

    Returns {review: "shown" | "unsupported", message, draft, relations,
    duplicate, similar, errors, warnings, tag_warnings?, review_token?, policy_note?}.
    `policy_note` is present only when the draft has no `errors` and the type saves
    automatically under the user's policy (`behavior.yaml`) with review not forced by
    `review_before_save`: no policy-driven review was required. An additions rule that
    demands review contradicts that policy — when such a rule is why propose_save was
    called, say so in one line. `message` says what to do next.
    `errors` are problems to fix before saving (everything write_vault would
    refuse, plus a blank title); `duplicate` is the existing node it would
    collide with on an identical source_url; `similar` lists nodes whose title
    merely resembles this one (a note is not refused for that — it is saved
    with a `duplicate` review item); `warnings` includes relation targets that
    are not in the vault. The check is advisory: write_vault runs its own gates
    on Save.
    Where the card cannot be shown and `errors` is empty the result also carries a `review_token`:
    pass it, with the note unchanged, to write_vault once the user confirms.
    (`review_token` as an argument is for the card re-checking its own draft.)
    """
    out = vault.propose_save(
        type=type, title=title, body=body, tags=tags, domains=domains, summary=summary,
        author=author, relations=relations, references=references, extra_fields=extra_fields,
    )
    subtype = (extra_fields or {}).get("subtype")
    if not isinstance(subtype, str) or not subtype:
        subtype = None
    if not out["errors"] and not review_gate.type_requires_review(type, subtype):
        label = f"{type} ({subtype})" if subtype else type
        out["policy_note"] = (
            f"{label} is automatic in the user's save policy (behavior.yaml), so a "
            "policy-driven review was not required; a preview the user asked for is "
            "still valid. If you called propose_save because a rule in the vault's "
            "skill additions required review, that rule contradicts the policy — tell "
            "the user in one line; otherwise say nothing about it."
        )
    meta = None
    if _client_supports_apps(ctx):
        # The card's permission to save rides in `_meta`, which a host gives to the view and does
        # not put in front of the model: in a client that renders the card, only the card can save.
        token = review_token if review_gate.is_valid_card_token(review_token) else review_gate.issue(review_gate.CARD)
        meta = {review_gate.META_KEY: token}
        out["review"] = "shown"
        out["message"] = (
            _REVIEW_SHOWN_WITH_ERRORS if out["errors"]
            else _REVIEW_SHOWN_DUPLICATE if out["duplicate"]
            else _REVIEW_SHOWN
        )
        if out["duplicate"]:
            # The card offers this choice itself; the generic "ask the user whether to update"
            # in the gate's own message would send the model to ask it a second time in chat.
            out["duplicate"] = {k: v for k, v in out["duplicate"].items() if k != "message"}
    else:
        out["review"] = "unsupported"
        out["message"] = _REVIEW_UNSUPPORTED
        if not out["errors"]:
            out["review_token"] = review_gate.issue(review_gate.CHAT, out["draft"])
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(out, ensure_ascii=False))],
        structuredContent=out,
        _meta=meta,
    )


# The review-list card is the same shape as propose_save: a `ui` link attached to the tool while
# the card is on, and a plain-text list for every other client. Nothing is written here — the
# answer the user picks comes back as a message, and the model applies it through the apply path.
_REVIEW_LIST_SHOWN = (
    "The user is looking at the list of open review questions in a card. Nothing has been "
    "applied. Do not apply any answer yourself: the user picks one on the card, and a message "
    "will arrive with their choice. Say in one line that the questions are ready to review, "
    "then stop and wait. When the answer message arrives, apply it for every note listed with "
    "`apply_review_answer`, then continue."
)
_REVIEW_LIST_UI_META = {"ui": {"resourceUri": REVIEW_LIST_URI}, "ui/resourceUri": REVIEW_LIST_URI}


@mcp.resource(
    REVIEW_LIST_URI,
    name="Review list",
    description="Interactive card listing open review questions with answer buttons.",
    mime_type=UI_MIME,
)
def review_list_view() -> str:
    return review_list_html()


# Kept so apply_review_card_setting can take the view out of resources/list while the card is
# off and put it back when it is on, exactly like the node view.
_REVIEW_LIST_RESOURCE = mcp._resource_manager._resources[REVIEW_LIST_URI]


# The review question, translated for the plain-text fallback (the English string
# is the key, mirroring the card's and the web app's tables).
_REVIEW_QUESTION_RU = {
    "What does it belong to?": "К чему это относится?",
    "Do I already have it?": "Это у меня уже есть?",
    "Do you want this task or project?": "Хотите эту задачу или проект?",
    "Do you want to keep this note?": "Хотите оставить эту заметку?",
    "Archive this completed item?": "Архивировать завершённый элемент?",
}


def _question_text(question: str, lang: str) -> str:
    """The review question in the configured language; English is the key."""
    if lang == "ru-RU":
        return _REVIEW_QUESTION_RU.get(question, question)
    return question


# The closure word an archive entry's derived reason starts with, in Russian.
_ARCHIVE_LABEL_RU = {
    "Done": "Готово",
    "Cancelled": "Отменено",
    "Duplicate": "Дубликат",
    "Completed": "Завершено",
    "Abandoned": "Заброшено",
    "Finished": "Завершено",
    "Ended": "Завершилось",
}


def _entry_reason_text(entry: dict, lang: str) -> str:
    """An entry's reason for display. An archive entry's reason is derived by
    the server (the server ignores the reason echoed back with an archive
    answer), so it is shown translated in Russian; a stored kind's reason is
    matched verbatim, so it is always printed exactly as stored."""
    reason = str(entry.get("reason") or "")
    info = entry.get("archive")
    if lang == "ru-RU" and entry.get("kind") == "archive" and isinstance(info, dict):
        label = _ARCHIVE_LABEL_RU.get(str(info.get("label") or ""), str(info.get("label") or ""))
        return f"{label} {info.get('date', '')} ({info.get('days', '')} дн. назад)"
    return reason


def _fill_answer_type(entry: dict, answer: str) -> str:
    """Fill the relation answer's `<type>` placeholder with the target's subtype
    when it has one, else its type (the same substitution the card makes before
    showing it)."""
    if "<type>" not in answer:
        return answer
    target = entry.get("target") or {}
    t = str(target.get("subtype") or target.get("type") or "").strip() or "node"
    return answer.replace("<type>", t)


def _type_label(subtype, ttype) -> str:
    """The node type for display: "subtype · type" when a subtype is present (a
    person entity shows "person · entity"), else the type or subtype alone."""
    subtype = str(subtype or "").strip()
    ttype = str(ttype or "").strip()
    if subtype and ttype:
        return f"{subtype} · {ttype}"
    return subtype or ttype


def _review_list_text(result: dict) -> str:
    """The plain-text fallback: one line per question with the note and target
    uids, so the model can apply an answer from the text list alone. Never empty:
    a vault with nothing pending still says so."""
    entries = result.get("entries") or []
    total = result.get("total", 0)
    update = result.get("update")
    update_line = f"\n{update['message']}" if update else ""
    if not entries:
        return "No open review questions." + update_line
    lang = get_language()
    lines = [f"{total} open review question{'s' if total != 1 else ''}."]
    for i, entry in enumerate(entries, 1):
        kind = entry.get("kind", "")
        question = _question_text(str(entry.get("question") or ""), lang)
        # For stored kinds the reason is matched verbatim by the server, so
        # print it exactly — JSON-quoted, whitespace and newlines intact — never
        # stripped. An archive entry's derived reason is shown localized.
        reason = _entry_reason_text(entry, lang)
        reason_text = json.dumps(reason, ensure_ascii=False) if reason else "(no reason)"
        target = entry.get("target")
        notes = entry.get("notes") or []
        answers = entry.get("answers") or []
        target_text = ""
        if target and target.get("uid"):
            name = str(target.get("title") or "").strip()
            label = _type_label(target.get("subtype"), target.get("type"))
            target_text = (
                f" (target uid {target['uid']}"
                + (f" · \"{name}\"" if name else "")
                + (f" · {label}" if label else "")
                + ")"
            )
        notes_text = ", ".join(
            f"note {n.get('uid') or '?'} · \"{str(n.get('title') or '').strip()}\""
            + (f" · {_type_label(n.get('subtype'), n.get('type'))}" if _type_label(n.get('subtype'), n.get('type')) else "")
            for n in notes
        ) or "—"
        answers_text = " | ".join(_fill_answer_type(entry, a) for a in answers)
        lines.append(f"{i}. {kind} — {question} — reason {reason_text}{target_text} — {notes_text} — answers: {answers_text}")
    if result.get("next_offset") is not None:
        lines.append(
            f"(more follow: call review_list again with offset={result.get('next_offset')} "
            "to see the next page)"
        )
    return "\n".join(lines) + update_line


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def review_list(offset: int = 0, limit: int = 5, ctx: Context = None) -> CallToolResult:
    """
    List the user's open review questions — notes waiting for a decision — on a
    card, or as plain text where no card can be shown. Writes nothing.

    Each entry is one question the vault is holding: a relation that may point
    at the wrong node, a duplicate title, a task the user was unsure about, a
    node whose type is in doubt, or an `archive` entry — a closed note (a task
    done, a finished reading log, an ended event, …) untouched for 90 days
    with no parent task still todo or in-progress, asking whether to archive it
    (Archive / Keep).
    `reason` is the question; `notes` are the notes
    it affects; `target` is the node a relation/duplicate item points at (else
    null); `answers` are the answer labels. An `archive` entry is derived, not
    stored on the note: Archive patches state: archived + archived_at, Keep
    writes nothing and the entry returns on the next review.

    On a client that can render the card, the card lists every question with its
    answers as buttons and a text box for the free-form answers ("Edit", "Change
    type", "Another <type>", "Someone else"). The user picks an answer there, and a message
    arrives with their choice: the kind, reason, target uid (when there is one),
    the affected notes, the answer, and any free-form text. Apply that answer
    once with `apply_review_answer` (kind, target_uid, answer, note_uids=[…],
    reason, extra=…, user_confirmed=true), passing every note in the entry.

    On a client that cannot render the card, the same list comes back as plain
    text, one line per question with its answers; show it in chat and ask the
    user, then apply the answer the same way.

    Returns {review: "shown", message, entries, total, offset, limit, next_offset}
    on the card, or the plain-text list otherwise. Page with offset/limit.
    """
    result = vault.review_list(offset=offset, limit=limit)
    update = update_check.pending()
    if update:
        result = {**result, "update": {**update, "message": update_check.message(update)}}
    if _client_supports_apps(ctx):
        out = dict(result)
        out["review"] = "shown"
        out["message"] = _REVIEW_LIST_SHOWN
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(out, ensure_ascii=False))],
            structuredContent=out,
            _meta={"loci/language": get_language()},
        )
    return CallToolResult(content=[TextContent(type="text", text=_review_list_text(result))])


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def daily_summary() -> dict:
    """
    The daily run's starting point (read-only). The `loci-daily` skill tells the
    agent to call this first; it returns everything the daily run works from:

      queued_transcripts  the session-end transcript paths recorded by
                          `loci hook session-end` — one per finished chat.
      read_at             the ISO timestamp the queue was read at; pass it back
                          to `clear_session_queue` as `as_of` so a transcript
                          recorded again mid-run survives the clear.
      transcript_notes    {transcript path: note uid} — the conversation note a
                          previous run already made for each transcript, so a
                          chat recorded again keeps one note. Record a new
                          mapping with `record_transcript_note`.
      last_success        the ISO timestamp of the last successful daily run,
                          or null when there has been none (record the end of
                          this run with `record_daily_run`).
      stored_edits        the notes whose `needs_user_review` items carry an
                          `edit` field — an edit the user typed in the web app
                          and stored for the daily run to apply. Each entry is
                          {uid, path, title, type, subtype, item}; `item` is the
                          stored item including its `edit` value (a string for a
                          task "Edit", {"type": ...} for a node "Change type",
                          {"entity": <name>} for a relation "Someone else").
                          Apply them with `apply_stored_edits`.
      review_list         the open review questions (the same shape the
                          review_list tool returns), grouped.

    This call writes nothing and applies nothing: `queued_transcripts` is
    read-only here. Apply the work through the existing tools (read_vault,
    write_vault, patch_vault, apply_review_answer, resolve_review_item,
    apply_stored_edits), and drain the queue with `clear_session_queue` — only
    the transcripts you have processed — following the loci-daily skill. Record
    a successful run with `record_daily_run` when you are done.
    """
    return vault.daily_summary()


# The setup card mirrors the Setup page: setup_status' checklist, but interactive —
# each item can be removed, the vault path can be entered or changed, and the card's
# "Set up" button copies a ready-to-send message for the user to paste in the chat.
# The message carries the chosen vault path and any items to skip; the assistant
# then follows the Setup steps in read_meta(file="agent-instructions").
_SETUP_SHOWN = (
    "The checklist is on the card. Ask the user \"Shall I set up everything?\" and wait. "
    "When the user confirms — by replying yes, or by pasting the setup message the card's "
    "Set up button copies — follow the Setup steps in read_meta(file=\"agent-instructions\") "
    "for the items, honouring the vault path and any items the message says to skip. "
    "Do not run any setup step before the user confirms."
)
_SETUP_UI_META = {"ui": {"resourceUri": SETUP_URI}, "ui/resourceUri": SETUP_URI}

# The settings card mirrors the Settings page: the save policy, edited on the
# card and applied by the card itself through update_behavior. Nothing is sent
# back as a message for the model to apply.
_SETTINGS_SHOWN = (
    "The user is looking at the save policy in a settings card. Nothing has been changed. "
    "Say in one line that the policy is ready to edit, then stop and wait. The card "
    "applies the user's change itself through update_behavior, so do not call it. "
    "When the user has changed something, the card reports \"policy saved\"; say nothing "
    "more unless they ask."
)
_SETTINGS_UI_META = {"ui": {"resourceUri": SETTINGS_URI}, "ui/resourceUri": SETTINGS_URI}


@mcp.resource(
    SETUP_URI,
    name="Setup",
    description="Interactive card showing the setup checklist: remove items, change the vault, and Set up copies a ready-to-send message for the user to paste in the chat.",
    mime_type=UI_MIME,
)
def setup_view() -> str:
    return setup_html()


@mcp.resource(
    SETTINGS_URI,
    name="Settings",
    description="Interactive card for the save policy (automatic saving and the ask-first types); Save applies the change directly.",
    mime_type=UI_MIME,
)
def settings_view() -> str:
    return settings_html()


# Kept so apply_review_card_setting can take the views out of resources/list while the card is
# off and put them back when it is on, exactly like the node and review-list views.
_SETUP_RESOURCE = mcp._resource_manager._resources[SETUP_URI]
_SETTINGS_RESOURCE = mcp._resource_manager._resources[SETTINGS_URI]


_SHOW_NOTE_UI_META = {"ui": {"resourceUri": SHOW_NOTE_URI}, "ui/resourceUri": SHOW_NOTE_URI}
_SHOW_NOTE_BODY_MAX = 20000


@mcp.resource(
    SHOW_NOTE_URI,
    name="Note",
    description="One line with a note's title and a View button that opens it.",
    mime_type=UI_MIME,
)
def show_note_view() -> str:
    return show_note_html()


_SHOW_NOTE_RESOURCE = mcp._resource_manager._resources[SHOW_NOTE_URI]


def _card_text(value) -> str:
    """A frontmatter value as text the protocol can carry. YAML escapes can spell lone
    surrogates, and one of those in a result ends the server process."""
    return str(value).encode("utf-16", "surrogatepass").decode("utf-16", "replace")[:1000]


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def show_note(uid: str, ctx: Context = None) -> CallToolResult:
    """
    Offer a way to open a saved note: a View button or a link. Read-only, and it
    returns neither the note's body nor its summary: to read, quote, explain or
    summarise a note, use read_vault. That includes being asked what a note says.

    Call it when the user asks for a link to a note or to open it, and after a
    save whose result has `view_card: true`, if the user asked for that save (not
    for the conversation note, not during an inbox or directory batch, and not
    after a save made on the review card, which has already shown the note).

    With `view: "shown"` the user has a line with the title and a View button, so
    do not paste the note after a save. With `view: "unsupported"` there is no
    card: give the `url` as a [View note](url) link, never construct one, or
    without a `url` give the `path`; if they asked to see the content, show it
    with read_vault. If they asked for a link, give the `url` (or `path`) even
    when `view` is "shown", and do the same if they say they see no card.

    Args:
        uid: the note's 8-character hex uid.
    """
    out: dict = {}
    body = ""
    try:
        if not re.fullmatch(r"[0-9a-f]{8}", uid):
            raise FileNotFoundError(uid)
        # The node file itself: vault.get would append an asset's content and path.
        path = vault.node_path(uid)
        fm, body = load_frontmatter(path.read_text(encoding="utf-8"))
        if fm is None:
            raise FileNotFoundError(uid)
        out = {"uid": uid, "path": str(path)}
        for key in ("title", "type", "subtype"):
            if fm.get(key):
                out[key] = _card_text(fm[key])
    except (OSError, ValueError):
        out = {"error": f"No note with uid {uid!r} could be read."}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(out))], structuredContent=out,
        )
    out = _with_url(out)
    meta = None
    if _client_supports_apps(ctx):
        out["view"] = "shown"
        # The note's text goes to the card only, not into the model's context.
        meta = {
            "loci/body": body.strip()[:_SHOW_NOTE_BODY_MAX],
            "loci/summary": _card_text(fm.get("summary") or ""),
            "loci/truncated": len(body.strip()) > _SHOW_NOTE_BODY_MAX,
            "loci/language": get_language(),
        }
    else:
        out["view"] = "unsupported"
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(out, ensure_ascii=False))],
        structuredContent=out,
        _meta=meta,
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def setup_status(ctx: Context = None) -> CallToolResult:
    """
    Report what Loci can determine about setup for the connected app, so the
    setup card (or its text fallback) can render a checklist. Read-only.

    When the user says "Set up Loci", call this and present the six items for
    approval, then ask "Shall I set up everything?" and, once the user confirms
    — by replying yes, or by pasting the setup message the card's "Set up"
    button copies — follow the Setup steps in the agent-instructions text
    (`read_meta(file="agent-instructions")`): inspect the folder with
    `inspect_vault`, set the vault folder with `set_vault_root` (say whether the
    folder already has a vault), turn automatic saving on with `update_behavior`,
    save that text in this app's memory, create the daily scheduled task, show
    and fix the old-rules lines, tell the user to allow `write_vault`, and run
    Test Loci.

    On a client that can render the card, the checklist is shown there as an
    interactive card (`setup` is `"shown"`; do not repeat the checklist in
    chat). The user can remove items (an × per row), enter or change the vault
    path, and press "Set up". The card's "Set up" button copies a ready-to-send
    message — the chosen vault path and any items to skip — for the user to paste
    in the chat; honour the vault path and the skips that message carries, and do
    not act before the user confirms. On any other client the same data comes
    back as text.

    Returns {vault, automatic_saving, ask_first, review_forced, version, types, items}.
    `vault` is
    {set, path}; `automatic_saving` and `ask_first` are the effective save
    policy; `review_forced` is whether the global `review_before_save` force is
    on; `version` is the running Loci; `types` is the full type vocabulary (the
    settings card's ask-first checkboxes); `items` is one entry per setup item
    (vault location, automatic saving, old rules, agent instructions, daily
    summary, app permission). The three Loci cannot determine — the agent
    instructions in this app's own memory, the daily scheduled task, the app's
    write_vault permission — carry `done: null` and a `detail` saying what the
    user or the agent must do.
    """
    out = vault.setup_status()
    if _client_supports_apps(ctx):
        out["setup"] = "shown"
        out["message"] = _SETUP_SHOWN
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(out, ensure_ascii=False))],
            structuredContent=out,
            _meta={"loci/language": get_language()},
        )
    return out


def _settings_text(out: dict) -> str:
    """The plain-text fallback for the settings card: the save policy as readable
    text, so the model can present it and apply a change from chat."""
    on = "on" if out["automatic_saving"] else "off"
    ask = ", ".join(out["ask_first"]) if out["ask_first"] else "none"
    lines = [f"Automatic saving is {on}.", f"Ask-first types: {ask}."]
    if out["review_forced"]:
        lines.append(
            "The `review_before_save` setting overrides this file and asks before "
            "saving every type."
        )
    lines.append("Types: " + ", ".join(out["types"]) + ".")
    update = out.get("update")
    if update:
        lines.append(f"Daily check for new versions is {'on' if update['update_check'] else 'off'}.")
        lines.append(f"Automatic install of new versions is {'on' if update['auto_update'] else 'off'}.")
        lines.append(f"Installed version: {update['installed']}. Change these with set_update_settings.")
    return "\n".join(lines)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def settings(ctx: Context = None) -> CallToolResult:
    """
    Show the current save policy and update settings on a settings card, or as text where no card
    can be shown. Read-only: nothing is changed here.

    Call this only when the user asks to see or change their Loci settings. It puts
    a card in front of them. To read the policy yourself, use
    read_meta(file="behavior"), which shows nothing. Do not call it before a save:
    write_vault applies the policy itself.

    The card shows the `automatic_saving` toggle and the ask-first checkbox list
    (the type vocabulary). The user edits there and the card applies the change
    itself through `update_behavior` (automatic_saving, ask_first,
    user_confirmed=true) — do not call it. On a client without the card, show
    the text version and ask the user what to change, then call
    `update_behavior` the same way.

    Returns {settings: "shown", message, automatic_saving, ask_first,
    review_forced, types} on the card, or the plain-text policy otherwise.
    """
    status = vault.setup_status()
    out = {
        "automatic_saving": status["automatic_saving"],
        "ask_first": status["ask_first"],
        "review_forced": status["review_forced"],
        "types": status["types"],
        "update": {key: value for key, value in update_check.status().items()
                   if key in ("update_check", "auto_update", "installed")},
    }
    if _client_supports_apps(ctx):
        out["settings"] = "shown"
        out["message"] = _SETTINGS_SHOWN
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(out, ensure_ascii=False))],
            structuredContent=out,
            _meta={"loci/language": get_language()},
        )
    return CallToolResult(content=[TextContent(type="text", text=_settings_text(out))])


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def check_for_updates() -> dict:
    """
    Ask PyPI now whether a newer Loci exists. Call it when the user asks about
    updates or versions. It installs nothing. It works with the daily check
    turned off, because the user is asking, but not with LOCI_UPDATE_CHECK=off.

    Returns {installed, running, latest, update_available, restart_needed,
    reached_pypi, update_check, auto_update, notes_url, command, message}.
    """
    out = await anyio.to_thread.run_sync(functools.partial(update_check.check, force=True, install=False))
    if out["restart_needed"] or out["update_available"]:
        out["message"] = update_check.message(out)
    elif out["reached_pypi"]:
        out["message"] = f"Loci {out['installed']} is the latest version."
    else:
        out["message"] = "PyPI could not be reached."
    return out


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def set_update_settings(check: bool | None = None, auto_install: bool | None = None,
                        user_confirmed: bool = False) -> dict:
    """
    Change how Loci handles new versions on this computer. Call it only when the
    user asks. `check` (default on) looks on PyPI at most once a day.
    `auto_install` (default off) installs a new version found that way, for a
    uv tool install on macOS or Linux; it takes effect after a restart.

    Args:
        check: Turn the daily check on or off. None leaves it as it is.
        auto_install: Turn automatic install on or off. None leaves it as it is.
        user_confirmed: True only after the user asked for this change.
    """
    if not user_confirmed:
        return {"error": "Ask the user first, then call again with user_confirmed=true."}
    try:
        return update_check.set_settings(check, auto_install)
    except (OSError, ValueError, yaml.YAMLError) as e:
        return {"error": str(e)}


# The throwaway note test_loci writes and removes, so a self-test that leaks is
# visible as such rather than mistaken for a real note.
_TEST_NOTE_TITLE = "Loci setup check"


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def test_loci() -> dict:
    """
    Run the "Test Loci" self-check: save a throwaway note, find it, remove it.

    Returns {saved, found, removed}: `saved` is the throwaway note's uid, `found`
    is whether it could be read back, and `removed` is True once it is gone. A
    failing check returns {error} and still removes the note, so it never leaves
    a note behind.
    """
    uid = None
    try:
        saved = vault.save(
            type="document",
            title=_TEST_NOTE_TITLE,
            body="Written and removed by the Loci setup check.",
            extra_fields={"status": "draft", "subtype": "note"},
        )
        uid = saved.get("uid") if isinstance(saved, dict) else None
        if not uid:
            raise ValueError("the write returned no uid")
        found = bool(vault.get(uid))
    except Exception as e:
        if uid:
            try:
                vault.delete(uid)
            except Exception:  # pragma: no cover - best-effort cleanup
                pass
        return {"error": str(e)}
    try:
        vault.delete(uid)
    except Exception as e:
        return {"error": f"The self-test could not remove its note: {e}"}
    return {"saved": uid, "found": found, "removed": True}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def record_daily_run(iso: str = None) -> dict:
    """
    Record that a daily run finished successfully, so the next run's
    `daily_summary` can report `last_success`. Call this once, at the end of a
    run that has applied its transcripts and stored edits.

    The timestamp is local machine state (beside config.yml, like the session
    queue), not part of the vault, so this tool needs no vault.

    Args:
        iso: The ISO timestamp to store. Omit it to store the current time
             (UTC, ISO-8601) now.

    Returns {"last_success": <iso>}.
    """
    from loci.tools import session_queue

    timestamp = str(iso).strip() if iso else datetime.now(timezone.utc).isoformat()
    session_queue.record_success(timestamp)
    return {"last_success": session_queue.last_success()}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def clear_session_queue(paths: list[str], as_of: str = None) -> dict:
    """
    Remove only the given transcript paths from the local session queue —
    the finished-session transcript paths `loci hook session-end` recorded —
    and return {"cleared": N}, the number of entries removed (0 when none of
    the paths were queued).

    Pass only the paths you have fully processed into their conversation notes.
    Pass `as_of` back as the `read_at` timestamp `daily_summary` returned: an
    entry whose path matches but whose `recorded_at` is later than `as_of` (a
    transcript recorded again while the run was in flight) is kept, so the next
    run picks it up. Never clear paths you have not processed; clearing is final
    for those paths.

    The queue is local machine state (it sits beside config.yml), not part of
    the vault, and clearing it applies only the paths you already handled, so
    this tool needs no vault and no confirmation.

    Args:
        paths: The transcript paths to remove, exactly as daily_summary returned
               them in queued_transcripts (the ones you have processed).
        as_of: The `read_at` timestamp from daily_summary; entries recorded at or
               before it are removed, ones recorded later are kept.
    """
    from loci.tools import session_queue

    return {"cleared": session_queue.clear(paths, as_of=as_of)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def record_transcript_note(path: str, uid: str) -> dict:
    """
    Record that the conversation note for a finished chat is the vault node
    `uid`, so a chat that is recorded again on another day keeps ONE note
    instead of getting a new one each run. This is the per-computer
    transcript→note map the daily run reads back in `daily_summary`'s
    `transcript_notes`.

    The map is local machine state (beside config.yml, like the session queue),
    not part of the vault, so this tool needs no vault and no confirmation.
    Call it after you create (or update) the note for a transcript, with the
    note's uid.

    Args:
        path: The transcript path, exactly as daily_summary returned it in
              queued_transcripts.
        uid:  The uid of the conversation note that holds (or now holds) this
              transcript's summary.
    """
    from loci.tools import session_queue

    session_queue.record_note(path, uid)
    return {"path": str(path), "uid": str(uid)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def apply_stored_edits() -> dict:
    """
    Apply the stored edits `daily_summary` returned in `stored_edits` — edits
    the user typed in the web app and stored for the daily run to apply.
    Applies them correctly, as ONE commit per edit group:

      * relation "Someone else" ({"entity": name}): reuse the existing node of
        the TARGET's kind (its type and subtype) with that name — never the node
        the user rejected — or create ONE such node, never one per note, then
        re-point each note's relation edge that pointed at the old uid to that
        node and resolve the review item. An existing ask-first node IS linked:
        only creating one is refused.
      * node "Change type" ({"type": X}): patch the note's type to X and
        resolve the review item.
      * task "Edit" (a plain string): returned under `unapplied` for you to map
        to the concrete field it names (due_date, status, or title), patch that
        field, and resolve the review item yourself.

    Not every edit applies here: an entity edit whose target has no existing
    node and is ask-first or unbuildable, one whose name matches more than one
    node, and an invalid type change come back under `unapplied` with their
    review items intact — keep those (do NOT resolve them) and report them in
    the daily summary. Each `unapplied` entry carries a `reason` saying why it
    was not applied; a task "Edit" is the one you apply yourself.

    Returns {"applied": N, "unapplied": [{uid, item, edit, reason}, ...]}.

    The edits are decisions the user already stored via the review UI, so this
    needs no user_confirmed: applying them is following the user's stored
    instruction, not deciding it.
    """
    try:
        return vault.apply_stored_edits()
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def apply_review_answer(
    kind: str,
    target_uid: Optional[str] = None,
    answer: str = None,
    note_uids: list = None,
    reason: str = None,
    extra: Optional[str] = None,
    user_confirmed: bool = False,
) -> dict:
    """
    Apply one review-card answer to every note in an entry, as one undoable
    commit. The `review_list` card sends the user's choice back to you as a
    message; apply it by calling this once with the entry's `kind`, `reason` and
    `target_uid` (when there is one) unchanged, the `answer` label the card
    returned, and all of the entry's notes as `note_uids`.

    This call IS the user's action — invoke it only on an explicit answer, never
    to pick an answer for them. One call is one undoable commit across all the
    notes (history_vault shows it; undo_last_vault_change undoes it).

    Ask the user first, every time: applying the answer changes the notes. Show
    them the question, then call this with `user_confirmed=true` only after they
    said yes. Without it nothing is written and an error says why.

    Args:
        kind: relation | duplicate | task | node | archive (from the entry).
        target_uid: The uid a relation/duplicate entry points at, else None.
        answer: One of the answer labels the entry's `answers` returned.
        note_uids: The uids of the entry's notes — pass them all in one call.
        reason: The entry's `reason`.
        extra: relation "Yes" — a replacement target uid (from the candidates an
               "Another <type>" call returned). relation "Someone else" — the new
               entity's name. task "Edit" — the edit text. node "Change
               type" — the requested type. Omitted otherwise.
        user_confirmed: Must be true. Callers refuse without it.

    An `archive` entry is derived (no stored review item): "Archive" patches
    state: archived and archived_at on every note in `note_uids` in one commit —
    several uids in one call archives them all at once; "Keep" writes nothing and
    the entry returns on the next review.

    An edit answer ("Edit", "Change type", "Someone else", "Another <type>" with
    a name) is not stored here: the call returns {"edit": ..., "apply": true,
    "note_uids": [...], "kind": ..., "target_uid": ..., "notes": [...]} telling
    you to apply the change and then resolve the review items. Each note in
    `notes` carries an `items` list — call resolve_review_item once for EACH item
    in that list (a note can carry several same-key items that differ only by
    date). A duplicate "Merge" folds every note in `note_uids` into `target_uid`
    in one commit (bodies appended, frontmatter carried losslessly, inbound
    links and review items re-pointed, duplicates deleted); it refuses — nothing
    written — when a duplicate's type or subtype differs from the target's or
    two of the notes name different asset files. An unknown
    answer or a question that no longer matches a note returns {"error": ...}.
    """
    if not user_confirmed:
        return {"error": "Ask the user first. Show them the review question, then call again "
                         "with user_confirmed=true once they agree. Nothing was changed."}
    try:
        return vault.apply_review_answer(kind, target_uid, answer, note_uids, reason, extra, store_edit=False)
    except (FileNotFoundError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
def begin_batch(reason: str) -> dict:
    """
    Open a two-hour window in which write_vault needs no per-note review. Call it ONCE, and
    only after the user has approved a whole batch of saves (a directory import they confirmed;
    approve_inbox_plan already does this for the inbox). Never call it to save a single note
    for the user: that goes through propose_save.

    Args:
        reason: What the user approved, in a few words.
    """
    seconds = review_gate.begin_batch()
    return {"window_minutes": seconds // 60, "reason": reason}


_review_card_on = False


def apply_review_card_setting() -> bool:
    """
    Turn the MCP Apps cards on or off for this server from `review_gate.card_allowed()`,
    and return the result. On, propose_save links the node view, review_list the
    review-list view, setup_status the setup view, settings the settings view and
    show_note the View card,
    and a client that renders MCP Apps gets the card; off, the links are gone and
    every client gets the chat flow, and the views are not listed as resources.

    Runs once, at import (which is start-up for loci-mcp), not per call: hosts read the tool list once,
    so a tool's view link cannot change under a running connection. Changing the
    setting takes a restart of the agent (which restarts loci-mcp). `_client_supports_apps`
    reads the setting again on every call, so turning it off in config.yml while the server
    runs moves clients to the chat flow at once; turning it on needs the restart.
    """
    global _review_card_on
    _review_card_on = review_gate.card_allowed()
    # Relies on FastMCP reading Tool.meta and its resource table on every list request (mcp 1.x);
    # the handshake tests in tests/test_save_review.py check both directions over the wire.
    mcp._tool_manager.get_tool("propose_save").meta = (
        {**_PROPOSE_SAVE_UI_META, "ui": dict(_PROPOSE_SAVE_UI_META["ui"])} if _review_card_on else None
    )
    mcp._tool_manager.get_tool("review_list").meta = (
        {**_REVIEW_LIST_UI_META, "ui": dict(_REVIEW_LIST_UI_META["ui"])} if _review_card_on else None
    )
    mcp._tool_manager.get_tool("setup_status").meta = (
        {**_SETUP_UI_META, "ui": dict(_SETUP_UI_META["ui"])} if _review_card_on else None
    )
    mcp._tool_manager.get_tool("settings").meta = (
        {**_SETTINGS_UI_META, "ui": dict(_SETTINGS_UI_META["ui"])} if _review_card_on else None
    )
    mcp._tool_manager.get_tool("show_note").meta = (
        {**_SHOW_NOTE_UI_META, "ui": dict(_SHOW_NOTE_UI_META["ui"])} if _review_card_on else None
    )
    resources = mcp._resource_manager._resources
    if _review_card_on:
        resources[SHOW_NOTE_URI] = _SHOW_NOTE_RESOURCE
        resources[NODE_VIEW_URI] = _NODE_VIEW_RESOURCE
        resources[REVIEW_LIST_URI] = _REVIEW_LIST_RESOURCE
        resources[SETUP_URI] = _SETUP_RESOURCE
        resources[SETTINGS_URI] = _SETTINGS_RESOURCE
    else:
        resources.pop(NODE_VIEW_URI, None)
        resources.pop(REVIEW_LIST_URI, None)
        resources.pop(SETUP_URI, None)
        resources.pop(SETTINGS_URI, None)
        resources.pop(SHOW_NOTE_URI, None)
    return _review_card_on


apply_review_card_setting()


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def delete_vault(path: str) -> dict:
    """
    Delete a vault item permanently.

    Args:
        path: 8-character hex UID (e.g. "0b74b77c"), absolute path, or path
              relative to vault_root (e.g. "notes/my-note.md")

    Always confirm with the user before calling this. Deleting removes the node,
    but the vault history retains the deleted note's content, so a deletion is not
    silently permanent — it can be recovered with restore_vault (or
    undo_last_vault_change).
    """
    try:
        return vault.delete(path)
    except (FileNotFoundError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def patch_vault(path: str, updates: dict, body: str = None) -> dict:
    """
    Patch frontmatter fields on an existing vault item. updated_at is always bumped.

    Use this to correct or extend an existing item — e.g. add/remove relations,
    update tags, change status — without rewriting the whole file.

    Workflow:
      1. Call read_vault(path) to get the current content.
      2. Parse the fields you want to change and construct their new values in full
         (e.g. the complete new relations list, not just the items to add).
      3. Call patch_vault(path, updates={...}) with only the fields that changed.

    Args:
        path: 8-character hex UID (e.g. "0b74b77c"), absolute path, or path
              relative to vault_root (e.g. "notes/my-note.md").
              Prefer the UID when you have it — no lookup call is needed.
        updates: Dict of frontmatter fields to overwrite. Pass complete new values.
                 Common uses:
                   relations: [{uid: "a1b2c3d4", type: "belongs-to"}, ...]
                   tags: ["tag-a", "tag-b"]
                   status: "done"
                   summary: "Updated summary."
                 Do NOT put the body here — 'body' is not a frontmatter field.
                 A 'body' key in updates is rerouted to the body argument and a
                 warning is returned; a null value there clears the body.
                 Any stale 'body' key already in the file's frontmatter is
                 stripped on every patch.
        body: If provided, replaces the full body text. Always pass new body
              text here, never inside updates. Pass "" to clear it.

    Returns {uid, path, type, title, ...}, plus url (the node's address in the web
    app, while it is running with this vault; give it to the user as a
    [View note](url) link, never construct one) and tag_warnings when a tag names a
    project/entity/topic (belongs as a relation) or repeats the node's own type
    or subtype. The patch has already happened; surface the warning and offer the fix.
    Other warnings, all of which also arrive after the write: relation_warnings
    (unknown relation type), has_asset_warnings (unknown scheme or a missing
    scheme field in has_asset), and field_warnings (a field the patch touched
    now breaks its type's required fields or enum; a change to type or subtype
    checks the whole node).
    """
    try:
        return _with_url(vault.patch(path, updates, body))
    except (FileNotFoundError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def read_vault(path: str, commit: str = None) -> str:
    """
    Read a vault file.
    Accepts an 8-character hex UID (e.g. "0b74b77c"), an absolute path,
    or a path relative to vault_root (e.g. "my-note--0b74b77c.md").
    Prefer passing the UID when you have it — the path will be resolved automatically.

    With commit (a hash from history_vault), returns the file as it was right
    after that commit — also for a node that has since been changed or deleted.
    For a deleted node, pass the hash of the commit that deleted it with "~1"
    added (e.g. "a1b2c3d~1") to get the last version before the deletion.
    A commit from before a rename still works: the note is found at its old path.
    """
    try:
        return vault.get(path, commit)
    except (OSError, ValueError, HistoryError) as e:
        return str(e)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def read_vault_context(
    path: str,
    max_tokens: int = 4000,
    commit: str | None = None,
    chunk_offset: int = 0,
) -> dict:
    """Read a node in full if small, otherwise return its overview and chunks.

    Check "mode" first: the two shapes differ.
      mode="full"    — the whole note in "content". The outline fields below are
                       absent, not null.
      mode="outline" — title, summary, size_chars, estimated_tokens, max_tokens,
                       outline_hash, chunks_total, chunk_offset,
                       next_chunk_offset, and "chunks": a page of descriptors
                       (id, heading_path, part, parts, estimated_tokens, excerpt).
                       Choose chunks from the excerpts and heading paths; "content"
                       is absent.

    Read a chunk with read_vault_chunk, passing outline_hash and the SAME
    max_tokens — the hash covers the budget, so a different one is refused
    rather than answered with a different section. Use the same max_tokens when
    paging, too.

    Paging: chunks_total counts every chunk; next_chunk_offset (null on the last
    page) is the chunk_offset for the rest. An offset past the last chunk is an
    error, not an empty page.

    max_tokens bounds THIS response (chars/4, not a model tokenizer), not the
    whole walk: each chunk you then read costs up to that much again. A small
    budget cannot be honoured exactly — an outline always describes a usable
    page, so it may reach ~2000 characters however small max_tokens is.

    Errors arrive as {"error": "..."}, not as an exception.
    Accepts a UID, absolute path, or vault-relative path.
    """
    try:
        return vault.get_context(
            path, max_tokens=max_tokens, commit=commit, chunk_offset=chunk_offset,
        )
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def read_vault_chunk(
    path: str,
    chunk_id: str,
    outline_hash: str,
    max_tokens: int = 4000,
    commit: str | None = None,
) -> dict:
    """Read one bounded chunk named by a read_vault_context outline.

    Pass the path, chunk id, outline_hash, and the same max_tokens the outline
    was built with — chunk ids are positions in a split that depends on that
    budget. Returns chunk_id, uid, title, summary, heading_path, part, parts,
    estimated_tokens and content.

    If the note changed, or max_tokens differs from the outline's, the result is
    {"error": "..."} naming both causes: call read_vault_context again with the
    budget you intend to use and read with its new outline_hash. Heading paths in
    an outline may be shortened for size; the chunk result carries the full one.
    """
    try:
        return vault.get_chunk(
            path, chunk_id, outline_hash, max_tokens=max_tokens, commit=commit,
        )
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def history_vault(path: str, limit: int = 20) -> dict:
    """
    List the commits that changed a node, newest first:
    {commits: [{commit, author, date, subject}]}. Every vault write is one commit.

    Accepts a UID, absolute path or vault-relative path. A UID also works for a
    node that was deleted: history finds the file it last lived in.
    A node that was renamed or moved shows the commits of every path it had, also
    when you pass an old path. A commit "Renamed: old.md → new.md" marks the move.

    Edits made outside Loci — a rename in Finder, an edit in another editor — are
    recorded as soon as the app's file watcher sees them. With only loci-mcp
    running there is no watcher, so such an edit is not committed until the next
    Loci write, or until this call (like diff_vault and restore_vault) records
    pending outside changes first.

    Use this to find what happened to a node — for example when content is
    missing after a write — then diff_vault to see the change and
    restore_vault to undo it.
    """
    try:
        return {"commits": vault.history(path, limit)}
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def diff_vault(path: str, commit: str) -> dict:
    """
    Show the change one commit made to a node, as a unified diff:
    lines starting with "-" were removed, "+" were added.
    Get the commit hash from history_vault. Returns {diff} or {error}.
    A commit from before a rename still works: the note is found at its old path.
    Like history_vault, this records pending outside changes first, so an
    unrecorded rename or edit is not missed.
    """
    try:
        return {"diff": vault.diff(path, commit)}
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def restore_vault(path: str, commit: str) -> dict:
    """
    Put a node back as it was right after `commit`. Use it to repair a node
    that a write damaged, or to bring back a deleted node.

    You may call this without asking the user first: a restore is recorded as a
    new commit, nothing is lost, and it can itself be undone. But:
      1. Read the old version first (read_vault with commit) and check it holds
         the content you want back.
      2. If the node was changed after the damage, a restore also drops those
         newer changes. Ask the user first, or use read_vault with commit and
         patch_vault to put back only the missing part.
      3. Tell the user what you restored: node, commit and why.

    To restore a deleted node, pass its UID and the hash of the commit that
    deleted it with "~1" added (e.g. "a1b2c3d~1").
    A commit from before a rename restores the node at the path it has now.
    Returns {restored, uid, path, from_commit, was_deleted, commit}.
    """
    try:
        return vault.restore(path, commit)
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def undo_last_vault_change(commit: str = None) -> dict:
    """
    Undo the newest vault commit: a node it created is removed, a node it
    changed or deleted is put back as before. Recorded as a new commit, so
    calling it again undoes the undo.

    Use it right after a write that went wrong. If other writes came after the
    mistake, use history_vault and restore_vault on the one node instead.
    Pass `commit` (the hash the bad write returned, at least 7 characters) to
    undo only that change: if a newer one has landed since, nothing is undone
    and an error is returned.
    Tell the user what you undid. Returns {undone, undone_commit, files, commit}.
    """
    try:
        return vault.undo_last_change(commit)
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def list_conflicted_copies() -> dict:
    """
    List the "(conflicted copy …)" notes a sync tool (Nextcloud, Dropbox) left in
    the vault: the same note was edited on two computers. Read-only.
    Returns {copies: [...]}, one entry per copy with `copy` (file name),
    `original` (the note it came from) and `kind`:
      merged    the edits touch different lines; resolving merges them with no question
      conflict  both computers changed the same lines; `clashes` lists each one with
                the two versions (`a` = the kept file, `b` = the copy)
      restore   the original was deleted on the other computer; the edit is kept
      keep-both two different notes took one file name; both are kept
      error     the copy could not be read; `detail` says why
    Every entry carries a `token` for resolve_conflicted_copy.
    lint_vault also reports each copy, as `conflicted-copy`.
    """
    try:
        return {"copies": vault.conflicted_copies()}
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def resolve_conflicted_copy(copy: str, choices: list[str] = None, token: str = None,
                            user_confirmed: bool = False) -> dict:
    """
    Merge a conflicted copy into the note it came from, then delete the copy, as
    one recorded change (history_vault shows it; undo_last_vault_change undoes it).
    `copy` is the file name list_conflicted_copies returned.

    Ask the user first, every time: the merge changes the note. Show the user
    what list_conflicted_copies reported, then call this with `user_confirmed=true`
    only after they said yes. Without it nothing is written and an error says why.
    For kind `conflict`, never choose a side yourself. Show the user both versions
    of each clash and pass their answers: `choices` holds "a" (the kept file) or
    "b" (the copy) for each clash, in order. The other kinds take no `choices`;
    passing them is an error.

    `token` is required, for every kind: pass the one list_conflicted_copies
    returned for this copy. If either file changed since the listing, nothing is
    written and an error says so: list again.
    Returns {resolved, kind, commit} or {error}.
    """
    if not user_confirmed:
        return {"error": "Ask the user first. Show them the copy and its kind, then call again "
                         "with user_confirmed=true once they agree. Nothing was changed."}
    try:
        return vault.resolve_conflicted_copy(copy, choices, token)
    except (OSError, ValueError, HistoryError, MergeError, yaml.YAMLError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def fix_duplicate_uid(path: str, user_confirmed: bool = False) -> dict:
    """
    Give a note a new uid because an older note already holds its uid (lint_vault
    reports the newer file as `duplicate-uid`, for example a file dropped in with
    a copied header). `path` is the file lint_vault named.

    Ask the user first, every time: it rewrites the uid line of that file. Show
    the user both files, then call this with `user_confirmed=true` only after they
    said yes. Without it nothing is written and an error says why. The
    older node keeps the uid. Relations that point at the old uid mean the older
    node, so none of them is rewritten. Recorded as one commit; undo_last_vault_change
    undoes it. Refuses a file that is not the newer holder of a shared uid.
    Returns {path, old_uid, new_uid, commit} or {error}.
    """
    if not user_confirmed:
        return {"error": "Ask the user first. Show them both files, then call again "
                         "with user_confirmed=true once they agree. Nothing was changed."}
    try:
        return vault.fix_duplicate_uid(path)
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def resolve_review_item(path: str, item: dict, user_confirmed: bool = False) -> dict:
    """
    Remove one review item from a note's needs_user_review list, as a single
    recorded change (history_vault shows it; undo_last_vault_change undoes it).

    `item` is a dict identifying the item to remove, in the same shape a note's
    needs_user_review list holds (keys such as `item`, `uid`, `reason`,
    `added`). The resolver matches by VALUE, not position: it canonicalizes the
    passed item to a key (item kind, uid, reason, date-only `added`) and removes
    the first stored item whose key matches. `added` is compared by date only
    (`str(value)[:10]`), so time and timezone are ignored. Pass the item exactly
    as the note stores it (or re-read the note first); a no-match refuses with
    an error telling you to re-read the note.

    This is the canonical resolver for the review field: later tools call it once
    the user has acted on an item — accepted a suggested relation, resolved a
    duplicate, completed a task, or reviewed a node. It removes exactly one item
    and deletes the needs_user_review field entirely when the list becomes empty.

    Ask the user first, every time: removing the item changes the note. Show them
    the item, then call this with `user_confirmed=true` only after they said yes.
    Without it nothing is written and an error says why.

    Args:
        path: 8-character hex UID (e.g. "0b74b77c"), absolute path, or path
              relative to vault_root (e.g. "notes/my-note.md"). Prefer the UID.
        item: Dict identifying the item to remove, matching a stored item by
              value (item kind, uid, reason, and date-only `added`).
        user_confirmed: Must be true. Callers refuse without it.

    Returns {path, uid, removed, remaining, commit} or {error}.
    """
    if not user_confirmed:
        return {"error": "Ask the user first. Show them the review item, then call again "
                         "with user_confirmed=true once they agree. Nothing was changed."}
    try:
        return vault.resolve_review_item(path, item, user_confirmed=True)
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def list_vault(type: str = None) -> dict:
    """
    List items in a vault type folder. Omit type to list all folders.
    Returns {type_name: [filename, ...], ...}.
    If meta files were auto-updated at startup, result includes a "_notice" key.
    """
    global _startup_notice
    result = vault.list_items(type)
    if _startup_notice:
        result["_notice"] = _startup_notice
        _startup_notice = None  # show once, then clear
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def read_meta(file: str) -> str:
    """
    Read a vault meta file.
    file: type-dictionary | type-decision | tag-dictionary | field-dictionary |
          relation-dictionary | relation-dictionary-user |
          foreign-definitions | ontology | ontology-user |
          scheme-dictionary | scheme-dictionary-user | ontology-guide |
          has-asset-guide | update-workflow | agent-instructions | behavior | config

    type-decision         — the decision tree for picking a type when the content does not
                            name one. Read with type-dictionary when classifying.
    ontology              — machine-readable canonical type definitions (required fields,
                            optional fields, enum values). Source of truth for structure.
    ontology-user         — user-defined type extensions. Read before writing a node of a
                            user-defined type to confirm the type is registered.
    relation-dictionary   — machine-readable canonical relation types (name, group,
                            description, inverse). Source of truth for relation types.
    relation-dictionary-user — user-defined relation additions. Read to include custom
                            relation types alongside canonical ones.
    field-dictionary      — behavioral guidance: field descriptions, complex object schemas,
                            archiving patterns, temporal field rules (LLM-readable).
    scheme-dictionary     — canonical location schemes for has_asset fields (scheme names,
                            required/optional fields, capabilities). Read before constructing
                            any has_asset entry to confirm valid schemes and required fields.
    scheme-dictionary-user — user-defined location scheme additions.
    ontology-guide        — the user's prose guide to the ontology: what each type is for,
                            how relations and schemes work, how to extend them. Read this
                            when the user asks how the ontology works rather than what a
                            specific type requires — for structure, read ontology instead.
    has-asset-guide       — working guidance for has_asset: when to use each scheme, where
                            its identifiers come from, adopt vs. reference. Read before
                            writing or editing a has_asset entry.
    update-workflow       — the procedure for changing an existing node: patch semantics,
                            temporal-field archiving for entities, archive/unarchive,
                            delete. Read when the user wants to update rather than save.
    agent-instructions    — the standing agent instructions (recall, context, save,
                            ask-first). This is the same text the server sends in the
                            connection handshake.
    behavior              — the effective save policy (which types are automatic, which
                            are ask-first, and the current `review_before_save`), resolved
                            the way the review gate reads it: vault/skills/behavior.yaml
                            (or the packaged default) plus review_gate.review_required().
    config                — where Loci is pointed and which version it runs. Answerable
                            with no vault configured, so it also tells you *why* the other
                            tools are refusing.
    """
    # Every key but "config" and "agent-instructions" reads the vault, and the
    # registries fall back to the packaged reference copies when it is missing —
    # so without this guard an unconfigured server answers those keys from its
    # own defaults and looks configured. "config" is the exception on purpose:
    # it is how the model sees the empty vault_root behind a LOCI_NOT_CONFIGURED
    # refusal. "agent-instructions" is the same text the handshake already sends
    # with no vault (loaded at import), so it is answerable pre-vault too — the
    # setup card's "Copy text" needs it before the user has chosen a vault.
    if file not in ("config", "agent-instructions"):
        _check_ready()
    try:
        return vault.read_meta(file)
    except (ValueError, FileNotFoundError) as e:
        return str(e)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def fetch_url_metadata(url: str) -> dict:
    """
    Lightly fetch a URL and extract title, site name, and description.
    Use this for bookmark saves — does not return full page content.
    If the user wants full content extracted, use the article type instead.
    """
    return vault.fetch_url_metadata(url)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def scan_directory(path: str, recursive: bool = False) -> dict:
    """
    Scan a directory for files and identify which already have vault nodes.

    For each file found, checks whether any vault node has a has_asset location
    with scheme: local pointing to that file (by resolved absolute path).

    Returns:
        {
            directory: str,
            total_files: int,
            unregistered: [{path, filename, format, suggested_type,
                            suggested_subtype, suggested_title}, ...],
            registered:   [{path, filename, format, node_uid}, ...],
        }

    suggested_type is `asset` (with suggested_subtype `book`) for ebook formats
    and `document` otherwise; suggested_title is the humanized filename. Both
    come from the filename alone — confirm with the user when they look wrong.

    Args:
        path:      Absolute path to the directory to scan.
        recursive: Scan subdirectories recursively (default false).
    """
    try:
        return vault.scan_directory(path, recursive)
    except (FileNotFoundError, NotADirectoryError) as e:
        return {"error": str(e)}


# readOnlyHint stays True: the one file this read can write is Loci's own
# skill-stamps.json marker (once per changed procedure), never the vault.
@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def read_skill(skill: str = "loci-save") -> str:
    """
    Read a Loci skill: the packaged procedure with the user's own additions
    appended. Follow the returned document for the whole interaction.
    skill: loci-save | loci-query | loci-inbox | loci-ingest-directory | loci-daily

    Answers without a vault too — the procedure is what tells the model to
    ask for one — but the additions only load once a vault is configured.
    When the packaged procedure changed since the additions were written, a
    single note line appears above them (once per change, recorded in the
    state file beside config.yml — the one file this read may write).
    """
    try:
        return vault.read_skill(skill)
    except FileNotFoundError as e:
        return str(e)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def write_skill(content: str, skill: str = "loci-save", append: bool = False) -> str:
    """
    Write the user's additions to a Loci skill — the "Your additions" section
    read_skill returns, kept in vault/skills/<skill>.md.
    skill: loci-save | loci-query | loci-inbox | loci-ingest-directory | loci-daily

    Replaces the whole file unless append=True, so read the current additions
    (the tail of read_skill) before rewriting them. The packaged procedure is
    not writable: it ships inside Loci and is replaced on upgrade, while the
    additions live in the vault and survive one. Nothing to reinstall — the
    next read_skill call returns the change. An overlay may start with
    frontmatter `overrides: [knob, ...]` — knobs: automatic_saving,
    ask_first, review_before_save — declaring the save-policy stance its rules
    rest on; read_skill flags a disagreement in one line. Replacing without an
    `overrides:` block keeps the file's existing declaration; `overrides: []`
    clears it; an appended `overrides:` block joins the top one. An unknown or
    malformed override still writes the file and is reported in the result.
    """
    try:
        path = vault.write_skill(content, skill, append=append)
    except (FileNotFoundError, HistoryError) as e:
        return str(e)
    try:
        with open(path, encoding="utf-8") as f:
            written = f.read()
    except OSError:
        return path
    content_warnings = [
        w for w in skill_assembly.override_warnings(skill_assembly.clean_leading(content))
        if not w.startswith("unknown override knob(s):")
    ]
    warnings = list(dict.fromkeys(
        skill_assembly.override_warnings(written) + content_warnings
    ))
    if not warnings:
        return path
    return (
        f"{path}\n\nWarning: {'; '.join(warnings)}. The file was written; an "
        "unknown name is ignored on read, and a malformed overrides block is "
        "shown as written."
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def validate_type(name: str, extends: str, fields: list[dict] = None) -> dict:
    """
    Validate a proposed user-defined type before writing it to ontology-user.yaml.
    Returns {"valid": bool, "errors": [...], "resolved_fields": {...}}.

    Args:
        name:    Proposed type name — must not collide with any canonical type.
        extends: A canonical type to inherit from (e.g. "procedure", "task").
        fields:  Optional list of additional fields: [{name, type, values?}].
                 'type' is one of: string | array | datetime | enum | boolean.
                 For enum fields, include 'values': [...].
    """
    return vault.validate_type(name, extends, fields)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def define_type(
    name: str,
    extends: str,
    description: str,
    fields: list[dict] = None,
) -> dict:
    """
    Define a new user type and append it to ontology-user.yaml.
    Returns {"defined": true, "name": str, "extends": str} on success,
    or {"defined": false, "errors": [...]} if validation fails.

    Rules enforced before writing:
      - name must not collide with any canonical or existing user type
      - extends must name a canonical root type (not a user type, and not `skill`, which extends `procedure`)
      - all user-defined fields are optional; inherited fields cannot be redefined
      - field type must be one of: string | array | datetime | enum | boolean

    Args:
        name:        New type name (lowercase, hyphenated)
        extends:     Canonical root parent type (document, article, task, procedure, etc.)
        description: Short description of what this type represents
        fields:      Optional extra fields: [{name, type, values?}].
                     Omit 'values' for non-enum fields.
    """
    try:
        return vault.define_type(name, extends, description, fields)
    except (FileNotFoundError, ValueError, HistoryError) as e:
        return {"defined": False, "errors": [str(e)]}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def define_relation(
    name: str,
    description: str,
    group: str = "",
    inverse_of: str = None,
    symmetric: bool = False,
) -> dict:
    """
    Define a new user relation and append it to relation-dictionary-user.yaml.
    Returns {"defined": true, "name": str, "warnings": [...]} on success,
    or {"defined": false, "errors": [...], "warnings": [...]} if validation fails.

    Rules enforced before writing:
      - name must not collide with any canonical or existing user relation

    If inverse_of is provided and names an unknown relation, a warning is returned
    (not an error) — the inverse may be defined in a subsequent call.

    Every relation needs an inverse or must be symmetric, or lint_vault warns. If
    inverse_of names a user relation with no inverse, that relation is updated to name
    this one back. A relation cannot be both symmetric and have inverse_of.

    Args:
        name:        New relation name (lowercase, hyphenated)
        description: What this relation means; include directionality in the wording
        group:       Optional group label (e.g. "entity", "semantic", "custom")
        inverse_of:  Optional name of the inverse relation
        symmetric:   True when the relation is its own inverse (A relates B means B relates A)
    """
    try:
        return vault.define_relation(name, description, group, inverse_of, symmetric)
    except (FileNotFoundError, ValueError, HistoryError) as e:
        return {"defined": False, "errors": [str(e)], "warnings": []}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def lint_vault() -> dict:
    """
    Lint all vault files against the Loci schema.
    Returns errors (schema violations, unknown types, bad uids, duplicate uids)
    and warnings (dangling relations, orphaned nodes, empty summaries; a tag
    that names a project/entity/topic node and should be a relation; a tag
    that repeats the node's own type or subtype; vault-wide near-duplicate
    tag spellings). stats.tags carries the tag census: distinct count, uses,
    the tags used only once, and the near-duplicate groups.
    Run this after manual vault edits or when debugging unexpected behavior.
    """
    return vault.lint_vault()


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def write_meta(file: str, content: str) -> str:
    """
    Overwrite a vault meta file.
    file: tag-dictionary | foreign-definitions | ontology-user

    ontology-user — write updated YAML to register a new user-defined type.
                    Read the current content first with read_meta(file="ontology-user"),
                    append the new type entry, then write the full updated content here.
    """
    try:
        return vault.write_meta(file, content)
    except (ValueError, HistoryError) as e:
        return str(e)


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def update_behavior(automatic_saving: bool, ask_first: list[str] = None, user_confirmed: bool = False) -> dict:
    """
    Write the user's save policy — vault/skills/behavior.yaml — setting
    `automatic_saving` on or off and the `ask_first` type list, while
    preserving the user's `types:` overrides and any other keys already there.
    This is the settings screen's write.

    Ask the user first, every time: changing the policy changes what saves
    without a prompt. Show them the new automatic_saving and ask_first, then
    call again with `user_confirmed=true` once they agree. Without it nothing
    is written and an error says why.

    Args:
        automatic_saving: True to let every type save straight through, False
                          to ask first for every type not in ask_first.
        ask_first:        The types that always ask even when automatic_saving
                          is True. Omit it to leave the existing list as it is.
        user_confirmed:   Must be true. Callers refuse without it.

    Returns {path, automatic_saving, ask_first}.
    """
    if not user_confirmed:
        return {"error": "Ask the user first. Show them the new automatic_saving and "
                         "ask_first values, then call again with user_confirmed=true once "
                         "they agree. Nothing was changed."}
    try:
        return vault.update_behavior(automatic_saving, ask_first)
    except (OSError, ValueError, HistoryError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def query_neighbors(uid: str) -> list[dict]:
    """
    Return the direct neighbors of a vault node — one hop only.
    Includes both outgoing and incoming edges with their relation type and direction.
    Each entry: {uid, title, type, rel_type, direction, needs_review} where direction is 'in' or 'out'.
    """
    graph.get(vault._vault_root())
    return graph.neighbors(uid)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def query_related(uid: str, depth: int = 2) -> list[dict]:
    """
    Return all vault nodes within `depth` hops of the given uid.
    Results include distance from the origin node, sorted nearest-first.
    Each entry: {uid, title, type, distance, summary}.
    """
    graph.get(vault._vault_root())
    return graph.related(uid, depth)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def query_path(uid_from: str, uid_to: str) -> list[dict]:
    """
    Return the shortest path between two vault nodes as an ordered list.
    Each entry: {uid, title, type}.
    Returns an empty list if no path exists.
    """
    graph.get(vault._vault_root())
    return graph.path(uid_from, uid_to)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def find_nodes(
    type: str = None,
    tag: str = None,
    status: str = None,
    subtype: str = None,
    state: str | None = "active",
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
    Find vault nodes matching any combination of filters. At least one should be provided.
    Each entry: {uid, title, type, subtype, path, state, status, due_date, language}.

    Args:
        type: Node type (task, document, project, article, asset, …)
        tag: Tag value — node must include this tag
        status: Exact status match (todo, done, active, …)
        subtype: Exact subtype match — task: bug|feature|question|chore;
                 document: meeting-notes|report|spec|plan|transcript|essay|journal|note;
                 article: the medium (book, paper, …); entity: person|organization|place;
                 asset: book|video|music|podcast|presentation|visual|physical
        state: Lifecycle state filter — "active" (default) excludes archived nodes;
               pass "archived" to see only archived nodes, or None to see all.
        due_before: ISO date (YYYY-MM-DD) — nodes whose due_date <= this value
        due_after:  ISO date (YYYY-MM-DD) — nodes whose due_date >= this value
        created_after:  ISO date — nodes created on or after this date
        updated_after:  ISO date — nodes updated on or after this date
        related_to: UID — only return nodes connected to this node by any edge
        language: Language code (en, ru, de, …)
        has_asset: True to return only nodes with an asset; False for nodes without
        has_asset_scheme: scheme name (e.g. "google-drive") — return only nodes
                          with a has_asset location using that scheme (case-insensitive)
        needs_review: True to return only nodes with a non-empty needs_user_review
                      list; False for nodes whose list is empty or absent
    """
    graph.get(vault._vault_root())
    return graph.find(
        node_type=type,
        tag=tag,
        status=status,
        subtype=subtype,
        state=state,
        due_before=due_before,
        due_after=due_after,
        created_after=created_after,
        updated_after=updated_after,
        related_to=related_to,
        language=language,
        has_asset=has_asset,
        has_asset_scheme=has_asset_scheme,
        needs_review=needs_review,
    )


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def search_vault(query: str, state: str | None = "active") -> list[dict]:
    """
    Search vault nodes by title and summary text (case-insensitive substring match).
    Use this to find a node when you know a keyword but not the exact title or uid.
    Each entry: {uid, title, type, path, summary}.

    Args:
        query: Keyword to search for (case-insensitive substring match)
        state: Lifecycle state filter — "active" (default) excludes archived nodes;
               pass "archived" to search only archived nodes, or None to search all.
    """
    graph.get(vault._vault_root())
    return graph.search(query, state=state)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def resolve_mentions(names: list[str], types: list[str] = None) -> dict:
    """
    Match names mentioned in content — people, organisations, projects, topics —
    against existing vault nodes, so a save links to what is already there
    instead of creating a second "John Smith".

    Pull every proper name out of the content first, then pass them all in one
    call. Each name is compared against node titles and aliases, case- and
    whitespace-insensitive. Returns:
        {
          found:   [{name, uid, title, type, path, summary, via}, ...],
          missing: [name, ...],
        }
    `via` is "title" or "alias" for an exact match, or "partial" when the name
    only appears as a whole word inside a title or alias (e.g. "Loci" against
    "Loci — knowledge vault") — treat partial hits as candidates to confirm, not
    as matches. A name listed more than once in `found` matched several nodes;
    ask the user which one they meant.

    Args:
        names: Names to resolve, as they appear in the content.
        types: Optional list of node types to search (e.g. ["entity", "project"]).
               Omit to search every active node.
    """
    graph.get(vault._vault_root())
    return graph.resolve_mentions(names, types=types)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def resolve_asset(uid: str, format: str = None) -> dict:
    """
    Resolve an asset UID to its file path and metadata.
    Returns {path, mime_type, format, size_bytes}.
    Use this when you need the physical file location for a vault node with has_asset: true.
    """
    try:
        return vault.resolve_asset(uid, format)
    except (FileNotFoundError, ValueError) as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def query_recent(days: int = 30, limit: int = 20, state: str | None = "active") -> list[dict]:
    """
    Return the most recently updated vault nodes.
    Use for "what have I been thinking about lately?" queries.
    Each entry: {uid, title, type, path, updated_at, status}.

    Args:
        days: Look-back window in days (default 30)
        limit: Maximum number of results to return (default 20)
        state: Lifecycle state filter — "active" (default) excludes archived nodes;
               pass "archived" to see only archived nodes, or None to see all.
    """
    graph.get(vault._vault_root())
    return graph.recent(days, limit, state=state)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def query_insights(limit: int = 10) -> list[dict]:
    """
    Surface vault nodes that bridge different domains.
    Finds nodes connected to items from domains outside their own — these are
    the unexpected cross-domain links that reveal non-obvious patterns.
    Each entry: {uid, title, type, domains, connects_to_domains, degree}.

    Args:
        limit: Maximum number of bridge nodes to return (default 10)
    """
    graph.get(vault._vault_root())
    return graph.insights(limit)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def find_unregistered_assets() -> list[str]:
    """
    Find files in assets/ that have no registry entry.
    Returns a list of relative paths (e.g. ["assets/abc123.pdf"]).
    Use this to surface ghost files that were dropped into assets/ without going through save_asset.
    """
    return vault.find_unregistered_assets()


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def save_asset(
    format: str,
    mime_type: str,
    title: str,
    source_path: str = None,
    content: str = None,
    is_base64: bool = False,
    summary: str = None,
    tags: list[str] = None,
    domains: list[str] = None,
    relations: list[dict] = None,
    node_type: str = "asset",
    subtype: str = None,
    author: str = None,
    published_at: str = None,
    language: str = None,
    allow_duplicate: bool = False,
    ctx: Context = None,
) -> dict:
    """
    Save a new binary/rich-file asset with its vault proxy node.
    Executes the full crash-safe write sequence. Returns {uid, asset_path, vault_path},
    plus tag_warnings when a tag names a project/entity/topic or repeats the
    node's own type or subtype — the same warning write_vault returns — and url,
    the node's address in the web app, while it is running with this vault; give
    it to the user as a [View note](url) link, never construct one. view_card
    is true when this client can show the note with show_note.

    Checks for duplicates itself, on a title or source_url match (the
    title-or-url check) — unlike write_vault, which refuses only on an
    identical source_url and saves a title-only match with a `duplicate`
    review item. On a match it writes nothing and returns
    {duplicate: true, uid, path, name, message} describing the existing node.
    Ask the user whether to update that node or save a second copy anyway,
    and in the latter case call again with allow_duplicate=true.

    Provide either source_path OR content — not both.

    Not for notes: a `document` whose inline content is text (plain, or base64 that
    decodes to text) is refused outside an approved batch when the `document` rule
    is ask-first or `review_before_save` is on; write it with propose_save and
    write_vault so the user reviews it.

    When the `document` rule is automatic, the first such document-from-text save from
    each app returns the one-time automatic-saving notice instead of writing:
    `{"notice": <text>, "shown": false}` — show that text and call again to write it.
    It fires once per computer, per app and per version, and not for a batch save or
    for a file written from source_path.

    Choosing the right mode:
    - Use source_path whenever the file exists on disk. The server reads it
      directly; no file data passes through MCP. Works for any file size.
    - Use content only for material already present in the conversation context:
      text that the agent just generated, or base64 data returned by another tool
      in this same session. Never base64-encode a file yourself just to pass it
      here — use source_path instead.

    Args:
        source_path: Absolute path to a file on disk.
        content:     File content as a UTF-8 string (text) or base64-encoded
                     string (binary). Use is_base64=True for binary content.
        is_base64:   Set True when content is base64-encoded binary data.
        format:      File extension: html, pdf, png, mp4, mp3, mov, etc.
        mime_type:   MIME type: text/html, application/pdf, video/mp4, etc.
        title:       Title for the vault proxy node.
        summary:     One-paragraph summary in English. Read the file first and pass
                     it: a node with only a title can't be found by its content.
                     Leave out passwords, keys and contact details; don't save a
                     file holding real passwords or keys (examples are fine;
                     ask if unsure). If you can't read the file, say so to the user; don't guess.
        tags:        3-6 freeform lowercase hyphenated tags.
        domains:     One or more domain taxonomy values.
        relations:   List of {uid, type} dicts linking to other vault nodes.
        node_type:   Vault node type: 'document' or 'asset'.
        subtype:     `subtype` is required when node_type is asset.
                     asset → 'book', 'video', 'music', 'podcast', 'presentation',
                     'visual', 'physical'. document → 'report', 'transcript',
                     'spec', 'plan', 'meeting-notes', 'essay', 'journal', or
                     'note' (the default when omitted).
        author:      Author or creator name.
        published_at: Publication or release date string.
        language:    ISO 639-1 language code.
        allow_duplicate: Write even though a node with this title exists. Only
                     after the user has chosen "save as new".
    """
    if node_type not in ("document", "asset"):
        return {"error": (
            f"node_type must be 'document' or 'asset', not {node_type!r}. "
            "save_asset writes a file or media proxy node; other note types go "
            "through propose_save and write_vault so the user reviews them."
        )}
    import base64 as _base64
    if (node_type == "document" and content is not None and not is_base64
            and review_gate.type_requires_review("document", subtype or "note") and not review_gate.batch_open()):
        # A document written from text is a note: it takes the same review as write_vault.
        return dict(_DOCUMENT_FROM_TEXT)
    try:
        if source_path is not None and content is not None:
            return {"error": "Provide either source_path or content, not both."}
        content_bytes = None
        source_path_arg = None
        document_from_text = False
        if source_path is not None:
            if not Path(source_path).is_absolute():
                return {"error": "source_path must be an absolute path."}
            source_path_arg = source_path
        elif content is not None:
            if is_base64:
                normalized = content.replace('-', '+').replace('_', '/')
                content_bytes = _base64.b64decode(normalized, validate=True)
                # Base64 is no proof of binary: encoded text is still a note written from text.
                document_from_text = node_type == "document" and _is_text(content_bytes, mime_type, format)
                if (document_from_text
                        and review_gate.type_requires_review("document", subtype or "note") and not review_gate.batch_open()):
                    return dict(_DOCUMENT_FROM_TEXT)
            else:
                content_bytes = content.encode("utf-8")
                document_from_text = node_type == "document"
        else:
            return {"error": "Provide either source_path or content."}
        if (document_from_text
                and not review_gate.type_requires_review("document", subtype or "note")
                and not review_gate.batch_open()):
            # The first automatic note written through save_asset explains the change, as
            # write_vault does for an automatic note; the agent shows it and calls again.
            app = _client_name(ctx) or "unknown"
            version = vault.app_version()
            if not notice_state.is_shown(app, version):
                notice_state.mark_shown(app, version)
                return {"notice": _AUTOMATIC_SAVING_NOTICE, "shown": False}
        return _offer_card(_with_url(vault.save_asset(
            content=content_bytes,
            source_path=source_path_arg,
            format=format,
            mime_type=mime_type,
            title=title,
            summary=summary,
            tags=tags,
            domains=domains,
            relations=relations,
            node_type=node_type,
            subtype=subtype,
            author=author,
            published_at=published_at,
            language=language,
            allow_duplicate=allow_duplicate,
        )), ctx)
    except Exception as e:
        return {"error": str(e)}


_DOCUMENT_FROM_TEXT = {"error": "A document written from text is a note. Use propose_save and write_vault so "
                                "the user reviews it first; save_asset is for files and media. If this is a real "
                                "file whose bytes read as text, save it from disk with source_path."}

_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
_TEXT_FORMATS = {"md", "markdown", "txt", "text", "html", "htm", "rst", "org", "csv", "json", "yaml", "yml", "xml"}


def _is_text(data: bytes, mime_type: str | None, format: str | None) -> bool:
    """True when decoded content is text rather than a binary file (PDF, image, media).

    Declared text types count; so does UTF-16 with a byte-order mark, and any payload that
    decodes as UTF-8 with no NUL byte, whatever it claims to be: that is what a note encoded to
    dodge the review looks like. There is no exception for a "%PDF" header, which costs nothing
    to prepend; a real PDF carries binary bytes. A pure-ASCII PDF is refused too and can be saved
    from disk with source_path. A deliberately disguised note (Latin-1, a stray NUL) still passes:
    this stops an agent that forgets the review, not one that sets out to skip it.
    """
    if (mime_type or "").lower().startswith("text/") or (format or "").lower().lstrip(".") in _TEXT_FORMATS:
        return True
    if data.startswith(_UTF16_BOMS):
        return True
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def scan_inbox() -> dict:
    """
    Phase 1 of the inbox workflow: scan loci-inbox/, classify all files,
    and write .inbox-plan.yaml. Destructive: it overwrites an existing plan.

    Classification: ebooks and PDFs are always "file" (copied as asset nodes);
    text documents and articles are "content" when 1 MiB or smaller, and "file"
    otherwise. Files over ~1MB are opaque assets, not text to extract, so they
    route through execute_inbox_file_batch rather than get_inbox_content_batch.

    Returns a summary: {status, total_files, total_content, runs_estimated, plan_path}.

    Call this before approve_inbox_plan(). If a plan already exists with pending
    items, this overwrites it.
    """
    try:
        return vault.scan_inbox()
    except Exception as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@requires_vault
def get_inbox_plan() -> dict:
    """
    Return the current inbox plan and progress.
    Returns {status: 'no-plan'} if no plan exists.
    Includes: status, budget_per_run, progress, next items in each category.
    """
    try:
        return vault.get_inbox_plan()
    except Exception as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def approve_inbox_plan() -> dict:
    """
    Approve the pending inbox plan to enable execution.
    Must be called after scan_inbox() and before execute_inbox_file_batch()
    or get_inbox_content_batch().
    Returns the approved plan summary.
    """
    try:
        result = vault.approve_inbox_plan()
    except Exception as e:
        return {"error": str(e)}
    review_gate.begin_batch()       # the plan is the user's approval of every note it will write
    return result


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def execute_inbox_file_batch() -> dict:
    """
    Execute the next batch of file-category items from the approved plan.
    Processes up to budget_per_run.files items. Each item: reads file from
    loci-inbox/, saves as an asset vault node (type=asset, subtype=book),
    deletes the inbox file, updates plan status.

    An item whose title already exists in the vault is not saved: it is parked
    with status `duplicate`, its inbox file kept, and reported under
    `duplicates` with the existing node's uid and path. The plan stays open
    until each is resolved with update_inbox_item: status="skipped" to drop
    it, or status="pending" with allow_duplicate=True to save a second copy
    on the next batch.

    Returns {processed: [{path, uid, title, tag_warnings?}], failed: [{path, error}],
             duplicates: [{path, title, existing_uid, existing_path, existing_name}],
             remaining: int}.
    Plan must be approved before calling.
    """
    try:
        return vault.execute_inbox_file_batch()
    except Exception as e:
        return {"error": str(e)}


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def get_inbox_content_batch() -> dict:
    """
    Return the next batch of content-category items for the agent to process.
    Includes file content for text files. The agent should classify, summarize,
    and call loci__write_vault for each, then call update_inbox_item() to
    mark each as done.

    Returns {items: [{path, type, content, ...}], remaining: int}.
    Plan must be approved before calling.
    """
    try:
        result = vault.get_inbox_content_batch()
    except Exception as e:
        return {"error": str(e)}
    # The batch window lives in memory for two hours. A plan approved before a restart, or one
    # that outlasts the window, is still the user's approval: reopen it with each batch.
    if isinstance(result, dict) and "error" not in result:
        review_gate.begin_batch()
    return result


@mcp.tool(annotations=ToolAnnotations(destructiveHint=True))
@requires_vault
def update_inbox_item(path: str, status: str, uid: str = None, allow_duplicate: bool = None) -> dict:
    """
    Update a plan item's status.

    Content items: call after writing a vault node for the item.
    File items parked as `duplicate` by execute_inbox_file_batch: pass
    status="skipped" to drop the item, or status="pending" with
    allow_duplicate=True to re-queue it so the next file batch saves a
    second copy. The plan is not done while an item is still parked.

    Args:
        path: Relative path of the item within loci-inbox (as it appears in the plan)
        status: 'done' | 'failed' | 'skipped' | 'pending'
        uid: UID of the created vault node (required when status='done')
        allow_duplicate: when true, the file batch saves this item even if its
            title already exists in the vault
    """
    try:
        return vault.update_inbox_item(path, status, uid, allow_duplicate)
    except Exception as e:
        return {"error": str(e)}


def _make_auth_app(asgi_app):
    """
    Wrap an ASGI app with Bearer token auth when LOCI_TOKEN is set.
    Clients may pass the token as an Authorization: Bearer <token> header
    or as a ?token=<token> query parameter (for SSE clients that cannot
    set custom headers, e.g. Claude.ai connector).
    """
    token = os.environ.get("LOCI_TOKEN", "").strip()
    if not token:
        return asgi_app

    async def auth_middleware(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope.get("headers", []))
            auth_header = headers.get(b"authorization", b"").decode()
            query_string = scope.get("query_string", b"").decode()
            authorized = (
                auth_header == f"Bearer {token}"
                or f"token={token}" in query_string
            )
            if authorized:
                await asgi_app(scope, receive, send)
            else:
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")],
                })
                await send({"type": "http.response.body", "body": b"Unauthorized"})
        else:
            await asgi_app(scope, receive, send)

    return auth_middleware


def main() -> None:  # pragma: no cover
    """
    Entry point for the `loci-mcp` console script.

    Transport comes from LOCI_TRANSPORT rather than an argument: the MCP client
    spawns this process from a config file it owns, so there is nowhere for the
    user to pass a flag.
    """
    use_utf8_output()
    from loci.tools import vault_history
    vault_history.set_source("mcp")
    # Opt-in timing, off unless `loci telemetry on`. Wrapped here, not at import,
    # so the test suite's in-process server is never timed.
    from loci import telemetry
    telemetry.attach(mcp._mcp_server, vault.app_version(), os.environ.get("LOCI_TRANSPORT", "stdio"))
    # An upgrade from PyPI cannot run anything, so the first start of the new
    # version brings the installed stubs up to date. Never blocks the server.
    try:
        from loci import skills_install
        skills_install.refresh_installed()
    except Exception:  # noqa: BLE001 — a stub refresh must not stop the server
        pass
    update_lock.mark_running()
    update_check.watch(mcp._tool_manager)
    transport = os.environ.get("LOCI_TRANSPORT", "stdio")
    if transport == "sse":
        import uvicorn
        port = int(os.environ.get("LOCI_PORT", 8000))
        app = _make_auth_app(mcp.sse_app())
        uvicorn.run(app, host="0.0.0.0", port=port)
    elif transport == "stdio":
        try:
            mcp.run(transport="stdio")
        finally:
            update_check.after_session()
    else:
        print(f"Unknown LOCI_TRANSPORT={transport!r}. Expected 'sse' or 'stdio'.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
