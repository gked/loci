"""
Links to a node in the web app, for a chat to offer the user.

The web app is a separate process (`loci`) that may not be running, and may be
serving another vault. A link is only given when the server on this computer
answers, has a UI to show, and serves the same vault as the caller: a dead link,
or one that opens someone's other vault, is worse than none.

Only 127.0.0.1 is asked, on LOCI_UI_PORT (default 8765). The cost: a server
started with `loci --port` and no matching LOCI_UI_PORT for the agent gets no
links.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
from urllib.parse import quote

_TIMEOUT = 0.5


def _port() -> int:
    return int(os.environ.get("LOCI_UI_PORT") or 8765)


def _ui_info(port: int) -> dict:
    # http.client, not urllib: it never routes a loopback request through a proxy.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_TIMEOUT)
    try:
        conn.request("GET", "/api/ui-info")
        response = conn.getresponse()
        return json.loads(response.read()) if response.status == 200 else {}
    finally:
        conn.close()


def node_url(uid: str, vault_root: Path) -> str | None:
    """The web app's address for `uid`, or None if there is no server to open it."""
    try:
        port = _port()
        info = _ui_info(port)
        if not info.get("ui") or not os.path.samefile(info["vault_root"], vault_root):
            return None
    except Exception:  # a link is a convenience: it must never fail a save
        return None
    return f"http://127.0.0.1:{port}/#/node/{quote(uid, safe='')}"
