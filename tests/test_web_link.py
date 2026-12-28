"""Links to a note in the web app: given only when a server can really open it."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from loci import mcp_server, review_gate, web_link

_REAL_PROBE = web_link._ui_info


@pytest.fixture
def server(monkeypatch):
    """A loopback server standing in for `loci`; `reply` sets what it answers."""
    reply = {"status": 200, "body": {}, "path": None}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            reply["path"] = self.path
            self.send_response(reply["status"])
            self.end_headers()
            self.wfile.write(json.dumps(reply["body"]).encode())

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    reply["port"] = httpd.server_address[1]
    monkeypatch.setattr(web_link, "_ui_info", _REAL_PROBE)
    monkeypatch.setenv("LOCI_UI_PORT", str(reply["port"]))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    yield reply
    httpd.shutdown()
    httpd.server_close()


def test_link_when_server_has_ui_and_same_vault(server, tmp_path):
    server["body"] = {"vault_root": str(tmp_path), "ui": True}
    assert web_link.node_url("abc 1", tmp_path) == f"http://127.0.0.1:{server['port']}/#/node/abc%201"
    assert server["path"] == "/api/ui-info"


@pytest.mark.parametrize("body", [
    {"ui": True},
    {"vault_root": "{other}", "ui": True},
    {"vault_root": "{same}", "ui": False},
    ["not", "an", "object"],
])
def test_no_link_otherwise(server, tmp_path, body):
    other = tmp_path / "other"
    other.mkdir()
    if isinstance(body, dict) and "vault_root" in body:
        body = {**body, "vault_root": body["vault_root"].format(other=other, same=tmp_path)}
    server["body"] = body
    assert web_link.node_url("abc", tmp_path) is None


def test_no_link_on_error_status(server, tmp_path):
    server["status"] = 500
    server["body"] = {"vault_root": str(tmp_path), "ui": True}
    assert web_link.node_url("abc", tmp_path) is None


def test_no_link_when_nothing_listens(monkeypatch, tmp_path):
    monkeypatch.setattr(web_link, "_ui_info", _REAL_PROBE)
    monkeypatch.setenv("LOCI_UI_PORT", "1")
    assert web_link.node_url("abc", tmp_path) is None


def test_ui_info_reports_vault_and_bundle(tmp_vault, tmp_path, monkeypatch):
    from loci import http_server

    monkeypatch.setattr(http_server, "_VAULT_ROOT", None)   # another test's server may have set it
    bundle = tmp_path / "static"
    bundle.mkdir()
    monkeypatch.setenv(http_server.STATIC_DIR_ENV, str(bundle))
    client = TestClient(http_server.app, base_url="http://127.0.0.1")
    assert client.get("/api/ui-info").json() == {"vault_root": str(tmp_vault), "ui": False}
    (bundle / "index.html").write_text("<head></head>", encoding="utf-8")
    assert client.get("/api/ui-info").json()["ui"] is True


def _save(title="Linked note"):
    result = mcp_server.write_vault(
        type="document", title=title, body="b",
        extra_fields={"status": "draft", "subtype": "note"},
    )
    assert "uid" in result, result
    return result


def test_write_vault_returns_the_link(tmp_vault, monkeypatch):
    monkeypatch.setattr(web_link, "_ui_info", lambda port: {"vault_root": str(tmp_vault), "ui": True})
    result = _save()
    assert result["url"].endswith(f"/#/node/{result['uid']}")


def test_write_vault_omits_the_link_without_a_server(tmp_vault):
    assert "url" not in _save()


def test_write_vault_omits_the_link_in_a_batch(tmp_vault, monkeypatch):
    monkeypatch.setattr(web_link, "_ui_info", lambda port: {"vault_root": str(tmp_vault), "ui": True})
    monkeypatch.setattr(review_gate, "batch_open", lambda: True)
    assert "url" not in _save()
