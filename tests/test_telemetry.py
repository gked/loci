"""
Opt-in local timing telemetry (loci.telemetry).

The server is driven through an in-memory MCP client, so the wrapped handlers,
the request context and the client handshake are the real ones.
"""

import asyncio
import itertools
import json
import stat
import sys
import threading

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from loci import telemetry


def _run_in_thread(runner, *args):
    """Run `runner(*args)` (anyio.run or asyncio.run) on its own thread and return its result.

    Not on the main thread: Playwright's sync API (tests/e2e/) keeps an event loop alive
    there for the whole session, and both runners refuse to start beside it, so these tests
    failed whenever the e2e suite ran in the same pytest process (`make test`). Same
    approach as `_run_async` in tests/test_server.py.
    """
    box = {}

    def target():
        try:
            box["value"] = runner(*args)
        except BaseException as exc:      # re-raised on the calling thread
            box["error"] = exc

    t = threading.Thread(target=target, daemon=True)     # daemon: a hung session cannot stall exit
    t.start()
    t.join(timeout=60)
    if t.is_alive():
        pytest.fail("the event loop thread did not finish within 60 s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    """Log and marker live beside LOCI_CONFIG; start each test with it off."""
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "config.yml"))
    monkeypatch.delenv(telemetry.ENV_VAR, raising=False)
    telemetry._sessions.clear()
    telemetry._known_tools.clear()
    monkeypatch.setattr(telemetry, "_session_ids", itertools.count(1))
    monkeypatch.setattr(telemetry, "_stdio", True)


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


async def _use(srv: FastMCP, calls, out: list) -> None:
    async with create_connected_server_and_client_session(srv._mcp_server) as client:
        await client.list_tools()
        for name, args in calls:
            out.append(await client.call_tool(name, args))


def run_session(srv, calls):
    out: list = []
    _run_in_thread(anyio.run, _use, srv, calls, out)
    return out


def events(kind="request"):
    return [e for e in telemetry.read_events() if e["event"] == kind]


# --- the switch --------------------------------------------------------------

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


def test_switch_takes_effect_on_a_running_server(monkeypatch):
    srv = _server()  # wrapped while off
    run_session(srv, [("hello", {"name": "x"})])
    assert not telemetry.log_path().exists()
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(srv, [("hello", {"name": "x"})])
    assert telemetry.log_path().exists()


def test_enabling_mid_connection_does_not_fake_a_first_request(monkeypatch):
    """Bookkeeping runs while off, so the first *logged* request is not 'first'."""
    srv = _server()

    async def go():
        async with create_connected_server_and_client_session(srv._mcp_server) as client:
            await client.list_tools()  # off: not logged, but counted
            monkeypatch.setenv(telemetry.ENV_VAR, "1")
            await client.call_tool("hello", {"name": "x"})

    _run_in_thread(anyio.run, go)
    (call,) = events()
    assert call["tool"] == "hello" and call["first"] is False


# --- what is recorded --------------------------------------------------------

def test_records_requests_when_on(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(_server(), [("hello", {"name": "x"}), ("hello", {"name": "y"})])
    reqs = events()
    assert [e["method"] for e in reqs] == ["ListToolsRequest", "CallToolRequest", "CallToolRequest"]
    call = reqs[-1]
    assert call["tool"] == "hello" and call["ok"] is True
    assert call["ms"] >= 0 and call["bytes"] > 0
    assert call["client"] != "unknown" and call["sess"] == reqs[0]["sess"]
    assert reqs[0]["first"] is True and call["first"] is False


def test_gap_is_measured_between_requests(monkeypatch):
    """Fake clock: 5 s pass between the tool list finishing and the call arriving."""
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    clock = {"now": 1000.0}
    monkeypatch.setattr(telemetry.time, "time", lambda: clock["now"])
    srv = _server()

    async def go():
        async with create_connected_server_and_client_session(srv._mcp_server) as client:
            await client.list_tools()
            clock["now"] += 5.0
            await client.call_tool("hello", {"name": "x"})

    _run_in_thread(anyio.run, go)
    call = [e for e in events() if e["method"] == "CallToolRequest"][0]
    assert call["gap_ms"] == 5000


def test_the_wrapper_returns_what_the_handler_returns(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    (result,) = run_session(_server(), [("hello", {"name": "x"})])
    assert result.content[0].text == "hello x" and not result.isError


def test_failed_tool_is_marked_not_ok_and_still_reaches_the_caller(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    (result,) = run_session(_server(), [("boom", {})])
    assert result.isError
    (call,) = [e for e in events() if e.get("tool") == "boom"]
    assert call["ok"] is False


class _Req:
    params = None


def _bare_wrapper(handler):
    server = type("S", (), {"request_context": None})()
    return telemetry.wrap_handler(server, type("FakeRequest", (), {}), handler)


def test_an_exception_from_the_handler_propagates_and_is_logged_as_failed(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")

    async def bad(req):
        raise ValueError("handler blew up")

    with pytest.raises(ValueError, match="handler blew up"):
        _run_in_thread(asyncio.run, _bare_wrapper(bad)(_Req()))
    (e,) = events()
    assert e["ok"] is False and e["bytes"] == 0 and e["method"] == "FakeRequest"


def test_a_cancelled_request_is_not_logged_as_ok(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")

    async def cancelled(req):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        _run_in_thread(asyncio.run, _bare_wrapper(cancelled)(_Req()))
    (e,) = events()
    assert e["ok"] is False


def test_bytes_counts_bytes_not_characters(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(_server(), [("hello", {"name": "é" * 50})])
    (call,) = [e for e in events() if e.get("tool") == "hello"]
    chars = len(f"hello {'é' * 50}")
    assert call["bytes"] >= chars + 50  # the 50 two-byte characters count twice


# --- privacy -----------------------------------------------------------------

def test_never_records_arguments_or_results(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(_server(), [("hello", {"name": "PRIVATE-TITLE"}), ("boom", {})])
    raw = telemetry.log_path().read_text()
    assert "PRIVATE-TITLE" not in raw
    assert "secret detail" not in raw


def test_an_unknown_or_hostile_tool_name_is_not_logged(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    hostile = "my secret title /Users/me/vault " + "x" * 500
    run_session(_server(), [(hostile, {})])
    raw = telemetry.log_path().read_text()
    assert "secret" not in raw and "/Users/me" not in raw
    assert events()[-1]["tool"] == "?"


def test_tool_name_and_client_name_are_cleaned():
    telemetry._known_tools.add("write_vault")
    assert telemetry._tool_name("write_vault") == "write_vault"
    assert telemetry._tool_name("sk-abc123") == "?"  # well-formed, but not one the server listed
    assert telemetry._tool_name("a b") == "?"
    assert telemetry._tool_name(None) == "?"
    assert telemetry._tool_name("x" * 65) == "?"
    cleaned = telemetry._client_name("Evil\nclient\x00" + "y" * 200)
    assert "\n" not in cleaned and "\x00" not in cleaned and len(cleaned) <= 64
    assert telemetry._client_name("   ") == "unknown"


# --- never failing the caller ------------------------------------------------

def test_install_is_idempotent(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    srv = _server()
    telemetry.install(srv._mcp_server)  # second time: must not double-wrap
    run_session(srv, [("hello", {"name": "x"})])
    assert len([e for e in events() if e["method"] == "CallToolRequest"]) == 1


def _block_log_folder(monkeypatch, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the log's folder should be")
    monkeypatch.setenv("LOCI_CONFIG", str(blocker / "config.yml"))


def test_a_write_failure_never_reaches_the_caller(monkeypatch, tmp_path):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    _block_log_folder(monkeypatch, tmp_path)
    (result,) = run_session(_server(), [("hello", {"name": "x"})])
    assert result.content[0].text == "hello x"


def test_record_itself_swallows_a_write_failure(monkeypatch, tmp_path):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    _block_log_folder(monkeypatch, tmp_path)
    telemetry.record("start")  # must not raise


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX folder permissions")
def test_an_unreadable_config_folder_does_not_fail_requests(monkeypatch, tmp_path):
    """is_enabled() stats a marker in that folder; a PermissionError must mean 'off'."""
    locked = tmp_path / "locked"
    locked.mkdir()
    monkeypatch.setenv("LOCI_CONFIG", str(locked / "sub" / "config.yml"))
    locked.chmod(0)
    try:
        assert telemetry.is_enabled() is False
        (result,) = run_session(_server(), [("hello", {"name": "x"})])
        assert result.content[0].text == "hello x"
    finally:
        locked.chmod(stat.S_IRWXU)


def test_is_enabled_survives_a_failing_config_lookup(monkeypatch):
    def boom():
        raise RuntimeError("no config")

    monkeypatch.setattr(telemetry, "config_path", boom)
    assert telemetry.is_enabled() is False


def test_attach_never_raises(capsys):
    class Broken:
        @property
        def request_handlers(self):
            raise RuntimeError("mcp renamed this")

    telemetry.attach(Broken(), "1.0", "stdio")  # must not raise
    assert "Telemetry unavailable" in capsys.readouterr().err


def test_main_attaches_telemetry_and_writes_a_start_event(monkeypatch):
    """Run the real main() with the transport stubbed out."""
    from loci import mcp_server, skills_install

    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    monkeypatch.setenv("LOCI_TRANSPORT", "stdio")
    monkeypatch.setattr(mcp_server.mcp, "run", lambda transport=None: None)
    monkeypatch.setattr(skills_install, "refresh_installed", lambda: None)
    monkeypatch.setattr(mcp_server.mcp._mcp_server, "_loci_telemetry", False, raising=False)
    handlers = dict(mcp_server.mcp._mcp_server.request_handlers)
    try:
        mcp_server.main()
        assert mcp_server.mcp._mcp_server._loci_telemetry is True
        (start,) = events("start")
        assert start["transport"] == "stdio" and start["version"]
    finally:
        mcp_server.mcp._mcp_server.request_handlers.update(handlers)


# --- the log -----------------------------------------------------------------

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_the_log_is_private(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    telemetry.record("start")
    assert stat.S_IMODE(telemetry.log_path().stat().st_mode) == 0o600


def test_log_rotates_past_the_cap_without_losing_lines(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    monkeypatch.setattr(telemetry, "LOG_LIMIT_BYTES", 600)
    for i in range(12):
        telemetry.record("request", method="X", ms=i, gap_ms=0, bytes=0, ok=True, client="c")
    log = telemetry.log_path()
    assert log.with_name(log.name + ".1").exists() and log.stat().st_size <= 600 + 200
    seen = [e["ms"] for e in telemetry.read_events()]
    assert seen == sorted(seen)  # oldest first, across both files
    assert seen[-1] == 11 and len(seen) >= 6  # newest kept; only the oldest rotated out


def test_rotation_rechecks_under_the_lock(monkeypatch):
    """A second server that waited on the lock must not move a fresh file over .1."""
    monkeypatch.setattr(telemetry, "LOG_LIMIT_BYTES", 50)
    path = telemetry.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x" * 100)
    real = telemetry.FileLock

    class Racing:
        def __init__(self, *a, **k):
            self.inner = real(*a, **k)

        def acquire(self):
            self.inner.acquire()
            path.write_text("fresh\n")  # another server rotated just before we got the lock

        def release(self):
            self.inner.release()

    monkeypatch.setattr(telemetry, "FileLock", Racing)
    telemetry._rotate_if_needed(path)
    assert path.read_text() == "fresh\n"
    assert not path.with_name(path.name + ".1").exists()


def test_concurrent_appends_stay_whole_lines(monkeypatch):
    import threading

    monkeypatch.setenv(telemetry.ENV_VAR, "1")

    def worker(n):
        for i in range(50):
            telemetry.record("request", method="X", ms=i, gap_ms=0, bytes=0, ok=True, client=f"w{n}")

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    lines = telemetry.log_path().read_text().splitlines()
    assert len(lines) == 300
    assert all(json.loads(line)["event"] == "request" for line in lines)


def test_read_events_skips_corrupt_and_non_object_lines():
    telemetry.log_path().parent.mkdir(parents=True, exist_ok=True)
    telemetry.log_path().write_text(
        '{"event":"start","t":1}\nnot json\n5\n[1]\n{"event":"start","t":2}\n{"event":"requ')
    assert [e["t"] for e in telemetry.read_events()] == [1, 2]


# --- the report --------------------------------------------------------------

def _req(method, ms, gap, tool=None, pid="p", sess=1, client="c", t=1.0, ok=True, size=10):
    return {"event": "request", "method": method, "tool": tool, "ms": ms, "gap_ms": gap,
            "pid": pid, "sess": sess, "client": client, "t": t, "ok": ok, "bytes": size}


def test_summary_separates_first_call_wait_from_later_gaps():
    events_ = [
        _req("ListToolsRequest", 3, 400, size=50_000),
        _req("CallToolRequest", 20, 13_000, "write_vault"),   # first call: the long wait
        _req("CallToolRequest", 5, 800, "search_vault"),
        _req("CallToolRequest", 5, 600_000, "search_vault"),  # user stepped away
    ]
    s = telemetry.summarize(events_)
    assert s["first_call_gap_ms"] == [13_000]
    assert s["between_calls_ms"] == [800]
    assert s["list_tools_bytes"] == [50_000]
    assert s["tool_ms"]["search_vault"] == [5, 5]


def test_first_call_is_counted_per_connection_not_per_client():
    events_ = [
        _req("CallToolRequest", 1, 100, "a", sess=1),
        _req("CallToolRequest", 1, 200, "a", sess=2),              # same pid and client, new connection
        _req("CallToolRequest", 1, 300, "a", sess=2),              # later call on it
        _req("CallToolRequest", 1, 400, "a", sess=1, client="d"),  # same sess number, other client
    ]
    s = telemetry.summarize(events_)
    assert s["first_call_gap_ms"] == [100, 200, 400]
    assert s["between_calls_ms"] == [300]


def test_an_unknown_gap_is_left_out_not_counted_as_zero():
    assert telemetry.summarize([_req("CallToolRequest", 1, None, "a")])["first_call_gap_ms"] == []


def test_summary_counts_failures_and_totals_per_tool():
    events_ = [_req("CallToolRequest", 4, 10, "a", ok=False), _req("CallToolRequest", 6, 10, "a"),
               _req("CallToolRequest", 1, 10, "b")]
    s = telemetry.summarize(events_)
    assert s["failures"] == 1 and s["failed_by_tool"] == {"a": 1}
    assert s["loci_ms_total"] == 11 and s["calls"] == 3


def test_summary_survives_malformed_records():
    junk = [{"event": "request"},
            {"event": "request", "method": "CallToolRequest", "ms": "x", "gap_ms": "y"},
            {"event": "request", "method": "ListToolsRequest", "bytes": None}, {"t": "nope"}]
    assert telemetry.summarize(junk)["requests"] == 3
    telemetry.format_report(junk)  # must not raise


def test_percentile_and_summary_text():
    assert telemetry._percentile([1, 2, 3, 4, 100], .95) == 100
    assert telemetry._percentile([1, 2, 3, 4, 100], .5) == 3
    text = telemetry._summary([1, 2, 3, 4, 100])
    assert "n=5" in text and "typical 3.0" in text and "slowest 5% 100" in text and "worst 100" in text
    assert telemetry._summary([]) == "-"
    assert telemetry._fmt(0.4) == "0.4" and telemetry._fmt(1234.0) == "1,234"


def test_report_text():
    assert "No telemetry recorded" in telemetry.format_report([])
    text = telemetry.format_report([
        _req("ListToolsRequest", 3, 400, size=50_000, client="Claude 1.0"),
        _req("CallToolRequest", 20, 13_000, "write_vault", client="Claude 1.0"),
        _req("CallToolRequest", 2, 500, "search_vault", ok=False, client="Claude 1.0"),
    ])
    assert "Agents (as they name themselves): Claude 1.0" in text
    assert "tool list size: 50,000 bytes" in text
    assert "write_vault" in text and "(1 failed)" in text and "typical 20" in text
    assert text.index("write_vault") < text.index("search_vault")  # slowest median first
    assert "before the first tool call on a connection   n=1  typical 13,000" in text
    assert "In short: Loci spent 0.0 s working and waited 13.5 s for the agent." in text


# --- the command -------------------------------------------------------------

def test_cli_actions(capsys):
    assert telemetry.run(["status"]) == 0
    assert "Telemetry is off" in capsys.readouterr().out
    assert telemetry.run(["on"]) == 0
    assert "Telemetry on" in capsys.readouterr().out and telemetry.is_enabled()
    telemetry.record("start", version="x", transport="stdio")
    assert telemetry.run(["path"]) == 0 and "telemetry.jsonl" in capsys.readouterr().out
    assert telemetry.run([]) == 0  # no argument = report
    assert "No telemetry recorded" in capsys.readouterr().out  # a start event is not a request
    assert telemetry.run(["clear"]) == 0 and not telemetry.log_path().exists()
    assert telemetry.run(["off"]) == 0 and not telemetry.is_enabled()
    assert telemetry.run(["bogus"]) == 2
    assert telemetry.run(["--help"]) == 0 and "usage: loci telemetry" in capsys.readouterr().out


def test_cli_says_when_the_environment_overrides(monkeypatch, capsys):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    telemetry.run(["off"])
    assert "overrides the saved setting" in capsys.readouterr().out
    monkeypatch.setenv(telemetry.ENV_VAR, "0")
    telemetry.run(["on"])
    assert "overrides the saved setting" in capsys.readouterr().out
    telemetry.run(["status"])
    assert "LOCI_TELEMETRY=0" in capsys.readouterr().out


def test_cli_reports_an_os_error_in_one_line(monkeypatch, tmp_path, capsys):
    _block_log_folder(monkeypatch, tmp_path)
    assert telemetry.run(["on"]) == 1
    assert "loci telemetry:" in capsys.readouterr().err


def test_loci_command_reaches_telemetry(monkeypatch, capsys):
    """`loci telemetry ...` is dispatched by http_server.main, not just recognised."""
    from loci import http_server

    monkeypatch.setattr(sys, "argv", ["loci", "telemetry", "path"])
    with pytest.raises(SystemExit) as exit_:
        http_server.main()
    assert exit_.value.code == 0
    assert "telemetry.jsonl" in capsys.readouterr().out
    assert "telemetry" in http_server.build_cli().format_help()
    assert http_server.split_command(["telemetry", "on"]) == ("telemetry", ["on"])


def test_mcps_own_nested_tool_list_call_is_not_logged(monkeypatch):
    """mcp refreshes its tool cache by calling the list handler with no request."""
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    from mcp import types

    async def handler(req):
        return types.ServerResult(types.ListToolsResult(tools=[types.Tool(name="hello", inputSchema={})]))

    server = type("S", (), {"request_context": None})()
    wrapped = telemetry.wrap_handler(server, types.ListToolsRequest, handler)
    _run_in_thread(asyncio.run, wrapped(None))
    assert events() == []  # nothing logged
    telemetry._known_tools.add("hello")
    assert telemetry._tool_name("hello") == "hello"


def test_a_list_teaches_the_names_that_may_be_logged(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(_server(), [("hello", {"name": "x"})])
    assert events()[-1]["tool"] == "hello"


def test_a_busy_rotation_lock_does_not_block_or_lose_the_line(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    monkeypatch.setattr(telemetry, "LOG_LIMIT_BYTES", 50)
    path = telemetry.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x" * 100 + "\n")
    held = telemetry.FileLock(str(path) + ".lock")
    held.acquire()
    try:
        started = telemetry.time.perf_counter()
        telemetry.record("start", version="1", transport="stdio")
        assert telemetry.time.perf_counter() - started < 1.0
    finally:
        held.release()
    assert '"event":"start"' in path.read_text()  # appended even though it could not rotate


def test_first_call_with_unknown_gap_is_not_replaced_by_the_second():
    s = telemetry.summarize([
        _req("CallToolRequest", 1, None, "a", sess=2),
        _req("CallToolRequest", 1, 700, "a", sess=2),
    ])
    assert s["first_call_gap_ms"] == [] and s["between_calls_ms"] == [700]


def test_over_sse_the_first_gap_is_not_measured_from_process_start(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    monkeypatch.setattr(telemetry, "_stdio", False)
    run_session(_server(), [("hello", {"name": "x"})])
    assert events()[0]["gap_ms"] is None


def test_the_log_is_opened_in_binary_mode_flag_where_it_exists(monkeypatch):
    """Windows would translate newlines without O_BINARY; the flag is OR-ed in when present."""
    seen = {}
    real = telemetry.os.open

    def spy(path, flags, mode=0o777):
        seen["flags"] = flags
        return real(path, flags, mode)

    monkeypatch.setattr(telemetry.os, "open", spy)
    monkeypatch.setattr(telemetry.os, "O_BINARY", 0x8000, raising=False)
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    telemetry.record("start")
    assert seen["flags"] & 0x8000


def test_clear_also_removes_the_lock_file(capsys):
    telemetry.log_path().parent.mkdir(parents=True, exist_ok=True)
    lock = telemetry.log_path().with_name(telemetry.LOG_NAME + ".lock")
    lock.write_text("")
    telemetry.run(["clear"])
    assert not lock.exists()


def test_a_failing_rotation_still_appends_the_line(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")

    def broken(path):
        raise PermissionError("cannot create the lock")

    monkeypatch.setattr(telemetry, "_rotate_if_needed", broken)
    telemetry.record("start", version="1", transport="stdio")
    assert '"event":"start"' in telemetry.log_path().read_text()


def test_attach_has_a_docstring_and_sets_the_transport(monkeypatch):
    assert telemetry.attach.__doc__ and "Never raises" in telemetry.attach.__doc__
    telemetry.attach(_server()._mcp_server, "1", "sse")
    assert telemetry._stdio is False
    monkeypatch.setattr(telemetry, "_stdio", True)


def test_a_bookkeeping_failure_never_fails_the_tool_call(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")

    def boom(*a, **k):
        raise RuntimeError("telemetry bug")

    monkeypatch.setattr(telemetry, "_client_label", boom)
    (result,) = run_session(_server(), [("hello", {"name": "x"})])
    assert result.content[0].text == "hello x" and not result.isError


def test_start_event_is_not_written_while_off():
    telemetry.attach(_server()._mcp_server, "1", "stdio")
    assert not telemetry.log_path().exists()


def test_over_sse_the_first_request_has_an_unknown_gap_via_attach(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    srv = FastMCP("sse")

    @srv.tool()
    def hello() -> str:
        """Hi."""
        return "hi"

    telemetry.attach(srv._mcp_server, "1", "sse")
    _run_in_thread(anyio.run, _use, srv, [("hello", {})], [])
    assert events()[0]["gap_ms"] is None


def test_over_stdio_the_first_request_is_measured_from_process_start(monkeypatch):
    monkeypatch.setenv(telemetry.ENV_VAR, "1")
    run_session(_server(), [("hello", {"name": "x"})])
    assert isinstance(events()[0]["gap_ms"], int)
