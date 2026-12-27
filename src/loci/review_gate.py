"""
Review before save, enforced by the server instead of asked of the model.

A rule in a skill is advice: a model that never loads the skill never sees it
(Claude Desktop saved straight through `write_vault` and the review card never
appeared). So `write_vault` itself refuses a save that did not come through
`propose_save` — unless the note's type is automatic under `behavior.yaml`. The
refusal says what to do, so a model that skipped the step is steered back to it
instead of being blocked for good.

The decision is made per type by `behavior_rules.save_is_automatic()`: an
automatic type saves straight through; any other type (ask-first) needs a
token, except that a note already carrying a `node` review item in
`needs_user_review` is its own review and is let through. The one global
override, `review_before_save` / `LOCI_REVIEW_BEFORE_SAVE`, forces review for
*every* type when it is explicitly on; it defaults to unset, and is how a user
turns automatic saving off across the board.

How a save proves it was reviewed, by `review_token`:

- **card** token: issued to the review card only. It travels in the tool result's
  `_meta`, which a host shows to the view and does not put in front of the model, so
  in a client that renders the card the model has no token and only the card can
  save. The content is not bound: the user may have edited the draft on the card,
  and that is theirs to do.
- **chat** token: for a client that cannot show the card. The model gets it in the
  result and passes it back. It is bound to the draft it was issued for, so a note
  that differs from the one proposed is refused. The server cannot see whether the
  user said yes in chat; what it guarantees is that the preview step happened and
  that the note saved is the note previewed.

Tokens live in memory, are single use (spent when a node is written, not when a
duplicate is refused, so "save anyway" still works) and expire. A server restart
drops them, which just means proposing again.

`begin_batch` opens a time-limited window for the skills that write many notes
after the user approved a whole plan (inbox, directory import). That is a door a
model can open on purpose, no more; it exists so batches are not blocked.

Setting: `review_before_save` in config.yml or LOCI_REVIEW_BEFORE_SAVE, default unset (off).

A second setting, `review_card` (LOCI_REVIEW_CARD), says whether the card may be used
at all: `off` (the default; the card is experimental) sends every client through the chat
review, `auto` shows it to a client that declares MCP Apps support. `off` is also how a
user moves one client whose declaration is wrong (it declares the card and does not show
it) to chat: LOCI_REVIEW_CARD=off in that client's own MCP entry. loci-mcp reads it once at
start-up to decide whether propose_save links the card at all (mcp_server's
apply_review_card_setting), and again on every call.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from collections import OrderedDict

import yaml

from loci.tools import behavior_rules

ENV_VAR = "LOCI_REVIEW_BEFORE_SAVE"
CONFIG_KEY = "review_before_save"
CARD_ENV_VAR = "LOCI_REVIEW_CARD"
CARD_CONFIG_KEY = "review_card"
TOKEN_TTL_SECONDS = 12 * 60 * 60
BATCH_WINDOW_SECONDS = 2 * 60 * 60
MAX_TOKENS = 1024           # oldest dropped first; a card re-checking its draft reuses its token

_TRUE = {"1", "true", "on", "yes"}
_FALSE = {"0", "false", "off", "no"}

CARD = "card"
META_KEY = "loci/review_token"      # in a tool result's `_meta`; read by the card, see node_view.html
CHAT = "chat"


class ReviewRequired(ValueError):
    """Raised by write_vault; becomes a tool error whose text tells the model what to do."""


def _parse(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _TRUE:
            return True
        if v in _FALSE:
            return False
    return None


def _config_value(key: str):
    # Read directly, as language.py does: load_config() hides keys when LOCI_VAULT_ROOT is set.
    from loci.tools.vault_init import config_path

    try:
        path = config_path()
        if not path.exists():
            return None
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, ValueError, yaml.YAMLError):     # ValueError: a file that is not UTF-8
        return None
    return data.get(key) if isinstance(data, dict) else None


def _from_config_file() -> bool | None:
    return _parse(_config_value(CONFIG_KEY))


def review_required() -> bool:
    """Env var, then config.yml, then off. Only an explicitly true value forces review
    for every type; an unreadable or absent value means "not forced", and the per-type
    rule in behavior.yaml decides."""
    for source in (_parse(os.environ.get(ENV_VAR)), _from_config_file()):
        if source is not None:
            return source
    return False


def type_requires_review(type, subtype=None) -> bool:
    """True when a save of `type`/`subtype` needs a review token: the global force is on,
    or the per-type/subtype rule in behavior.yaml is ask-first."""
    return review_required() or not behavior_rules.save_is_automatic(type, subtype)


_CARD_ON = {"auto", "on", "true", "yes", "1"}


def card_allowed() -> bool:
    """True when `review_card` is `auto` (or `on`, `true`, `yes`, `1`). The env var decides if
    it is set to anything but blank, else config.yml, else off: the card is experimental.
    Any other value (`off`, a typo, a list) is off. Off only ever moves a client to the chat
    review, which still needs a token, so no value can open a door."""
    for raw in (os.environ.get(CARD_ENV_VAR), _config_value(CARD_CONFIG_KEY)):
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        if isinstance(raw, bool):           # YAML reads a bare on/off/true/false/yes/no as a bool
            return raw
        if isinstance(raw, int):
            return raw == 1
        return isinstance(raw, str) and raw.strip().lower() in _CARD_ON
    return False


def _normalize(fields: dict) -> dict:
    """The note as write_vault would store it, so a proposed draft and the arguments it was
    made from hash the same (propose_save reroutes a 'body' inside extra_fields, drops empties)."""
    extra = dict(fields.get("extra_fields") or {})
    body = fields.get("body") or ""
    if "body" in extra:
        misrouted = extra.pop("body")
        body = body or misrouted or ""
    return {
        "type": fields.get("type"),
        "title": fields.get("title"),
        "body": body,
        "tags": list(fields.get("tags") or []),
        "domains": list(fields.get("domains") or []),
        "summary": fields.get("summary") or "",
        "author": fields.get("author") or "self",
        "relations": list(fields.get("relations") or []),
        "references": list(fields.get("references") or []),
        "extra_fields": extra,
    }


def digest(fields: dict) -> str:
    blob = json.dumps(_normalize(fields), sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class _Store:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tokens: "OrderedDict[str, tuple[str, str | None, float]]" = OrderedDict()
        self.batch_until = 0.0
        self.inflight: set[str] = set()     # tokens a save is using right now (check -> release)

    def clear(self) -> None:
        with self.lock:
            self.tokens.clear()
            self.inflight.clear()
            self.batch_until = 0.0


_store = _Store()


def reset() -> None:
    """For tests."""
    _store.clear()


def issue(kind: str, fields: dict | None = None) -> str:
    token = secrets.token_urlsafe(24)
    bound = digest(fields) if kind == CHAT and fields is not None else None
    with _store.lock:
        _store.tokens[token] = (kind, bound, time.monotonic() + TOKEN_TTL_SECONDS)
        while len(_store.tokens) > MAX_TOKENS:
            _store.tokens.popitem(last=False)
    return token


def is_valid_card_token(token) -> bool:
    if not isinstance(token, str):
        return False
    with _store.lock:
        entry = _store.tokens.get(token)
    return bool(entry and entry[0] == CARD and entry[2] > time.monotonic())


def batch_open() -> bool:
    """True while a batch window (begin_batch, an approved inbox plan) is open."""
    with _store.lock:
        return _store.batch_until > time.monotonic()


def begin_batch() -> int:
    with _store.lock:
        _store.batch_until = time.monotonic() + BATCH_WINDOW_SECONDS
    return BATCH_WINDOW_SECONDS


_NEEDS_REVIEW = (
    "Saving needs a review first. Call propose_save with this note and follow its message: "
    "in a client that shows the review card the user saves it there, otherwise show them the "
    "draft, and once they confirm call write_vault again with the draft and the review_token "
    "propose_save returned. If propose_save already answered review: shown, do not propose again: "
    "the user is looking at the card, wait for their message."
)


def check(fields: dict, token) -> None:
    """Raise ReviewRequired unless this save may go ahead.

    The batch window short-circuits first, then the global force
    (review_before_save on) requires a token for every type; otherwise the
    per-type rule decides: an automatic type saves without a token, an
    ask-first type carrying a `node` review item is let through (the full note
    is marked for review while the user is away), and anything else needs a
    token.

    A token that passes is reserved until release(): a second save racing on the same token is
    refused instead of both passing before either spends it."""
    if review_required():
        _require_token(fields, token)
        return
    subtype = (fields.get("extra_fields") or {}).get("subtype")
    if behavior_rules.save_is_automatic(fields.get("type"), subtype):
        return
    if _node_review_requested(fields):
        return
    _require_token(fields, token)


def _node_review_requested(fields: dict) -> bool:
    """True when the note carries a `node` item in needs_user_review: the whole note is
    marked for review, so the save is its own review and may go through."""
    needs = (fields.get("extra_fields") or {}).get("needs_user_review")
    if not isinstance(needs, list):
        return False
    return any(isinstance(i, dict) and i.get("item") == "node" for i in needs)


def _require_token(fields: dict, token) -> None:
    """Refuse the save unless the batch window is open or `token` is a valid, unspent
    review token for `fields`. This is the token path check() used to run inline."""
    with _store.lock:
        if _store.batch_until > time.monotonic():
            return
        entry = _store.tokens.get(token) if isinstance(token, str) else None
        busy = entry is not None and _passes(entry, fields) and token in _store.inflight
        if entry is not None and not busy and _passes(entry, fields):
            _store.inflight.add(token)
            return
    if busy:
        raise ReviewRequired("Another save with that review_token is in progress. Wait for its result.")
    if entry is None:
        raise ReviewRequired(
            _NEEDS_REVIEW if not token else
            "That review_token is not valid or has expired (a restart of the server drops them). "
            "Call propose_save again with this note."
        )
    kind, bound, expires = entry
    if expires <= time.monotonic():
        raise ReviewRequired("That review has expired. Call propose_save again with this note.")
    if kind == CHAT and bound != digest(fields):
        raise ReviewRequired(
            "This note differs from the draft propose_save showed. Save exactly the fields in "
            "`draft`; to change the note, call propose_save again and have the user review it."
        )


def _passes(entry, fields) -> bool:
    kind, bound, expires = entry
    return expires > time.monotonic() and not (kind == CHAT and bound != digest(fields))


def consume(token) -> None:
    """Spend the token once a node was written."""
    if isinstance(token, str):
        with _store.lock:
            _store.tokens.pop(token, None)
            _store.inflight.discard(token)


def release(token) -> None:
    """End check()'s reservation without spending the token (a refused or duplicate save)."""
    if isinstance(token, str):
        with _store.lock:
            _store.inflight.discard(token)
