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
- Never arguments, titles, bodies, queries, paths, or results. Nothing in this
  module reads them.
- Nothing leaves the machine. There is no network code here.

Off by default. `loci telemetry on` creates a marker file next to the config;
LOCI_TELEMETRY=1 turns it on for one process (0 forces it off). Both are checked
per call, not at import, so the switch takes effect for a server that is already
running only on its next request, and tests can flip it.

Every public function is safe to call from a request path: a telemetry failure
(read-only disk, full disk) is swallowed, because losing a measurement must never
fail the user's save.

Cost of the fallbacks: the log is capped at LOG_LIMIT_BYTES; past that the file
is moved to `telemetry.jsonl.1` (replacing any older one), so at most about
twice the cap is ever on disk. Several agents can run a server at once and all
append to the same file; each line is one `write` on an O_APPEND handle, which
POSIX keeps whole. Windows is not tested here.
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
import uuid
import weakref
from pathlib import Path
from typing import Any, Callable

from loci.tools.vault_init import config_path

ENV_VAR = "LOCI_TELEMETRY"
LOG_NAME = "telemetry.jsonl"
MARKER_NAME = "telemetry-on"
LOG_LIMIT_BYTES = 5 * 1024 * 1024

# Two requests further apart than this are a person stepping away, not the agent
# working between tool calls; the report leaves those gaps out of the "between
# calls" figure.
CONTINUOUS_GAP_MS = 120_000


def _dir() -> Path:
    """Next to the config, so LOCI_CONFIG moves the log with it (tests rely on it)."""
    return config_path().parent


def log_path() -> Path:
    return _dir() / LOG_NAME


def _marker_path() -> Path:
    return _dir() / MARKER_NAME


def is_enabled() -> bool:
    """LOCI_TELEMETRY wins when set ("1"/"true"/"on" = yes, anything else = no)."""
    env = os.environ.get(ENV_VAR)
    if env is not None and env.strip() != "":
        return env.strip().lower() in ("1", "true", "yes", "on")
    return _marker_path().exists()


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
# Per connection: the client's name, and when the last request on it finished.
# Weak, so a closed SSE connection does not leave its entry behind.
_sessions: "weakref.WeakKeyDictionary[Any, dict]" = weakref.WeakKeyDictionary()


def _append(record: dict) -> None:
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.stat().st_size > LOG_LIMIT_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except FileNotFoundError:
        pass
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)


def record(event: str, **fields: Any) -> None:
    """Append one event. Silent when telemetry is off or the write fails."""
    try:
        if not is_enabled():
            return
        _append({"t": round(time.time(), 3), "pid": _process_id, "event": event, **fields})
    except Exception:  # noqa: BLE001 — see module docstring
        pass


def record_start(version: str, transport: str) -> None:
    record("start", version=version, transport=transport)


def _client_label(session: Any) -> str:
    try:
        info = session.client_params.clientInfo
        return f"{info.name} {info.version}".strip()
    except Exception:  # noqa: BLE001 — a session with no handshake yet
        return "unknown"


def _result_size(result: Any) -> int:
    try:
        return len(result.model_dump_json())
    except Exception:  # noqa: BLE001
        return 0


def _is_error(result: Any) -> bool:
    # The server wraps a tool that raised in a result with isError set, rather
    # than raising out of the handler, so a handler that returned is not enough.
    root = getattr(result, "root", result)
    return bool(getattr(root, "isError", False))


def wrap_handler(server: Any, request_type: type, handler: Callable) -> Callable:
    """Time one low-level request handler. Behaviour of the handler is unchanged."""

    async def timed(req: Any):
        if not is_enabled():
            return await handler(req)

        try:
            session = server.request_context.session
        except Exception:  # noqa: BLE001
            session = None
        arrived = time.time()
        state = _sessions.setdefault(session, {}) if session is not None else {}
        last_end = state.get("last_end") or _process_started
        first = "first" not in state
        state["first"] = True

        started = time.perf_counter()
        error = False
        result = None
        try:
            result = await handler(req)
            error = _is_error(result)
            return result
        except Exception:
            error = True
            raise
        finally:
            try:
                took_ms = round((time.perf_counter() - started) * 1000, 1)
                state["last_end"] = time.time()
                fields: dict[str, Any] = {
                    "method": request_type.__name__,
                    "ms": took_ms,
                    "gap_ms": round(max(0.0, arrived - last_end) * 1000),
                    "bytes": _result_size(result),
                    "ok": not error,
                    "client": _client_label(session) if session is not None else "unknown",
                    "first": first,
                }
                params = getattr(req, "params", None)
                if request_type.__name__ == "CallToolRequest":
                    # The tool's name only. Its arguments are never read.
                    fields["tool"] = getattr(params, "name", None)
                record("request", **fields)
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


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def read_events() -> list[dict]:
    """Every event on disk, oldest first. Unreadable lines are skipped."""
    events: list[dict] = []
    base = log_path()
    for path in (base.with_name(base.name + ".1"), base):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    return events


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(pct * (len(ordered) - 1))))]


