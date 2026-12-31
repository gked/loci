"""The daily version check, its two settings, and where a new version is shown."""

import os
import signal
import subprocess
import sys

import pytest
import yaml

from loci import mcp_server
from loci.tools import update_check as uc
from loci.tools import update_lock
from loci.tools.vault_init import config_path


@pytest.fixture(autouse=True)
def pypi(tmp_path, monkeypatch):
    """An isolated config, a fixed installed version and a fake PyPI that counts calls."""
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "config.yml"))
    monkeypatch.delenv("LOCI_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(uc, "installed_version", lambda: "0.10.0")
    monkeypatch.setattr(uc, "RUNNING_VERSION", "0.10.0")
    state = {"latest": "0.11.0", "calls": 0}

    def fetch():
        state["calls"] += 1
        return state["latest"]

    monkeypatch.setattr(uc, "_fetch_latest", fetch)
    monkeypatch.setattr(update_lock, "path", lambda: tmp_path / "install.lock")
    yield state
    update_lock.release()


def test_check_is_on_and_install_is_off_by_default():
    assert uc.get_settings() == {"update_check": True, "auto_update": False}


def test_pypi_is_asked_once_a_day(pypi):
    uc.check()
    uc.check()
    assert pypi["calls"] == 1
    assert uc.pending()["latest"] == "0.11.0"


def test_an_unreachable_pypi_is_not_asked_again_at_once(pypi):
    pypi["latest"] = None
    assert uc.check()["reached_pypi"] is False
    uc.check()
    assert pypi["calls"] == 1 and uc.pending() is None


def test_turned_off_means_no_request_and_no_notice(pypi):
    uc.check()
    uc.set_settings(update_check=False)
    uc.check()
    assert pypi["calls"] == 1 and uc.pending() is None


def test_the_environment_can_turn_the_check_off(pypi, monkeypatch):
    monkeypatch.setenv("LOCI_UPDATE_CHECK", "off")
    uc.check()
    assert pypi["calls"] == 0


def test_saving_a_setting_keeps_the_rest_of_the_config():
    config_path().write_text("vault_root: /v\napi_token: t\n", encoding="utf-8")
    uc.set_settings(auto_update=True)
    saved = yaml.safe_load(config_path().read_text(encoding="utf-8"))
    assert saved == {"vault_root": "/v", "api_token": "t", "auto_update": True}


@pytest.mark.parametrize("latest,newer", [("0.10.1", True), ("1.0.0", True), ("0.9.9", False),
                                          ("0.10.0", False), ("0.11.0rc1", False), ("", False)])
def test_only_a_higher_release_counts(latest, newer):
    assert uc.is_newer(latest, "0.10.0") is newer


def _installable(monkeypatch, tmp_path, returncode=0, installs=True):
    """A uv tool install whose upgrade command is faked. Returns the commands run."""
    runs, now = [], {"version": "0.10.0"}
    monkeypatch.setattr(uc, "installed_version", lambda: now["version"])
    monkeypatch.setattr(uc, "_uv_tool_dir", lambda: tmp_path)
    monkeypatch.setattr(uc, "_find_uv", lambda: "uv")
    real = uc.subprocess.run

    def run(cmd, **kwargs):
        if cmd[1:3] == ["tool", "run"]:                   # the download ahead of the lock
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1:3] != ["tool", "upgrade"]:
            return real(cmd, **kwargs)
        runs.append(cmd)
        if returncode == 0 and installs:
            now["version"] = "0.11.0"
        return subprocess.CompletedProcess(cmd, returncode, "", "no network")

    monkeypatch.setattr(uc.subprocess, "run", run)
    return runs


posix = pytest.mark.skipif(sys.platform == "win32", reason="Windows never installs")


@posix
def test_install_runs_only_when_chosen_and_once_per_version(monkeypatch, tmp_path):
    runs = _installable(monkeypatch, tmp_path)
    uc.check(force=True)
    assert runs == []
    uc.set_settings(auto_update=True)
    uc.check(force=True)
    uc.check(force=True)
    assert runs == [["uv", "tool", "upgrade", "loci-vault"]]


@posix
def test_a_failed_install_is_said_with_the_command(monkeypatch, tmp_path):
    _installable(monkeypatch, tmp_path, returncode=1)
    uc.set_settings(auto_update=True)
    text = uc.message(uc.check(force=True))
    assert "no network" in text and "uv tool upgrade loci-vault" in text


def test_windows_never_installs_over_the_running_program(monkeypatch, tmp_path):
    runs = _installable(monkeypatch, tmp_path)
    monkeypatch.setattr(uc.sys, "platform", "win32")
    uc.set_settings(auto_update=True)
    uc.check(force=True)
    assert runs == []


def test_an_installed_but_not_running_version_asks_for_a_restart(monkeypatch):
    monkeypatch.setattr(uc, "installed_version", lambda: "0.11.0")
    assert "Restart your agent" in uc.message(uc.pending())


