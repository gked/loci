"""
Check PyPI for a newer Loci, and optionally install it.

Two settings in config.yml, both per computer: `update_check` (default on) and
`auto_update` (default off). LOCI_UPDATE_CHECK=off also turns the check off.
The check is one GET of public package metadata, at most once a day. It sends
nothing about the user or the vault, and every failure (offline, proxy, bad
answer) is silent.

Neither step may get in the way of work. A running server checks only after it
has been idle for a while. When the agent closes the server, a detached process
does a due check and, if the user chose it, the install. Every Loci command holds
a shared lock on the install while it runs, and the install needs that lock to
itself, so nothing is installed under a live process. A command started during
the few seconds of the install waits for it, or can fail to launch.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import httpx
import yaml

from loci.tools import update_lock
from loci.tools.vault_init import config_path

PYPI_URL = "https://pypi.org/pypi/loci-vault/json"
NOTES_URL = "https://github.com/gked/loci/releases"
UPGRADE_COMMAND = "uv tool upgrade loci-vault"
INTERVAL_SECONDS = 24 * 60 * 60
STATE_FILENAME = "update-state.json"
IDLE_SECONDS = 120
_DEFAULTS = {"update_check": True, "auto_update": False}


def installed_version() -> str:
    try:
        return version("loci-vault")
    except PackageNotFoundError:  # pragma: no cover — running from a bare tree
        return "unknown"


# The code this process is running. After an install, installed_version() moves
# on and this does not, which is how "restart your agent" is known.
RUNNING_VERSION = installed_version()

_lock = threading.Lock()              # one check at a time
_settings_lock = threading.Lock()     # its own: a settings click must not wait on an install
_timer: threading.Timer | None = None
_calls_in_flight = 0


def _state_path() -> Path:
    return config_path().parent / STATE_FILENAME


def _read_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _replace(path: Path, text: str) -> None:
    """Write a whole file at once, so no reader sees half of it. Keeps the mode,
    and writes through a symlink rather than replacing it."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as f:
            f.write(text)
        if path.exists():
            shutil.copymode(path, temporary)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _write_state(**changes) -> None:
    try:
        _replace(_state_path(), json.dumps({**_read_state(), **changes}))
    except OSError:
        pass


def _read_config() -> dict:
    """config.yml itself: load_config() ignores the file when LOCI_VAULT_ROOT is set."""
    try:
        data = yaml.safe_load(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _flag(config: dict, key: str) -> bool:
    value = config.get(key, _DEFAULTS[key])
    if isinstance(value, str):
        return value.strip().lower() in ("on", "true", "yes", "1")
    return bool(value)


def _env_off() -> bool:
    """LOCI_UPDATE_CHECK=off means no request at all, even one that was asked for."""
    return os.environ.get("LOCI_UPDATE_CHECK", "").strip().lower() in ("off", "false", "no", "0")


def get_settings() -> dict:
    config = _read_config()
    check = _flag(config, "update_check")
    if _env_off():
        check = False
    return {"update_check": check, "auto_update": _flag(config, "auto_update")}


def set_settings(update_check: bool | None = None, auto_update: bool | None = None) -> dict:
    """Change either setting. Only that line of config.yml changes, so the user's
    comments and the other keys (vault path, token) stay as they are."""
    path = config_path()
    with _settings_lock, update_lock.editing(path):
        _edit_settings(path, update_check, auto_update)
    return get_settings()


def _edit_settings(path: Path, update_check: bool | None, auto_update: bool | None) -> None:
    # A file that cannot be read is left alone.
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    before = yaml.safe_load(text) or {}
    if not isinstance(before, dict):
        raise ValueError(f"{path} is not a YAML mapping, so it was left unchanged.")
    wanted = dict(before)
    for key, value in (("update_check", update_check), ("auto_update", auto_update)):
        if value is None:
            continue
        wanted[key] = bool(value)
        line = f"{key}: {'true' if value else 'false'}"
        text, found = re.subn(rf"(?m)^{key}[ \t]*:[^#\r\n]*?(?=[ \t]*(?:#|\r?$))", line, text)
        if not found:
            text += ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    if wanted != before:
        if yaml.safe_load(text) != wanted:
            raise ValueError(f"Could not edit {path} safely, so it was left unchanged.")
        _replace(path, text)


def _numbers(text: str) -> tuple[int, ...] | None:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(n) for n in match.groups()) if match else None


