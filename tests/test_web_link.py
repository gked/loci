"""Links to a note in the web app: given only when a server can really open it."""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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


def test_no_link_for_a_remote_client(tmp_vault, monkeypatch):
    monkeypatch.setattr(web_link, "_ui_info", lambda port: {"vault_root": str(tmp_vault), "ui": True})
    monkeypatch.setenv("LOCI_TRANSPORT", "sse")
    assert "url" not in _save()


def test_write_vault_omits_the_link_without_a_server(tmp_vault):
    assert "url" not in _save()


def test_write_vault_links_during_a_batch_window(tmp_vault, monkeypatch):
    monkeypatch.setattr(web_link, "_ui_info", lambda port: {"vault_root": str(tmp_vault), "ui": True})
    monkeypatch.setattr(review_gate, "batch_open", lambda: True)
    assert "url" in _save()


def _has_server(monkeypatch, vault):
    monkeypatch.setattr(web_link, "_ui_info", lambda port: {"vault_root": str(vault), "ui": True})


def _raw_server(answer):
    """A socket that answers each connection however `answer` likes."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.recv(4096)
                    answer(conn)
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()
    return listener.getsockname()[1], listener.close


@pytest.mark.parametrize("raw", [
    b"HTTP/1.0 200 OK\r\n\r\n<html>",
    b"garbage\r\n\r\n",
    b'HTTP/1.0 200 OK\r\n\r\n{"ui": true, "vault_root": 5.5}',
])
def test_a_stranger_on_the_port_does_not_fail_the_save(tmp_vault, monkeypatch, raw):
    port, close = _raw_server(lambda conn: conn.sendall(raw))
    monkeypatch.setattr(web_link, "_ui_info", _REAL_PROBE)
    monkeypatch.setenv("LOCI_UI_PORT", str(port))
    try:
        assert web_link.node_url("abc", tmp_vault) is None
        assert "url" not in _save()
    finally:
        close()


@pytest.mark.parametrize("drip", [False, True], ids=["silent", "drips"])
def test_the_probe_gives_up(tmp_path, monkeypatch, drip):
    release = threading.Event()

    def hang(conn):
        if drip:
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
            while not release.wait(0.2):
                conn.sendall(b" ")
        release.wait(30)

    port, close = _raw_server(hang)
    monkeypatch.setattr(web_link, "_ui_info", _REAL_PROBE)
    monkeypatch.setenv("LOCI_UI_PORT", str(port))
    result = []
    probe = threading.Thread(target=lambda: result.append(web_link.node_url("abc", tmp_path)), daemon=True)
    try:
        probe.start()
        probe.join(5)
        assert result == [None]
    finally:
        release.set()
        close()


@pytest.mark.parametrize("value", [None, ""])
def test_default_port_matches_the_server(monkeypatch, value):
    from loci import http_server

    monkeypatch.delenv("LOCI_UI_PORT", raising=False)
    assert http_server.build_cli().parse_args([]).port == 8765
    if value is not None:
        monkeypatch.setenv("LOCI_UI_PORT", value)
    assert web_link._port() == 8765


def test_another_spelling_of_the_vault_path_still_links(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(vault, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    _has_server(monkeypatch, alias)
    assert web_link.node_url("abc", vault)


def test_ui_info_reports_the_vault_the_server_serves(tmp_vault, tmp_path, monkeypatch):
    from loci import http_server

    monkeypatch.setattr(http_server, "_VAULT_ROOT", tmp_path)
    client = TestClient(http_server.app, base_url="http://127.0.0.1")
    assert client.get("/api/ui-info").json()["vault_root"] == str(tmp_path)


def test_a_reviewed_save_returns_the_link(tmp_vault, monkeypatch):
    _has_server(monkeypatch, tmp_vault)
    draft = mcp_server.vault.propose_save(
        type="document", title="Reviewed", body="b",
        extra_fields={"status": "draft", "subtype": "note"},
    )["draft"]
    token = review_gate.issue(review_gate.CHAT, draft)
    result = mcp_server.write_vault(**draft, review_token=token)
    assert result["url"].endswith(result["uid"])


def test_a_duplicate_links_the_existing_note(tmp_vault, monkeypatch):
    _has_server(monkeypatch, tmp_vault)
    note = dict(type="document", title="Twice", body="b",
                extra_fields={"status": "draft", "subtype": "note", "source_url": "https://example.com/x"})
    first = mcp_server.write_vault(**note)
    second = mcp_server.write_vault(**note)
    assert second["duplicate"] is True
    assert second["url"].endswith(first["uid"])


@pytest.mark.parametrize("tool", ["write_vault", "patch_vault", "save_asset"])
def test_the_tool_tells_the_model_to_offer_the_link(tool):
    doc = " ".join(getattr(mcp_server, tool).__doc__.split())
    assert "[View note](url)" in doc and "never construct one" in doc


@pytest.mark.parametrize("path, label", [
    ("loci-save/SKILL.md", '"View note"'),
    ("loci-save/SKILL.ru-RU.md", "«Открыть заметку»"),
    ("references/update-workflow.md", '"View note"'),
])
def test_the_skill_text_offers_the_link(path, label):
    text = (Path(web_link.__file__).parent / "skills" / path).read_text(encoding="utf-8")
    assert "`url`" in text and label in text


def test_patch_vault_and_save_asset_return_the_link(tmp_vault, monkeypatch):
    _has_server(monkeypatch, tmp_vault)
    uid = _save()["uid"]
    assert mcp_server.patch_vault(uid, {"tags": ["x-y"]})["url"].endswith(uid)
    assert "url" not in mcp_server.patch_vault("ffffffff", {"tags": []})
    asset = mcp_server.save_asset(format="bin", mime_type="application/octet-stream", title="A file",
                                  content="AAEC", is_base64=True, subtype="visual")
    assert "url" in asset, asset
    assert asset["url"].endswith(asset["uid"])