def _summary(values: list[float]) -> str:
    if not values:
        return "-"
    return f"n={len(values)}  median {statistics.median(values):,.0f}  p95 {_percentile(values, .95):,.0f}  max {max(values):,.0f}"


def summarize(events: list[dict]) -> dict:
    """The numbers the report prints, as data so tests can assert on them."""
    requests = [e for e in events if e.get("event") == "request"]
    calls = [e for e in requests if e.get("method") == "CallToolRequest"]
    by_tool: dict[str, list[float]] = {}
    for e in calls:
        by_tool.setdefault(e.get("tool") or "?", []).append(e["ms"])

    # The wait before a connection's first tool call: after it has listed the
    # tools, how long until the agent asked for one. That is the delay that
    # looks like "Loci is slow" and is not Loci's.
    first_call_gap: list[float] = []
    between_calls: list[float] = []
    seen_call: set[tuple] = set()
    for e in requests:
        key = (e.get("pid"), e.get("client"))
        if e.get("method") != "CallToolRequest":
            continue
        if key not in seen_call:
            seen_call.add(key)
            first_call_gap.append(e["gap_ms"])
        elif e["gap_ms"] <= CONTINUOUS_GAP_MS:
            between_calls.append(e["gap_ms"])

    return {
        "events": len(events),
        "requests": len(requests),
        "clients": sorted({e.get("client", "unknown") for e in requests}),
        "first": min((e["t"] for e in events), default=None),
        "last": max((e["t"] for e in events), default=None),
        "tool_ms": {name: vals for name, vals in by_tool.items()},
        "list_tools_ms": [e["ms"] for e in requests if e.get("method") == "ListToolsRequest"],
        "list_tools_bytes": [e["bytes"] for e in requests if e.get("method") == "ListToolsRequest"],
        "failures": sum(1 for e in calls if not e.get("ok", True)),
        "calls": len(calls),
        "first_call_gap_ms": first_call_gap,
        "between_calls_ms": between_calls,
    }


def format_report(events: list[dict]) -> str:
    s = summarize(events)
    if not s["requests"]:
        return "No telemetry recorded yet. Use Loci from your agent, then run this again."
    when = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))  # noqa: E731
    lines = [
        f"Loci telemetry — {s['requests']} requests, {s['calls']} tool calls, "
        f"{s['failures']} failed, {when(s['first'])} to {when(s['last'])}",
        f"Agents: {', '.join(s['clients'])}",
        "",
        "Time Loci took (ms)",
        f"  tools/list        {_summary(s['list_tools_ms'])}",
    ]
    if s["list_tools_bytes"]:
        lines.append(f"                    answer size {max(s['list_tools_bytes']):,} bytes")
    for name, vals in sorted(s["tool_ms"].items(), key=lambda kv: -statistics.median(kv[1])):
        lines.append(f"  {name:<17} {_summary(vals)}")
    lines += [
        "",
        "Time Loci waited for the agent (ms) — not Loci's work",
        f"  before the first tool call on a connection   {_summary(s['first_call_gap_ms'])}",
        f"  between tool calls (under 2 min apart)       {_summary(s['between_calls_ms'])}",
        "",
        f"Log: {log_path()}",
    ]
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

Local only: names, timings and sizes, never what you saved or searched for."""


def run(argv: list[str]) -> int:
    action = argv[0] if argv else "report"
    if action in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    if action == "on":
        set_enabled(True)
        print(f"Telemetry on. Timings go to {log_path()}")
        print("It records tool names, durations and sizes only. Servers already running pick it up on their next request.")
        return 0
    if action == "off":
        set_enabled(False)
        print("Telemetry off. The log is kept; `loci telemetry clear` deletes it.")
        if os.environ.get(ENV_VAR, "").strip().lower() in ("1", "true", "yes", "on"):
            print(f"Note: {ENV_VAR} is set in this shell and still turns it on.")
        return 0
    if action == "status":
        size = log_path().stat().st_size if log_path().exists() else 0
        print(f"Telemetry is {'on' if is_enabled() else 'off'}. Log: {log_path()} ({size:,} bytes)")
        return 0
    if action == "path":
        print(log_path())
        return 0
    if action == "clear":
        base = log_path()
        for path in (base, base.with_name(base.name + ".1")):
            path.unlink(missing_ok=True)
        print("Telemetry log deleted.")
        return 0
    if action == "report":
        print(format_report(read_events()))
        return 0
    print(f"loci telemetry: unknown action {action!r}\n\n{USAGE}", file=sys.stderr)
    return 2