def is_newer(latest: str, current: str) -> bool:
    a, b = _numbers(latest), _numbers(current)
    return bool(a and b and a > b)


def _fetch_latest() -> str | None:
    try:
        response = httpx.get(PYPI_URL, timeout=5, follow_redirects=True)
        response.raise_for_status()
        latest = response.json()["info"]["version"]
    except Exception:  # noqa: BLE001 — a failed check must never surface
        return None
    return latest if isinstance(latest, str) and _numbers(latest) else None


def status() -> dict:
    """What is known right now, from disk. Never touches the network."""
    state = _read_state()
    latest = state.get("latest")
    installed = installed_version()
    settings = get_settings()
    # An old failure says nothing about a newer version, or once install is off.
    failed = settings["auto_update"] and state.get("attempted") == latest
    return {
        **settings,
        "running": RUNNING_VERSION,
        "installed": installed,
        "latest": latest,
        "update_available": is_newer(latest, installed),
        "restart_needed": is_newer(installed, RUNNING_VERSION),
        "checked_at": state.get("checked_at"),
        "install_error": state.get("install_error") if failed else None,
        "installs_itself": settings["auto_update"] and _can_install(),
        "notes_url": NOTES_URL,
        "command": UPGRADE_COMMAND,
    }


def pending() -> dict | None:
    """The update to tell the user about, or None."""
    now = status()
    if now["restart_needed"] or (now["update_check"] and now["update_available"]):
        return now
    return None


def message(info: dict) -> str:
    if info["restart_needed"]:
        return (f"Loci {info['installed']} is installed. Restart your agent to use it. "
                f"What changed: {info['notes_url']}")
    head = f"Loci {info['latest']} is available (you have {info['installed']}). "
    tail = f"What changed: {info['notes_url']}"
    by_hand = f"run `{info['command']}` and restart your agent. "
    if info["install_error"]:
        return f"{head}The automatic install failed ({info['install_error']}). To update, {by_hand}{tail}"
    if info.get("installs_itself"):
        return (f"{head}It installs once every Loci process has closed, including the web app. "
                f"To do it now, {by_hand}{tail}")
    return f"{head}To update, {by_hand}{tail}"


def check(force: bool = False, install: bool = True) -> dict:
    """Ask PyPI if a day has passed (or `force`), then install if the user chose that."""
    with _lock:
        state = _read_state()
        checked = state.get("checked_at")
        due = not isinstance(checked, (int, float)) or not 0 <= time.time() - checked < INTERVAL_SECONDS
        reached = True
        if _env_off():
            return {**status(), "reached_pypi": False}
        if force or (get_settings()["update_check"] and due):
            latest = _fetch_latest()
            reached = latest is not None
            # Stamped on failure too, so an offline computer is not asked on every call.
            _write_state(checked_at=time.time(), **({"latest": latest} if latest else {}))
        if install:
            _maybe_install()      # tries each version once, however it was found
        return {**status(), "reached_pypi": reached}


def _uv_tool_dir() -> Path | None:
    """The uv tools directory holding this install, or None for any other kind."""
    prefix = Path(sys.prefix)
    return prefix.parent if (prefix / "uv-receipt.toml").is_file() else None


def _find_uv() -> str | None:
    """uv, also where a desktop app's short PATH would miss it."""
    home = Path.home()
    for candidate in (shutil.which("uv"), home / ".local/bin/uv", home / ".cargo/bin/uv",
                      Path("/opt/homebrew/bin/uv"), Path("/usr/local/bin/uv")):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def _can_install() -> bool:
    """Only a uv tool install, and not on Windows, where files in use are locked."""
    return sys.platform != "win32" and _uv_tool_dir() is not None and _find_uv() is not None


