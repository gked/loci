"""
Local, opt-in timing telemetry for the MCP server.

Why it exists: when saving through an agent feels slow, the server's own work is
milliseconds, and the log of the app that hosts it is the only other evidence —
for Claude Desktop only. This records, on the user's machine, when each request
reached Loci and how long Loci took, so the time Loci spent *waiting* (the agent
loading tools, the model thinking) shows up next to the time it spent working,
for every agent.

What it keeps, and does not:

- One JSON line per MCP request: time, the tool's name, how long Loci took, the
  size of its answer, whether it failed, the agent's name and version, and the
  gap since the previous request on that connection.
- Never arguments, titles, bodies, queries, paths, or results. The only thing
  taken from a result is its size. The tool's name and the agent's name come from
  the other end of the connection, so both are cut down to a short safe string.
- Nothing leaves the machine. There is no network code here.

Off by default. `loci telemetry on` creates a marker file next to the config;
LOCI_TELEMETRY=1 turns it on for one process (0 forces it off). Both are checked
per call, not at import, so the switch reaches a server that is already running
on its next request, and tests can flip it.

Everything on the request path is total: a telemetry failure (unreadable config
folder, read-only or full disk, an mcp upgrade that renames what this hooks) is
swallowed, because losing a measurement must never fail the user's save.

Cost of the fallbacks:

- The log is capped at LOG_LIMIT_BYTES. Past that the file moves to
  `telemetry.jsonl.1`, replacing the older one, so at most about twice the cap is
  on disk. Rotation takes a lock without waiting and re-checks the size under it,
  so two servers do not rotate over each other; if the lock is busy this one just
  appends and the next request tries again. The write runs on the event loop and
  is one small append, so it is not moved to a thread.
- With telemetry on, each answer is serialised once to count its bytes. That is a
  few milliseconds for the 54 KB tool list and more for a very large result; turn
  telemetry off if that matters.
- Several agents can run a server at once and all append to one file. Each line
  is one `os.write` on an O_APPEND descriptor, which POSIX keeps whole.
- Windows (not tested): `os.replace` fails while another server has the log open.
  That failure is swallowed, so the log can pass the cap until a later rotation
  succeeds, and nothing says so. A Windows-specific fix would be its own change;
  this module has no `sys.platform` branch.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import statistics
import sys
import time
import uuid
import weakref
from pathlib import Path
from typing import Any, Callable

from filelock import FileLock, Timeout

from loci.tools.vault_init import config_path

ENV_VAR = "LOCI_TELEMETRY"
LOG_NAME = "telemetry.jsonl"
MARKER_NAME = "telemetry-on"
LOG_LIMIT_BYTES = 5 * 1024 * 1024

# Two requests further apart than this are a person stepping away, not the agent
# working between tool calls; the report leaves those gaps out of the "between
# calls" figure.
CONTINUOUS_GAP_MS = 120_000

_TRUE = ("1", "true", "yes", "on")


def _dir() -> Path:
    """Next to the config, so LOCI_CONFIG moves the log with it (tests rely on it)."""
    return config_path().parent


def log_path() -> Path:
    return _dir() / LOG_NAME


def _marker_path() -> Path:
    return _dir() / MARKER_NAME


def is_enabled() -> bool:
    """LOCI_TELEMETRY wins when set ("1"/"true"/"yes"/"on" = yes, anything else = no)."""
    env = os.environ.get(ENV_VAR)
    if env is not None and env.strip() != "":
        return env.strip().lower() in _TRUE
    try:
        return _marker_path().exists()
    except Exception:  # noqa: BLE001 — an unreadable folder means "off", never an error
        return False


def set_enabled(on: bool) -> None:
    marker = _marker_path()
    if on:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("on\n", encoding="utf-8")
    else:
        marker.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

_process_id = uuid.uuid4().hex[:8]
_process_started = time.time()
_session_ids = itertools.count(1)
# Per connection: its number, when its last request finished, how many it has
# made. Weak, so a closed SSE connection does not leave its entry behind.
_sessions: "weakref.WeakKeyDictionary[Any, dict]" = weakref.WeakKeyDictionary()

# What the server itself listed. A tool name from the wire is logged only if it
# is one of these, so a client cannot put its own text in the log.
_known_tools: set[str] = set()
_stdio = True  # set by attach(); decides what "since the server started" means

_SAFE_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_NAME_LIMIT = 64


def _tool_name(raw: Any) -> str:
    """A tool name from the wire, only if the server listed it; else "?"."""
    return raw if isinstance(raw, str) and _SAFE_NAME.fullmatch(raw) and raw in _known_tools else "?"


def _learn_tools(result: Any) -> None:
    try:
        root = getattr(result, "root", result)
        _known_tools.update(t.name for t in root.tools)
    except Exception:  # noqa: BLE001 — not a tool list
        pass


def _client_name(raw: str) -> str:
    """The agent's name for itself: control characters out, length capped."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in raw).strip()
    return cleaned[:_NAME_LIMIT] or "unknown"


