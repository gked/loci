"""
Links to a node in the web app, for a chat to offer the user.

The web app is a separate process (`loci`) that may not be running, and may be
serving another vault. A link is only given when the server on this computer
answers, has a UI to show, and serves the same vault as the caller: a dead link,
or one that opens someone's other vault, is worse than none.

Only 127.0.0.1 is asked, on LOCI_UI_PORT (default 8765). The cost: a server
started with `loci --port` and no matching LOCI_UI_PORT for the agent gets no
links. On Windows a refused loopback connect is retried by the system, so with
no server running each save may wait the full timeout (not measured there).
"""
from __future__ import annotations

import http.client
import json
import os
import threading
from pathlib import Path
from urllib.parse import quote

_TIMEOUT = 0.5  # per socket operation
_DEADLINE = 1.0  # for the whole probe: a server that drips bytes resets _TIMEOUT
_MAX_BYTES = 65536


def _port() -> int:
    return int(os.environ.get("LOCI_UI_PORT") or 8765)


def _ui_info(port: int) -> dict:
    # http.client, not urllib: it never routes a loopback request through a proxy.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_TIMEOUT)
    try:
        conn.request("GET", "/api/ui-info")
        response = conn.getresponse()
        return json.loads(response.read(_MAX_BYTES)) if response.status == 200 else {}
    finally:
        conn.close()


def _probe(port: int) -> dict:
    """`_ui_info` under a deadline. A probe that overruns is left to its thread."""
    found: dict = {}

    def run():
        try:
            found["info"] = _ui_info(port)
        except Exception:  # not a Loci server, or nothing at all
            pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(_DEADLINE)
    return found.get("info", {})


def node_url(uid: str, vault_root: Path) -> str | None:
    """The web app's address for `uid`, or None if there is no server to open it."""
    try:
        port = _port()
        info = _probe(port)
        if not info.get("ui") or not os.path.samefile(info["vault_root"], vault_root):
            return None
    except Exception:  # a link is a convenience: it must never fail a save
        return None
    return f"http://127.0.0.1:{port}/#/node/{quote(uid, safe='')}"