def _download(latest: str) -> None:
    """Fill uv's cache with the new version. A failure only makes the install slower."""
    try:
        subprocess.run(
            [_find_uv(), "tool", "run", "--python", sys._base_executable,     # the same wheels
             "--from", f"loci-vault=={latest}", "python", "-c", "pass"],       # without running Loci
            capture_output=True, stdin=subprocess.DEVNULL, timeout=600, cwd=config_path().parent,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _maybe_install() -> None:
    """Try a new version once a day until it is in, only while no Loci runs."""
    info = status()
    if not (info["update_check"] and info["auto_update"] and info["update_available"]) or not _can_install():
        return
    state = _read_state()
    when = state.get("attempted_at")
    if (state.get("attempted") == info["latest"] and isinstance(when, (int, float))
            and 0 <= time.time() - when < INTERVAL_SECONDS):
        return
    _download(info["latest"])       # before the lock, so the swap itself takes seconds
    lock = update_lock.acquire(exclusive=True)
    if lock is None:
        return                      # something is running: the next close tries again
    try:
        _write_state(attempted=info["latest"], attempted_at=time.time(), install_error=None)
        try:
            result = subprocess.run(
                [_find_uv(), "tool", "upgrade", "loci-vault"], capture_output=True, text=True,
                stdin=subprocess.DEVNULL, timeout=600,
                env={**os.environ, "UV_TOOL_DIR": str(_uv_tool_dir())},
            )
            error = None if result.returncode == 0 else result.stderr.strip()[-300:]
            if error is None and is_newer(info["latest"], installed_version()):
                error = "uv reported success but changed nothing; the version may be pinned"
        except (OSError, subprocess.SubprocessError) as e:
            error = str(e)[-300:]
        _write_state(install_error=error)
    finally:
        lock.close()


def _check_quietly() -> None:
    try:
        check(install=False)
    except Exception:  # noqa: BLE001 — must not disturb the server
        pass


def _cancel_timer() -> None:
    global _timer
    if _timer is not None:
        _timer.cancel()
        _timer = None


def _arm_timer() -> None:
    global _timer
    _cancel_timer()
    _timer = threading.Timer(IDLE_SECONDS, _check_quietly)
    _timer.daemon = True
    _timer.start()


def keep_checking() -> None:
    """For the web app, which makes no tool calls: check now and once a day."""
    def run() -> None:
        while True:
            _check_quietly()
            time.sleep(INTERVAL_SECONDS)

    threading.Thread(target=run, name="loci-update-check", daemon=True).start()


def watch(tool_manager) -> None:
    """Called once by the MCP server at start-up: check only between tasks."""
    original = tool_manager.call_tool

    async def call_tool(*args, **kwargs):
        global _calls_in_flight
        _calls_in_flight += 1
        _cancel_timer()
        try:
            return await original(*args, **kwargs)
        finally:
            _calls_in_flight -= 1
            if not _calls_in_flight:
                _arm_timer()

    tool_manager.call_tool = call_tool
    _arm_timer()

    # A client may end the server with SIGTERM instead of closing its input.
    if sys.platform != "win32" and threading.current_thread() is threading.main_thread():
        previous = signal.getsignal(signal.SIGTERM)

        def on_term(signum, frame):
            after_session()
            signal.signal(signum, previous if previous is not None else signal.SIG_DFL)
            os.kill(os.getpid(), signum)

        signal.signal(signal.SIGTERM, on_term)


def after_session() -> None:
    """The agent closed the server: hand the check and install to a process
    that outlives it, so closing is not delayed."""
    _cancel_timer()
    update_lock.release()           # or the new process would find this one running
    if not get_settings()["update_check"]:
        return
    # No window, not "detached": a venv launcher with no console opens a visible one on Windows.
    detach = ({"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
              if sys.platform == "win32" else {"start_new_session": True})
    home = config_path().parent
    try:
        home.mkdir(parents=True, exist_ok=True)
        # -I and a directory of our own: `-m` would otherwise import from whatever
        # folder the agent was working in.
        subprocess.Popen(
            [sys.executable, "-I", "-m", "loci.tools.update_check"], cwd=home,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach,
        )
    except OSError:
        pass


if __name__ == "__main__":  # pragma: no cover — the detached process of after_session
    check()
