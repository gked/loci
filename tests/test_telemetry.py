"""
Opt-in local timing telemetry (loci.telemetry).

The server is driven through an in-memory MCP client, so the wrapped handlers,
the request context and the client handshake are the real ones.
"""

import json
import os

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from loci import telemetry


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    """Log and marker live beside LOCI_CONFIG; start each test with it off."""
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "config.yml"))
    monkeypatch.delenv(telemetry.ENV_VAR, raising=False)
    telemetry._sessions.clear()


def _server() -> FastMCP:
    srv = FastMCP("t")

    @srv.tool()
    def hello(name: str) -> str:
        """Say hello."""
        return f"hello {name}"

    @srv.tool()
    def boom() -> str:
        """Always fails."""
        raise RuntimeError("secret detail")

    telemetry.install(srv._mcp_server)
    return srv


async def _use(srv: FastMCP, calls) -> None:
    async with create_connected_server_and_client_session(srv._mcp_server) as client:
        await client.list_tools()
        for name, args in calls:
            await client.call_tool(name, args)


def run_session(srv, calls):
    anyio.run(_use, srv, calls)


def test_off_by_default_writes_nothing():
    run_session(_server(), [("hello", {"name": "x"})])
    assert not telemetry.log_path().exists()


def test_marker_and_env_switch(monkeypatch):
    assert not telemetry.is_enabled()
    telemetry.set_enabled(True)
    assert telemetry.is_enabled()
    monkeypatch.setenv(telemetry.ENV_VAR, "0")  # env wins over the marker
    assert not telemetry.is_enabled()
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    telemetry.set_enabled(False)
    assert telemetry.is_enabled()


def test_records_requests_when_on(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(_server(), [("hello", {"name": "x"}), ("hello", {"name": "y"})])
    events = telemetry.read_events()
    methods = [e["method"] for e in events if e["event"] == "request"]
    assert methods == ["ListToolsRequest", "CallToolRequest", "CallToolRequest"]
    call = events[-1]
    assert call["tool"] == "hello" and call["ok"] is True
    assert call["ms"] >= 0 and call["gap_ms"] >= 0 and call["bytes"] > 0
    assert call["client"] != "unknown"
    assert events[0]["first"] is True and call["first"] is False


def test_failed_tool_is_marked_not_ok(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(_server(), [("boom", {})])
    call = [e for e in telemetry.read_events() if e.get("tool") == "boom"][0]
    assert call["ok"] is False


def test_never_records_arguments_or_results(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(_server(), [("hello", {"name": "PRIVATE-TITLE"}), ("boom", {})])
    raw = telemetry.log_path().read_text()
    assert "PRIVATE-TITLE" not in raw
    assert "secret detail" not in raw


def test_switch_takes_effect_on_a_running_server(monkeypatch):
    srv = _server()  # wrapped while off
    run_session(srv, [("hello", {"name": "x"})])
    assert not telemetry.log_path().exists()
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(srv, [("hello", {"name": "x"})])
    assert telemetry.log_path().exists()


def test_install_is_idempotent(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    srv = _server()
    telemetry.install(srv._mcp_server)  # second time: must not double-wrap
    run_session(srv, [("hello", {"name": "x"})])
    calls = [e for e in telemetry.read_events() if e.get("method") == "CallToolRequest"]
    assert len(calls) == 1


def test_a_write_failure_never_reaches_the_caller(monkeypatch, tmp_path):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the log's folder should be")
    monkeypatch.setenv("LOCI_CONFIG", str(blocker / "config.yml"))
    run_session(_server(), [("hello", {"name": "x"})])  # must not raise


def test_log_rotates_past_the_cap(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    monkeypatch.setattr(telemetry, "LOG_LIMIT_BYTES", 200)
    for _ in range(20):
        telemetry.record("request", method="X", ms=1, gap_ms=0, bytes=0, ok=True, client="c")
    log = telemetry.log_path()
    assert log.with_name(log.name + ".1").exists()
    assert log.stat().st_size <= 200 + 200  # one line past the cap at most


def test_read_events_skips_corrupt_lines():
    telemetry.log_path().parent.mkdir(parents=True, exist_ok=True)
    telemetry.log_path().write_text('{"event":"start","t":1}\nnot json\n{"event":"start","t":2}\n')
    assert [e["t"] for e in telemetry.read_events()] == [1, 2]


def _req(method, ms, gap, tool=None, pid="p", client="c", t=1.0, ok=True, size=10):
    return {"event": "request", "method": method, "tool": tool, "ms": ms, "gap_ms": gap,
            "pid": pid, "client": client, "t": t, "ok": ok, "bytes": size}


def test_summary_separates_first_call_wait_from_later_gaps():
    events = [
        _req("ListToolsRequest", 3, 400, size=50_000),
        _req("CallToolRequest", 20, 13_000, "write_vault"),   # first call: the long wait
        _req("CallToolRequest", 5, 800, "search_vault"),
        _req("CallToolRequest", 5, 600_000, "search_vault"),  # user stepped away
    ]
    s = telemetry.summarize(events)
    assert s["first_call_gap_ms"] == [13_000]
    assert s["between_calls_ms"] == [800]
    assert s["list_tools_bytes"] == [50_000]
    assert s["tool_ms"]["search_vault"] == [5, 5]


def test_first_call_is_counted_per_connection():
    events = [
        _req("CallToolRequest", 1, 100, "a", pid="one"),
        _req("CallToolRequest", 1, 200, "a", pid="two"),
    ]
    assert telemetry.summarize(events)["first_call_gap_ms"] == [100, 200]


def test_report_text_and_empty_report():
    assert "No telemetry recorded" in telemetry.format_report([])
    text = telemetry.format_report([_req("CallToolRequest", 20, 13_000, "write_vault")])
    assert "write_vault" in text and "13,000" in text


def test_cli_actions(capsys):
    assert telemetry.run(["status"]) == 0
    assert "off" in capsys.readouterr().out
    assert telemetry.run(["on"]) == 0
    assert telemetry.is_enabled()
    telemetry.record("start", version="x", transport="stdio")
    assert telemetry.run(["path"]) == 0 and "telemetry.jsonl" in capsys.readouterr().out
    assert telemetry.run(["report"]) == 0
    assert telemetry.run(["clear"]) == 0 and not telemetry.log_path().exists()
    assert telemetry.run(["off"]) == 0 and not telemetry.is_enabled()
    assert telemetry.run(["bogus"]) == 2


def test_cli_is_a_subcommand():
    from loci.http_server import split_command

    assert split_command(["telemetry", "on"]) == ("telemetry", ["on"])


def test_main_installs_telemetry_before_serving():
    """mcp_server.main wires it; the tests above only prove the module works."""
    import inspect

    from loci import mcp_server

    src = inspect.getsource(mcp_server.main)
    assert "telemetry.install(mcp._mcp_server)" in src
    assert src.index("telemetry.install") < src.index("mcp.run(")