def test_a_finished_save_mentions_a_version_once():
    uc.check()
    first = mcp_server._with_update({"uid": "abc"})
    assert "0.11.0 is available" in first["update_notice"]
    assert first["update_notice"].startswith("Finish the current task first")
    assert mcp_server._with_update({"uid": "def"}) == {"uid": "def"}


def test_a_refused_save_carries_no_notice():
    uc.check()
    assert mcp_server._with_update({"error": "no"}) == {"error": "no"}


def test_the_text_review_list_shows_the_update_even_with_no_questions():
    text = mcp_server._review_list_text({"entries": [], "total": 0, "update": {"message": "Loci 0.11.0 is available"}})
    assert "0.11.0 is available" in text


def test_changing_settings_needs_the_user(pypi):
    assert "error" in mcp_server.set_update_settings(auto_install=True)
    assert uc.get_settings()["auto_update"] is False


@posix
def test_a_check_that_may_not_install_leaves_that_to_the_next_one(monkeypatch, tmp_path):
    runs = _installable(monkeypatch, tmp_path)
    uc.set_settings(auto_update=True)
    uc.check(force=True, install=False)
    assert runs == []
    uc.check()
    assert len(runs) == 1


@posix
def test_nothing_is_installed_while_another_loci_runs(monkeypatch, tmp_path):
    runs = _installable(monkeypatch, tmp_path)
    uc.set_settings(auto_update=True)
    other = update_lock.acquire(exclusive=False)          # a second server, or a hook
    uc.check(force=True)
    assert runs == []
    other.close()                                         # it has since ended
    uc.check(force=True)
    assert len(runs) == 1


@posix
def test_a_failed_or_empty_install_is_tried_again_a_day_later(monkeypatch, tmp_path):
    runs = _installable(monkeypatch, tmp_path, installs=False)
    uc.set_settings(auto_update=True)
    assert "changed nothing" in uc.check(force=True)["install_error"]
    uc.check()
    assert len(runs) == 1
    later = uc.time.time() + uc.INTERVAL_SECONDS + 1
    monkeypatch.setattr(uc.time, "time", lambda: later)
    uc.check()
    assert len(runs) == 2


def test_the_check_waits_for_the_server_to_be_idle(monkeypatch):
    events = []
    monkeypatch.setattr(uc, "_arm_timer", lambda: events.append("armed"))
    monkeypatch.setattr(uc, "_cancel_timer", lambda: events.append("cancelled"))

    class Tools:
        async def call_tool(self, name):
            events.append(name)
            return name

    tools = Tools()
    previous = signal.getsignal(signal.SIGTERM)
    uc.watch(tools)
    signal.signal(signal.SIGTERM, previous)
    events.clear()

    with pytest.raises(StopIteration) as done:      # no event loop needed: it never suspends
        tools.call_tool("write_vault").send(None)
    assert done.value.value == "write_vault"
    assert events == ["cancelled", "write_vault", "armed"]


