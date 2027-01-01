"""
behavior_rules.py
Per-type save policy, read from the user's `vault/skills/behavior.yaml`.

The file is the user's half of a contract with the server: it says which note
types may be saved straight through and which must be reviewed first. It is
seeded once from `references/behavior.yaml` and never overwritten, so the user
owns every byte of it (see vault_init.POLICY_FILES).

This module is deliberately independent of `api` and `review_gate` — it only
imports `vault_init` for the packaged default and for the config lookup, and
`type_registry` for the type inheritance chain (type_registry imports neither),
so `review_gate` can import it without a cycle. Resolution is pure and cheap:
`save_is_automatic` reads the file on every call, matching the "serve live, no
cache" pattern the rest of Loci uses for user-editable files.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from loci.tools.type_registry import get_registry
from loci.tools.vault_init import REFERENCES_DIR, load_config

FILENAME = "behavior.yaml"

_TRUE = {"1", "true", "on", "yes"}


def _read(path: Path) -> dict | None:
    """Parse a YAML policy file, or None when it is missing or malformed."""
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, ValueError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _packaged_default() -> dict:
    data = _read(REFERENCES_DIR / FILENAME)
    return data or {}


def packaged_ask_first() -> list:
    """The packaged default `ask_first` list — what save_is_automatic falls back
    to for a hand-edited non-list value."""
    asked = _packaged_default().get("ask_first")
    return asked if isinstance(asked, list) else []


def _vault_root() -> Path | None:
    """The vault root, the same way api._vault_root() finds it: LOCI_VAULT_ROOT
    wins, else the configured vault_root. None when Loci has no vault yet, which
    is not an error here — the caller just falls back to the packaged default."""
    config = load_config()
    if not config or not config.get("vault_root"):
        return None
    return Path(config["vault_root"]).expanduser()


def load(vault_root=None) -> dict:
    """Return the effective policy dict.

    Reads `<vault_root>/skills/behavior.yaml`; when that file is missing or
    malformed it falls back to the packaged `references/behavior.yaml`. The
    user's file overrides the packaged default per top-level key, so a key the
    user omits keeps its packaged default (`ask_first: [project]` in
    particular).
    """
    packaged = _packaged_default()
    if vault_root is None:
        vault_root = _vault_root()
    if vault_root is None:
        return packaged
    user = _read(Path(vault_root) / "skills" / FILENAME)
    if user is None:
        return packaged
    return {**packaged, **user}


def _as_bool(value) -> bool:
    """A YAML bool, or the truthy strings that might arrive by hand."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in _TRUE
    return bool(value)


def _automatic_override(rule) -> bool | None:
    """The explicit `automatic_saving` of a type or subtype rule, if it has one."""
    if not isinstance(rule, dict) or "automatic_saving" not in rule:
        return None
    return _as_bool(rule["automatic_saving"])


def _inheritance_chain(type) -> list[str]:
    """The inheritance chain from `type` up to its canonical root, concrete type
    first — e.g. `["client-project", "project"]` for a user type extending the
    project root, or `["skill", "procedure"]` for the built-in skill type.

    Falls back to just `[type]` when the registry is unavailable or the type is
    unknown, so the resolver still applies the type's own rule and the global.
    """
    chain = [type]
    try:
        registry = get_registry(_vault_root())
    except Exception:
        return chain
    current = registry.get(type)
    seen = {type}
    while current is not None and current.extends:
        parent = current.extends
        if parent in seen:          # a defensive guard against a broken cycle
            break
        chain.append(parent)
        seen.add(parent)
        current = registry.get(parent)
    return chain


def save_is_automatic(type, subtype=None) -> bool:
    """Resolve whether a save of `type` (and optional `subtype`) may go straight
    through. Custom types inherit their parent's rule: the decision walks the
    inheritance chain from the concrete type upward, most-specific rule first.
    For each chain element (concrete type first, then its parents), in order:

      1. if a subtype is named and that element has a per-subtype override for
         it with an explicit `automatic_saving`, that decides;
      2. else that element's own per-type `automatic_saving`, if any, decides;
      3. else `element in ask_first` -> False;
      4. else continue up the chain, finally the global `automatic_saving`.

    The vault root is resolved here (LOCI_VAULT_ROOT / config.yml), so callers
    only name the note.
    """
    rules = load()

    overrides = rules.get("types") or {}
    ask_first = rules.get("ask_first")
    if not isinstance(ask_first, list):
        # A hand-edited non-list (e.g. `ask_first: 5`) must not make the
        # membership test below raise; treat it as "not overridden" and fall
        # back to the packaged default.
        ask_first = packaged_ask_first()
    chain = _inheritance_chain(type)

    # Walk from the concrete type up through its parents. Each element is
    # consulted in turn for its per-subtype override, its per-type override, and
    # ask_first membership — so a custom type inherits the subtype rules of the
    # type it extends, not only the type and ask_first rules.
    for element in chain:
        type_rule = overrides.get(element) if isinstance(overrides, dict) else None
        if subtype is not None and isinstance(type_rule, dict):
            subtypes = type_rule.get("subtypes") or {}
            if isinstance(subtypes, dict):
                try:
                    sub_rule = subtypes.get(subtype)
                except TypeError:  # unhashable: no subtype rule can match; validation rejects the field
                    sub_rule = None
                sub_override = _automatic_override(sub_rule)
                if sub_override is not None:
                    return sub_override
        type_override = _automatic_override(type_rule)
        if type_override is not None:
            return type_override
        if element in ask_first:
            return False

    return _as_bool(rules.get("automatic_saving", False))