def _rotate_if_needed(path: Path) -> None:
    try:
        if path.stat().st_size <= LOG_LIMIT_BYTES:
            return
    except FileNotFoundError:
        return
    try:
        lock = FileLock(str(path) + ".lock", timeout=0)
        lock.acquire()
    except Timeout:
        return  # another server is rotating right now; append and let it finish
    try:
        # Looked at again under the lock: another server may have rotated just
        # before this one took it, and moving its fresh file over `.1` would lose data.
        try:
            if path.stat().st_size > LOG_LIMIT_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except FileNotFoundError:
            pass
    finally:
        lock.release()


def _append(record: dict) -> None:
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _rotate_if_needed(path)
    except Exception:  # noqa: BLE001 — an unusable lock must not cost the line itself
        pass
    line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    # One os.write on an O_APPEND descriptor, so lines from several servers do not
    # interleave. 0o600: the log says what the user did and when.
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _write(event: str, fields: dict) -> None:
    try:
        _append({"t": round(time.time(), 3), "pid": _process_id, "event": event, **fields})
    except Exception:  # noqa: BLE001 — see module docstring
        pass


def record(event: str, **fields: Any) -> None:
    """Append one event. Silent when telemetry is off or the write fails."""
    if is_enabled():
        _write(event, fields)


def record_start(version: str, transport: str) -> None:
    record("start", version=version, transport=transport)


def _client_label(session: Any) -> str:
    try:
        info = session.client_params.clientInfo
        return _client_name(f"{info.name} {info.version}")
    except Exception:  # noqa: BLE001 — a session with no handshake yet
        return "unknown"


def _result_size(result: Any) -> int:
    """Bytes of the answer. This is all that is taken from a result."""
    try:
        return len(result.model_dump_json().encode("utf-8"))
    except Exception:  # noqa: BLE001
        return 0


def _is_error(result: Any) -> bool:
    # The server wraps a tool that raised in a result with isError set, rather
    # than raising out of the handler, so a handler that returned is not enough.
    root = getattr(result, "root", result)
    return bool(getattr(root, "isError", False))


def _session_state(server: Any) -> tuple[Any, dict]:
    """The connection in flight and its bookkeeping, or (None, {}) if unavailable."""
    try:
        session = server.request_context.session
        state = _sessions.get(session)
        if state is None:
            state = {"n": next(_session_ids), "last_end": None, "requests": 0}
            _sessions[session] = state
        return session, state
    except Exception:  # noqa: BLE001 — no request context, or a session that cannot be keyed
        return None, {}


def wrap_handler(server: Any, request_type: type, handler: Callable) -> Callable:
    """Time one low-level request handler. What the handler does is unchanged.

    The per-connection bookkeeping runs whether telemetry is on or not, so turning
    it on mid-connection does not mistake the next request for the first. Only the
    write is conditional.
    """

    async def timed(req: Any):
        if req is None:
            # mcp calls the tool-list handler itself, with no request, to fill its
            # cache from inside a tool call. That is not a request from the agent.
            out = await handler(req)
            if request_type.__name__ == "ListToolsRequest":
                _learn_tools(out)
            return out

        arrived = time.time()
        session, state = _session_state(server)
        last_end = state.get("last_end")
        first = state.get("requests", 0) == 0
        # With no earlier request, the wait is measured from process start only for
        # the process's first connection. On a later one (SSE) that span would
        # include other people's time, so the gap is unknown.
        if last_end is None and state.get("n") == 1 and _stdio:
            last_end = _process_started
        if state:
            # Counted on arrival, so a request that overlaps this one is not "first" too.
            state["requests"] = state.get("requests", 0) + 1

        started = time.perf_counter()
        completed = False
        result = None
        try:
            result = await handler(req)
            completed = True
            return result
        finally:
            # Runs for BaseException too: a cancelled request is not a success.
            try:
                if state:
                    state["last_end"] = time.time()
                if request_type.__name__ == "ListToolsRequest" and completed:
                    _learn_tools(result)
                if is_enabled():
                    fields: dict[str, Any] = {
                        "method": request_type.__name__,
                        "ms": round((time.perf_counter() - started) * 1000, 1),
                        "gap_ms": None if last_end is None else round(max(0.0, arrived - last_end) * 1000),
                        "bytes": _result_size(result) if completed else 0,
                        "ok": completed and not _is_error(result),
                        "client": _client_label(session) if session is not None else "unknown",
                        "sess": state.get("n"),
                        "first": first,
                    }
                    if request_type.__name__ == "CallToolRequest":
                        # The tool's name only. Its arguments are never read.
                        fields["tool"] = _tool_name(getattr(getattr(req, "params", None), "name", None))
                    _write("request", fields)
            except Exception:  # noqa: BLE001
                pass

    return timed


