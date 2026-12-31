"""
Check PyPI for a newer Loci, and optionally install it.

Two settings in config.yml, both per computer: `update_check` (default on) and
`auto_update` (default off). LOCI_UPDATE_CHECK=off also turns the check off.
The check is one GET of public package metadata, at most once a day. It sends
nothing about the user or the vault, and every failure (offline, proxy, bad
answer) is silent.

Neither step may get in the way of work. A running server checks only after it
has been idle for a while. When the agent closes the server, a detached process
does a due check and, if the user chose it, the install, and only while no other
Loci is running. Nothing is installed under a live process.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import httpx
import yaml

from loci.tools.vault_init import config_path

PYPI_URL = "https://pypi.org/pypi/loci-vault/json"
NOTES_URL = "https://github.com/gked/loci/releases"
UPGRADE_COMMAND = "uv tool upgrade loci-vault"
INTERVAL_SECONDS = 24 * 60 * 60
STATE_FILENAME = "update-state.json"
RUNNING_DIRNAME = "running"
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

_lock = threading.Lock()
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


def _write_state(**changes) -> None:
    try:
        _state_path().parent.mkdir(parents=True, exist_ok=True)
        _state_path().write_text(json.dumps({**_read_state(), **changes}), encoding="utf-8")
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


def get_settings() -> dict:
    config = _read_config()
    check = _flag(config, "update_check")
    if os.environ.get("LOCI_UPDATE_CHECK", "").strip().lower() in ("off", "false", "no", "0"):
        check = False
    return {"update_check": check, "auto_update": _flag(config, "auto_update")}


def set_settings(update_check: bool | None = None, auto_update: bool | None = None) -> dict:
    """Change either setting, keeping every other key in config.yml."""
    path = config_path()
    config: dict = {}
    if path.exists():
        # A file that cannot be read is left alone: it holds the vault path and token.
        config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(config, dict):
            raise ValueError(f"{path} is not a YAML mapping, so it was left unchanged.")
    for key, value in (("update_check", update_check), ("auto_update", auto_update)):
        if value is not None:
            config[key] = bool(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return get_settings()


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
    return {
        **get_settings(),
        "running": RUNNING_VERSION,
        "installed": installed,
        "latest": latest,
        "update_available": is_newer(latest, installed),
        "restart_needed": is_newer(installed, RUNNING_VERSION),
        "checked_at": state.get("checked_at"),
        "install_error": state.get("install_error"),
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
    text = (f"Loci {info['latest']} is available (you have {info['installed']}). "
            f"To update, run `{info['command']}` and restart your agent. What changed: {info['notes_url']}")
    if info["install_error"]:
        text += f" The automatic install failed: {info['install_error']}"
    return text


def check(force: bool = False, install: bool = True) -> dict:
    """Ask PyPI if a day has passed (or `force`), then install if the user chose that."""
    with _lock:
        state = _read_state()
        checked = state.get("checked_at")
        due = not isinstance(checked, (int, float)) or not 0 <= time.time() - checked < INTERVAL_SECONDS
        reached = True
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


def _running_dir() -> Path:
    return config_path().parent / RUNNING_DIRNAME


def mark_running() -> None:
    """Record that this Loci process is up, so nothing is installed under it."""
    marker = _running_dir() / str(os.getpid())
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        return
    atexit.register(marker.unlink, missing_ok=True)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)          # POSIX only: this is never reached on Windows
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _others_running() -> bool:
    for marker in _running_dir().glob("*"):
        if not marker.name.isdigit() or int(marker.name) == os.getpid():
            continue
        if _alive(int(marker.name)):
            return True
        marker.unlink(missing_ok=True)      # left by a process that was killed
    return False


def _maybe_install() -> None:
    """One attempt per new version: only for a uv tool install, not on Windows
    (the program's files may be locked), and only while no other Loci runs."""
    info = status()
    if not (info["update_check"] and info["auto_update"] and info["update_available"]):
        return
    tool_dir, uv = _uv_tool_dir(), _find_uv()
    if sys.platform == "win32" or tool_dir is None or uv is None or _others_running():
        return
    if _read_state().get("attempted") == info["latest"]:
        return
    _write_state(attempted=info["latest"], install_error=None)
    try:
        result = subprocess.run(
            [uv, "tool", "upgrade", "loci-vault"], capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=600, env={**os.environ, "UV_TOOL_DIR": str(tool_dir)},
        )
        error = None if result.returncode == 0 else result.stderr.strip()[-300:]
    except (OSError, subprocess.SubprocessError) as e:
        error = str(e)[-300:]
    _write_state(install_error=error)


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


def watch(tool_manager) -> None:
    """Called once by the MCP server at start-up: check only between tasks."""
    mark_running()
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


def after_session() -> None:
    """The agent closed the server: hand the check and install to a process
    that outlives it, so closing is not delayed."""
    _cancel_timer()
    if not get_settings()["update_check"]:
        return
    detach = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
              if sys.platform == "win32" else {"start_new_session": True})
    try:
        (_running_dir() / str(os.getpid())).unlink(missing_ok=True)
        subprocess.Popen(
            [sys.executable, "-m", "loci.tools.update_check"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach,
        )
    except OSError:
        pass


if __name__ == "__main__":  # pragma: no cover — the detached process of after_session
    check()
