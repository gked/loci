"""
notice_state.py
Per-computer, per-app, per-version "shown" state for the automatic-saving notice.

When automatic saving turns on, the first automatic save from each app returns a
notice instead of writing. The agent shows the notice and calls again, so the
server has to remember that it already showed it — otherwise every save would be
the "first". The memory lives here, next to `config.yml`, so it is one entry per
computer and does not follow the vault (which may move between machines).

Structure, keyed by app name then version:

    {app_name: {version: true}}

The app name is resolved by the caller from the MCP client (see
`mcp_server._client_name`); the version is `api.app_version()`. Both are plain
strings, which is why the file is JSON rather than YAML: YAML's `safe_load`
coerces a version like `1.0` to a float and the lookup would miss.

Reads and writes are tolerant on purpose. A missing or unreadable file means
"not shown"; a failed write is swallowed and the notice simply shows again on
the next save. The one real cost: there is no lock, so two app processes writing
at once can lose the other's key. The only consequence is the notice showing
once more — never a write being skipped or shown twice to the same app — so a
lock is not worth the platform baggage.
"""

from __future__ import annotations

import json
from pathlib import Path

from loci.tools.vault_init import config_path

FILENAME = "notice-state.json"


def state_path() -> Path:
    """The state file, next to config.yml. Derived per call so the `isolated_config`
    test fixture's LOCI_CONFIG redirect lands here too."""
    return config_path().parent / FILENAME


def _read() -> dict:
    try:
        with open(state_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):   # missing, unreadable, or not JSON
        return {}
    return data if isinstance(data, dict) else {}


def is_shown(app: str, version: str) -> bool:
    """True when the notice was already shown to `app` at `version`."""
    apps = _read().get(app)
    return isinstance(apps, dict) and apps.get(version) is True


def mark_shown(app: str, version: str) -> None:
    """Record that the notice was shown to `app` at `version`. A failed write is
    ignored: the notice will simply be shown again on the next save."""
    data = _read()
    apps = data.get(app)
    if not isinstance(apps, dict):
        apps = {}
        data[app] = apps
    apps[version] = True
    try:
        state_path().parent.mkdir(parents=True, exist_ok=True)
        with open(state_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except (OSError, ValueError):  # pragma: no cover — a full disk or read-only config dir
        pass