def install(server: Any) -> None:
    """Wrap every request handler on a low-level MCP server, once.

    Wrapping is unconditional and the switch is read per request, so
    `loci telemetry on` reaches a server that is already running.
    """
    if getattr(server, "_loci_telemetry", False):
        return
    for request_type, handler in list(server.request_handlers.items()):
        server.request_handlers[request_type] = wrap_handler(server, request_type, handler)
    server._loci_telemetry = True


def attach(server: Any, version: str, transport: str) -> None:
    """What `loci-mcp` calls at start. Never raises: an opt-in diagnostic must not
    stop the server, for instance after an mcp upgrade renames something it hooks."""
    global _stdio
    _stdio = transport == "stdio"
    try:
        install(server)
        record_start(version, transport)
    except Exception as exc:  # noqa: BLE001
        print(f"[loci] Telemetry unavailable (skipped): {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def read_events() -> list[dict]:
    """Every event on disk, oldest first. Lines that are not JSON objects are skipped."""
    events: list[dict] = []
    base = log_path()
    for path in (base.with_name(base.name + ".1"), base):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
    return events


def _num(value: Any, default: float = 0.0) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(pct * (len(ordered) - 1))))]


def _fmt(ms: float) -> str:
    return f"{ms:,.1f}" if ms < 10 else f"{ms:,.0f}"


def _summary(values: list[float]) -> str:
    if not values:
        return "-"
    return (f"n={len(values)}  typical {_fmt(statistics.median(values))}  "
            f"slowest 5% {_fmt(_percentile(values, .95))}  worst {_fmt(max(values))}")


def summarize(events: list[dict]) -> dict:
    """The numbers the report prints, as data so tests can assert on them."""
    requests = [e for e in events if e.get("event") == "request"]
    calls = [e for e in requests if e.get("method") == "CallToolRequest"]
    by_tool: dict[str, list[float]] = {}
    failed_by_tool: dict[str, int] = {}
    for e in calls:
        name = e.get("tool") or "?"
        by_tool.setdefault(name, []).append(_num(e.get("ms")))
        if not e.get("ok", True):
            failed_by_tool[name] = failed_by_tool.get(name, 0) + 1

    # The wait before a connection's first tool call: how long the agent sat
    # between starting (or listing tools) and asking for one. That is the delay
    # that looks like "Loci is slow" and is not Loci's.
    first_call_gap: list[float] = []
    between_calls: list[float] = []
    seen: set[tuple] = set()
    for e in requests:
        if e.get("method") != "CallToolRequest":
            continue
        gap = e.get("gap_ms")
        known = isinstance(gap, (int, float)) and not isinstance(gap, bool)
        key = (e.get("pid"), e.get("sess"), e.get("client"))
        if key not in seen:
            seen.add(key)  # even with an unknown gap, so the next call is not mistaken for the first
            if known:
                first_call_gap.append(float(gap))
        elif known and gap <= CONTINUOUS_GAP_MS:
            between_calls.append(float(gap))

    times = [_num(e.get("t")) for e in events if "t" in e]
    return {
        "events": len(events),
        "requests": len(requests),
        "clients": sorted({str(e.get("client", "unknown")) for e in requests}),
        "first": min(times, default=None),
        "last": max(times, default=None),
        "tool_ms": by_tool,
        "failed_by_tool": failed_by_tool,
        "list_tools_ms": [_num(e.get("ms")) for e in requests if e.get("method") == "ListToolsRequest"],
        "list_tools_bytes": [int(_num(e.get("bytes"))) for e in requests if e.get("method") == "ListToolsRequest"],
        "failures": sum(failed_by_tool.values()),
        "calls": len(calls),
        "first_call_gap_ms": first_call_gap,
        "between_calls_ms": between_calls,
        "loci_ms_total": sum(sum(v) for v in by_tool.values()),
    }


