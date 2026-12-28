"""
A host may run more than one loci-mcp: Claude Desktop starts two for one config entry, so the
propose_save that issues a token and the write_vault that spends it can land in different
processes. These drive two real servers over stdio.
"""

import json
import os
import subprocess
import sys
import threading

import pytest

from loci import review_gate

APPS = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}}
NOTE = {"type": "project", "title": "Two process project", "body": "hello",
        "extra_fields": {"status": "active"}}


class Server:
    """One loci-mcp subprocess and the little JSON-RPC needed to call its tools."""

    def __init__(self, env):
        self.proc = subprocess.Popen(
            [sys.executable, "-c", "from loci.mcp_server import main; main()"],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8",
        )
        self.watchdog = threading.Timer(120, self.proc.kill)    # a hung server fails, not blocks
        self.watchdog.start()
        self.ids = 0
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": APPS,
                                    "clientInfo": {"name": "claude-ai", "version": "1"}})
        self.send({"method": "notifications/initialized"})

    def send(self, message):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params):
        self.ids += 1
        self.send({"id": self.ids, "method": method, "params": params})
        while True:
            line = self.proc.stdout.readline()
            assert line, f"the server exited during {method}"
            answer = json.loads(line)
            if answer.get("id") == self.ids and "method" not in answer:
                assert "result" in answer, answer
                return answer["result"]

    def call(self, name, arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def close(self):
        self.watchdog.cancel()
        self.proc.kill()
        self.proc.wait(timeout=30)
        self.proc.stdin.close()
        self.proc.stdout.close()


@pytest.fixture
def two_servers(tmp_vault, isolated_config):
    env = {**os.environ, "LOCI_VAULT_ROOT": str(tmp_vault), "LOCI_CONFIG": str(isolated_config),
           review_gate.CARD_ENV_VAR: "auto", review_gate.ENV_VAR: "1", "LOCI_VAULT_HISTORY": "0"}
    servers = []
    try:
        servers += [Server(env), Server(env)]
        yield servers
    finally:
        for server in servers:
            server.close()


_RACER = """
import sys
from loci import review_gate as gate
print("ready", flush=True)
token = sys.stdin.readline().strip()
try:
    gate.check({"type": "project", "title": "race"}, token)
    print("won", flush=True)
except gate.ReviewRequired:
    print("refused", flush=True)
for _ in range(40):
    print(gate.issue(gate.CARD), flush=True)
"""


def test_processes_racing_on_the_store_get_one_winner_and_lose_no_token(tmp_vault, isolated_config, monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_vault))
    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    token = review_gate.issue(review_gate.CARD)
    racers = [subprocess.Popen([sys.executable, "-c", _RACER], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True, encoding="utf-8") for _ in range(8)]
    watchdog = threading.Timer(120, lambda: [r.kill() for r in racers])
    watchdog.start()
    try:
        assert [r.stdout.readline().strip() for r in racers] == ["ready"] * 8
        for racer in racers:                        # all imported: start them together
            racer.stdin.write(token + "\n")
            racer.stdin.flush()
        outputs = [racer.communicate()[0].split() for racer in racers]
    finally:
        watchdog.cancel()
        for racer in racers:
            racer.kill()
            racer.wait(timeout=30)

    assert sorted(o[0] for o in outputs) == ["refused"] * 7 + ["won"]
    issued = [t for o in outputs for t in o[1:]]
    assert len(issued) == 320
    assert [t for t in issued if not review_gate.is_valid_card_token(t)] == []


def test_a_card_token_from_one_server_saves_once_through_another(two_servers, isolated_config):
    model_side, card_side = two_servers
    proposed = model_side.call("propose_save", NOTE)
    token = proposed["_meta"][review_gate.META_KEY]
    # The model reads the text and the structured result, never `_meta`.
    assert token not in json.dumps([proposed["content"], proposed["structuredContent"]])
    # Nor can it read the token off disk.
    for path in isolated_config.parent.rglob("*"):
        if path.is_file():
            assert token.encode() not in path.read_bytes(), path

    draft = proposed["structuredContent"]["draft"]
    saved = card_side.call("write_vault", {**draft, "review_token": token})
    assert not saved.get("isError"), saved
    assert json.loads(saved["content"][0]["text"]).get("uid"), saved

    for server in two_servers:                      # single use, whichever server is asked
        again = server.call("write_vault", {**draft, "review_token": token, "allow_duplicate": True})
        assert again.get("isError"), again