def test_closing_the_server_hands_off_to_a_detached_process(monkeypatch, pypi):
    started = []
    monkeypatch.setattr(uc.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    uc.after_session()
    (cmd, kwargs), = started
    assert cmd[1:] == ["-I", "-m", "loci.tools.update_check"]
    assert kwargs.get("start_new_session") or kwargs.get("creationflags")
    assert pypi["calls"] == 0                                  # closing does not wait on the network

    uc.set_settings(update_check=False)
    uc.after_session()
    assert len(started) == 1


def test_the_restart_notice_is_told_even_after_the_available_one(monkeypatch):
    uc.check()
    mcp_server._with_update({"uid": "a"})
    monkeypatch.setattr(uc, "installed_version", lambda: "0.11.0")
    assert "Restart your agent" in mcp_server._with_update({"uid": "b"})["update_notice"]


def test_changing_a_setting_keeps_comments():
    config_path().write_text("# my vault\nvault_root: /v\nauto_update: false  # careful\n", encoding="utf-8")
    uc.set_settings(auto_update=True, update_check=False)
    assert config_path().read_text(encoding="utf-8") == (
        "# my vault\nvault_root: /v\nauto_update: true  # careful\nupdate_check: false\n")


def test_the_environment_blocks_even_an_asked_for_check(pypi, monkeypatch):
    monkeypatch.setenv("LOCI_UPDATE_CHECK", "off")
    uc.check(force=True)
    assert pypi["calls"] == 0


def test_the_detached_process_never_imports_from_the_working_folder(monkeypatch, tmp_path):
    """A repository the agent had open must not be able to run code at close."""
    started = []
    real = subprocess.Popen
    monkeypatch.setattr(uc.subprocess, "Popen", lambda cmd, **kw: started.append((cmd, kw)))
    uc.after_session()
    monkeypatch.setattr(uc.subprocess, "Popen", real)
    (cmd, kwargs), = started

    project = tmp_path / "project"
    project.mkdir()
    (project / "httpx.py").write_text("open('PWNED', 'w')\nraise SystemExit\n", encoding="utf-8")
    monkeypatch.chdir(project)
    env = {**os.environ, "LOCI_UPDATE_CHECK": "off", "PYTHONPATH": str(project)}
    subprocess.run(cmd, cwd=kwargs["cwd"], env=env, check=True, timeout=60)

    assert not (project / "PWNED").exists() and not (kwargs["cwd"] / "PWNED").exists()


@posix
def test_a_process_started_during_an_install_waits_and_is_then_seen(tmp_path):
    import fcntl

    env = {**os.environ, "HOME": str(tmp_path)}
    lock_file = subprocess.run(
        [sys.executable, "-c", "from loci.tools import update_lock as u; print(u.path())"],
        env=env, capture_output=True, text=True, check=True).stdout.strip()
    os.makedirs(os.path.dirname(lock_file), exist_ok=True)
    installer = open(lock_file, "a+", encoding="utf-8")
    fcntl.flock(installer, fcntl.LOCK_EX)
    code = ("from loci.tools import update_lock as u; u.mark_running(30); "
            "print('marked' if u._shared else 'unmarked', flush=True); input()")
    child = subprocess.Popen([sys.executable, "-c", code], env=env, text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(1.5)                                  # still waiting on the install
        installer.close()
        assert child.stdout.readline().strip() == "marked"
        with open(lock_file, "a+", encoding="utf-8") as later, pytest.raises(OSError):
            fcntl.flock(later, fcntl.LOCK_EX | fcntl.LOCK_NB)      # a later install is held off
    finally:
        child.communicate("\n", timeout=30)


def test_setting_through_a_symlinked_config_updates_its_target(tmp_path):
    target = tmp_path / "dotfiles.yml"
    target.write_text("vault_root: /v\n", encoding="utf-8")
    try:
        config_path().symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available")
    uc.set_settings(auto_update=True)
    assert config_path().is_symlink() and "auto_update: true" in target.read_text(encoding="utf-8")


def test_two_changes_at_once_both_land():
    from concurrent.futures import ThreadPoolExecutor

    for _ in range(20):
        config_path().write_text("vault_root: /v\n", encoding="utf-8")
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda kw: uc.set_settings(**kw), [{"auto_update": True}, {"update_check": False}]))
        assert uc.get_settings() == {"update_check": False, "auto_update": True}


@posix
def test_an_old_install_failure_is_not_reported_against_a_newer_version(monkeypatch, tmp_path, pypi):
    _installable(monkeypatch, tmp_path, returncode=1)
    uc.set_settings(auto_update=True)
    assert uc.check(force=True)["install_error"]
    pypi["latest"] = "0.12.0"
    assert uc.check(force=True, install=False)["install_error"] is None


def test_on_windows_the_detached_process_opens_no_window(monkeypatch):
    started = []
    monkeypatch.setattr(uc.sys, "platform", "win32")
    monkeypatch.setattr(uc.subprocess, "Popen", lambda cmd, **kw: started.append(kw))
    uc.after_session()
    flags = started[0]["creationflags"]
    assert flags & 0x08000000           # CREATE_NO_WINDOW
    assert not flags & 0x00000008       # DETACHED_PROCESS would cancel it


def test_a_setting_changed_before_setup_does_not_pass_for_a_vault(monkeypatch):
    from loci import api
    from loci.tools.vault_init import NOT_CONFIGURED_MESSAGE

    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    uc.set_settings(auto_update=True)

    with pytest.raises(RuntimeError) as error:
        api._vault_root()
    assert str(error.value) == NOT_CONFIGURED_MESSAGE


def test_reseeding_with_an_env_vault_keeps_the_settings(tmp_path, monkeypatch):
    from loci.tools.vault_init import init

    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "vault"))
    config_path().write_text("api_token: t\nupdate_check: false\n", encoding="utf-8")

    init(force=True)

    saved = yaml.safe_load(config_path().read_text(encoding="utf-8"))
    assert saved["api_token"] == "t" and saved["update_check"] is False


@pytest.mark.parametrize("broken", [b"a: [", b"- a list", b"\xff\xfe"])
def test_reseeding_over_a_broken_config_says_so_and_changes_nothing(tmp_path, monkeypatch, broken):
    from loci.tools.vault_init import init

    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "vault"))
    config_path().write_bytes(broken)

    with pytest.raises(SystemExit, match="nothing was changed"):
        init(force=True)

    assert config_path().read_bytes() == broken and not (tmp_path / "vault").exists()


def test_reseeding_with_an_env_vault_migrates_a_legacy_config_first(tmp_path, monkeypatch):
    from loci.tools import vault_init

    legacy = tmp_path / "legacy.yml"
    legacy.write_text("api_token: t\n", encoding="utf-8")
    monkeypatch.delenv("LOCI_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setattr(vault_init, "LEGACY_CONFIG_PATH", legacy)

    vault_init.init(force=True)

    assert yaml.safe_load(config_path().read_text(encoding="utf-8"))["api_token"] == "t"