def format_report(events: list[dict]) -> str:
    s = summarize(events)
    if not s["requests"]:
        return "No telemetry recorded yet. Use Loci from your agent, then run this again."
    when = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))  # noqa: E731
    lines = [
        f"Loci telemetry — {s['requests']} requests, {s['calls']} tool calls, "
        f"{s['failures']} failed, {when(s['first'])} to {when(s['last'])}",
        f"Agents (as they name themselves): {', '.join(s['clients'])}",
        "All times are milliseconds. typical = the middle value; slowest 5% = what the",
        "slower calls cost; worst = the single slowest.",
        "",
        "Time Loci took",
        f"  tool list         {_summary(s['list_tools_ms'])}",
    ]
    if s["list_tools_bytes"]:
        lines.append(f"                    tool list size: {max(s['list_tools_bytes']):,} bytes sent to the agent")
    for name, vals in sorted(s["tool_ms"].items(), key=lambda kv: -statistics.median(kv[1])):
        failed = s["failed_by_tool"].get(name, 0)
        lines.append(f"  {name:<17} {_summary(vals)}" + (f"  ({failed} failed)" if failed else ""))
    lines += [
        "",
        "Time Loci waited for the agent (not Loci's work)",
        f"  before the first tool call on a connection   {_summary(s['first_call_gap_ms'])}",
        f"  between tool calls (under 2 min apart)       {_summary(s['between_calls_ms'])}",
    ]
    waits = sum(s["first_call_gap_ms"]) + sum(s["between_calls_ms"])
    if waits > 0:
        lines += [
            "",
            f"In short: Loci spent {s['loci_ms_total'] / 1000:,.1f} s working and waited "
            f"{waits / 1000:,.1f} s for the agent.",
        ]
    lines += ["", f"Log: {log_path()}"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# `loci telemetry`
# ---------------------------------------------------------------------------

USAGE = """usage: loci telemetry [on|off|status|report|path|clear]

  on      start recording request timings on this machine
  off     stop recording (the log is kept)
  status  say whether it is on and how big the log is
  report  summarise the log (default)
  path    print where the log is
  clear   delete the log

LOCI_TELEMETRY=1 (or 0) overrides on/off for one process.
Local only: names, timings and sizes, never what you saved or searched for."""


def _env_note() -> str | None:
    env = os.environ.get(ENV_VAR, "").strip()
    if not env:
        return None
    return f"{ENV_VAR}={env} is set in this shell and overrides the saved setting."


def run(argv: list[str]) -> int:
    action = argv[0] if argv else "report"
    if action in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    try:
        return _run(action)
    except OSError as exc:
        print(f"loci telemetry: {exc}", file=sys.stderr)
        return 1


def _run(action: str) -> int:
    if action == "on":
        set_enabled(True)
        print(f"Telemetry on. Timings go to {log_path()}")
        print("It records tool names, durations and sizes only. Servers already running pick it up on their next request.")
        note = _env_note()
        if note and not is_enabled():
            print(f"Note: {note}")
        return 0
    if action == "off":
        set_enabled(False)
        print("Telemetry off. The log is kept; `loci telemetry clear` deletes it.")
        if is_enabled():
            print(f"Note: {_env_note()}")
        return 0
    if action == "status":
        size = log_path().stat().st_size if log_path().exists() else 0
        print(f"Telemetry is {'on' if is_enabled() else 'off'}. Log: {log_path()} ({size:,} bytes)")
        note = _env_note()
        if note:
            print(f"Note: {note}")
        return 0
    if action == "path":
        print(log_path())
        return 0
    if action == "clear":
        base = log_path()
        for path in (base, base.with_name(base.name + ".1"), base.with_name(base.name + ".lock")):
            path.unlink(missing_ok=True)
        print("Telemetry log deleted.")
        return 0
    if action == "report":
        print(format_report(read_events()))
        return 0
    print(f"loci telemetry: unknown action {action!r}\n\n{USAGE}", file=sys.stderr)
    return 2
