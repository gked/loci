"""
Vault change history: every API write is one commit in the history store at
vault_root/.loci/history, a Git-format repository that dulwich reads and writes.
"""

import contextlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path

import pytest
from dulwich.diff_tree import tree_changes
from dulwich.object_store import tree_lookup_path
from dulwich.repo import Repo

from loci import api
from loci.tools import nx_graph, vault_history
from loci.tools.vault_init import config_path


@pytest.fixture(autouse=True)
def history_on(monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")
    vault_history.set_source("api")
    vault_history._stat_cache.clear()
    vault_history._last_error.clear()
    vault_history._last_walk.clear()
    yield
    vault_history.set_source("api")   # a test that names another channel must not leak it


def save(title):
    return api.save(
        type="document", title=title, body="hello",
        extra_fields={"status": "draft", "subtype": "note"},
    )


def repo(vault):
    return Repo(str(vault_history.history_dir(vault)))


def tip(r):
    """This computer's newest commit. HEAD names the legacy `main`, which no write moves."""
    return r.refs[vault_history.own_ref()]


def ref_lock(vault):
    return vault_history.history_dir(vault) / (vault_history.own_ref().decode() + ".lock")


def commits(vault):
    """Every commit, newest first."""
    r = repo(vault)
    return [e.commit for e in r.get_walker(include=[tip(r)])]


def log(vault):
    """'author|subject' for every commit, newest first."""
    return [
        f"{c.author.partition(b' <')[0].decode()}|{c.message.decode().splitlines()[0]}"
        for c in commits(vault)
    ]


def subjects(vault):
    return [line.split("|", 1)[1] for line in log(vault)]


def files_changed(vault, commit):
    r = repo(vault)
    parent_tree = r[commit.parents[0]].tree if commit.parents else None
    return sorted(
        (c.new or c.old).path.decode() for c in tree_changes(r.object_store, parent_tree, commit.tree)
    )


def blob_at(vault, commit, rel):
    r = repo(vault)
    _, sha = tree_lookup_path(r.object_store.__getitem__, commit.tree, rel.encode())
    return r[sha].data.decode()


def in_head(vault, rel):
    r = repo(vault)
    try:
        tree_lookup_path(r.object_store.__getitem__, r[tip(r)].tree, rel.encode())
        return True
    except KeyError:
        return False


def rel(vault, saved):
    return str(Path(saved["path"]).relative_to(vault))


def test_first_write_creates_the_store_with_a_baseline(tmp_vault):
    save("History One")
    assert vault_history.history_dir(tmp_vault).is_dir()
    assert not (tmp_vault / ".git").exists()
    assert not (tmp_vault / ".gitignore").exists()
    assert subjects(tmp_vault)[0].startswith("Add document: History One")
    assert subjects(tmp_vault)[-1].startswith("Baseline")


def test_history_needs_no_git_command(tmp_vault, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))     # an empty directory: no git on the PATH
    assert shutil.which("git") is None
    result = save("History One")
    assert result["uid"]
    assert subjects(tmp_vault)[0].startswith("Add document: History One")


def test_save_commits_only_the_written_file(tmp_vault):
    save("History One")
    (tmp_vault / "stray.md").write_text("not written by loci")
    result = save("History Two")
    assert files_changed(tmp_vault, commits(tmp_vault)[0]) == [rel(tmp_vault, result)]


def test_changes_made_outside_loci_get_their_own_commit(tmp_vault):
    first = save("History One")
    (tmp_vault / "stray.md").write_text("made by hand")
    edited = tmp_vault / rel(tmp_vault, first)
    edited.write_text(edited.read_text(encoding="utf-8") + "\nhand edit\n", encoding="utf-8")
    save("History Two")
    assert subjects(tmp_vault)[1] == "Changes made outside Loci"
    assert files_changed(tmp_vault, commits(tmp_vault)[1]) == sorted(["stray.md", rel(tmp_vault, first)])
    assert "hand edit" in blob_at(tmp_vault, commits(tmp_vault)[1], rel(tmp_vault, first))


def test_no_outside_commit_when_nothing_changed_outside(tmp_vault):
    save("History One")
    save("History Two")
    assert "Changes made outside Loci" not in subjects(tmp_vault)


def test_what_is_in_the_vault_before_the_first_write_is_the_baseline(tmp_vault):
    (tmp_vault / "old-note.md").write_text("from before")
    save("History One")
    baseline = commits(tmp_vault)[-1]
    assert baseline.message.decode().startswith("Baseline")
    assert blob_at(tmp_vault, baseline, "old-note.md") == "from before"
    assert files_changed(tmp_vault, commits(tmp_vault)[0]) != []


def test_patch_commit_shows_the_change(tmp_vault):
    saved = save("History One")
    api.patch(saved["uid"], {"summary": "A new summary"})
    newest, previous = commits(tmp_vault)[0], commits(tmp_vault)[1]
    assert subjects(tmp_vault)[0].startswith("Update History One")
    assert "summary: A new summary" in blob_at(tmp_vault, newest, rel(tmp_vault, saved))
    assert "summary: A new summary" not in blob_at(tmp_vault, previous, rel(tmp_vault, saved))


def test_delete_is_committed(tmp_vault):
    saved = save("History One")
    api.delete(saved["uid"])
    assert subjects(tmp_vault)[0].startswith("Delete History One")
    assert not in_head(tmp_vault, rel(tmp_vault, saved))


def test_default_author_is_loci_and_source_is_a_trailer(tmp_vault):
    save("History One")
    assert log(tmp_vault)[0].startswith("loci|")
    assert "Source: api" in commits(tmp_vault)[0].message.decode()
    vault_history.set_source("mcp")
    save("History Two")
    assert "Source: mcp" in commits(tmp_vault)[0].message.decode()


def test_caller_can_name_the_author(tmp_vault):
    path = tmp_vault / "note.md"
    path.write_text("x")
    assert vault_history.record(
        tmp_vault, "Edit note", [path], author="Ada <ada@example.com>"
    )
    assert log(tmp_vault)[0] == "Ada|Edit note"


def test_history_lists_commits_for_one_file(tmp_vault):
    saved = save("History One")
    api.patch(saved["uid"], {"summary": "changed"})
    entries = vault_history.history(tmp_vault, saved["path"])
    assert [e["subject"].split(" ")[0] for e in entries] == ["Update", "Add"]
    assert entries[0]["author"] == "loci"


def test_history_of_a_deleted_file_is_still_listed(tmp_vault):
    saved = save("History One")
    api.delete(saved["uid"])
    assert [e["subject"].split(" ")[0] for e in vault_history.history(tmp_vault, saved["path"])] == [
        "Delete", "Add",
    ]


def test_unchanged_patch_makes_no_extra_commit(tmp_vault):
    saved = save("History One")
    before = len(log(tmp_vault))
    assert vault_history.record(tmp_vault, "No change", [saved["path"]]) is None
    assert len(log(tmp_vault)) == before


def test_meta_and_overlay_writes_are_committed(tmp_vault):
    api.write_meta("tag-dictionary", "# tags\n")
    assert subjects(tmp_vault)[0] == "Update meta: tag-dictionary"


def test_assets_outside_the_vault_are_never_committed(tmp_vault):
    outside = tmp_vault.parent / "assets" / "x.bin"
    outside.parent.mkdir()
    outside.write_bytes(b"\0")
    assert vault_history.record(tmp_vault, "asset", [outside]) is None


def test_disabled_by_env(tmp_vault, monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")
    save("History One")
    assert not vault_history.history_dir(tmp_vault).exists()


def test_a_failure_does_not_fail_the_write(tmp_vault, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk is read-only")
    monkeypatch.setattr(vault_history, "_commit", boom)
    result = save("History One")
    assert result["uid"]
    assert (tmp_vault / rel(tmp_vault, result)).is_file()


def test_delete_as_the_first_history_write_keeps_the_content(tmp_vault, monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")
    saved = save("Doomed")                       # history is off: the store does not exist yet
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")
    api.delete(saved["uid"])
    assert subjects(tmp_vault)[0].startswith("Delete Doomed")
    assert subjects(tmp_vault)[1].startswith("Baseline")
    assert "hello" in blob_at(tmp_vault, commits(tmp_vault)[1], rel(tmp_vault, saved))


def test_delete_keeps_an_edit_made_outside_loci(tmp_vault):
    saved = save("Edited")
    path = Path(saved["path"])
    path.write_text(path.read_text(encoding="utf-8") + "\nhand edit\n", encoding="utf-8")
    api.delete(saved["uid"])
    assert "hand edit" in blob_at(tmp_vault, commits(tmp_vault)[1], rel(tmp_vault, saved))


def test_delete_of_an_up_to_date_file_adds_no_snapshot(tmp_vault):
    saved = save("Clean")
    before = len(commits(tmp_vault))
    api.delete(saved["uid"])
    assert len(commits(tmp_vault)) == before + 1


def test_an_interrupted_first_write_is_rebuilt_on_the_next_one(tmp_vault, monkeypatch):
    real = vault_history._commit
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("interrupted")
        return real(*args, **kwargs)

    monkeypatch.setattr(vault_history, "_commit", flaky)
    first = save("History One")                  # the baseline fails; the write still succeeds
    assert first["uid"]
    assert vault_history.is_repo(tmp_vault)      # the store exists but has no commits
    second = save("History Two")
    assert subjects(tmp_vault)[-1].startswith("Baseline")
    assert in_head(tmp_vault, rel(tmp_vault, first))
    assert files_changed(tmp_vault, commits(tmp_vault)[0]) == [rel(tmp_vault, second)]


def test_a_held_branch_lock_is_retried(tmp_vault, monkeypatch):
    save("History One")
    lock = ref_lock(tmp_vault)
    lock.write_text("")
    monkeypatch.setattr(vault_history.time, "sleep", lambda s: lock.unlink(missing_ok=True))
    save("History Two")
    assert subjects(tmp_vault)[0].startswith("Add document: History Two")


def test_a_lock_that_never_clears_is_logged_and_the_write_still_succeeds(tmp_vault, monkeypatch, caplog):
    save("History One")
    lock = ref_lock(tmp_vault)
    lock.write_text("")
    monkeypatch.setattr(vault_history.time, "sleep", lambda s: None)
    with caplog.at_level(logging.WARNING):
        result = save("History Two")
    assert result["uid"]
    assert ref_lock(tmp_vault).name in caplog.text and "delete that file" in caplog.text
    assert subjects(tmp_vault)[0].startswith("Add document: History One")
    assert vault_history.status(tmp_vault)["state"] == "error"


def test_a_write_left_out_by_a_lost_race_is_recorded_by_the_next_one(tmp_vault):
    save("History One")
    errors = []

    def writer(n):
        try:
            for i in range(4):
                path = tmp_vault / f"race-{n}-{i}.md"
                path.write_text(f"{n}-{i}")
                vault_history.record(tmp_vault, f"Add race {n}-{i}", [path])
        except Exception as e:                    # record never raises
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    last = tmp_vault / "last.md"
    last.write_text("last")
    assert vault_history.record(tmp_vault, "Add last", [last])
    for n in range(2):
        for i in range(4):
            assert in_head(tmp_vault, f"race-{n}-{i}.md")


def test_a_git_repository_in_the_vault_is_never_touched(tmp_vault):
    user = Repo.init(str(tmp_vault))
    (tmp_vault / ".git" / "note.txt").write_text("the user's own file")
    save("History One")
    save("History Two")
    assert user.refs.as_dict() == {}              # no commit was made in the user's repository
    assert not in_head(tmp_vault, ".git/note.txt")
    assert not in_head(tmp_vault, ".git/HEAD")


def test_litter_and_the_store_itself_are_never_recorded(tmp_vault):
    for name in (".DS_Store", "draft.swp", "notes~", ".#lock", "scratch.tmp"):
        (tmp_vault / name).write_text("x")
    save("History One")
    for name in (".DS_Store", "draft.swp", "notes~", ".#lock", "scratch.tmp"):
        assert not in_head(tmp_vault, name)
    assert not any(
        key.startswith(b".loci/") for key in vault_history._head(repo(tmp_vault))[1]
    )
    assert vault_history.record(tmp_vault, "swap", [tmp_vault / "draft.swp"]) is None


@pytest.mark.skipif(sys.platform == "win32", reason="NTFS cannot hold a * in a file name")
def test_a_glob_in_a_filename_commits_only_that_file(tmp_vault):
    save("History One")
    (tmp_vault / "Q1 notes.md").write_text("a")
    (tmp_vault / "Q2 notes.md").write_text("b")
    star = tmp_vault / "Q* notes.md"
    star.write_text("c")
    assert vault_history.record(tmp_vault, "Add star", [star])
    assert files_changed(tmp_vault, commits(tmp_vault)[0]) == ["Q* notes.md"]


def test_a_non_latin_title_survives_the_round_trip(tmp_vault):
    saved = save("Привет мир")
    subject = vault_history.history(tmp_vault, saved["path"])[0]["subject"]
    assert subject.startswith("Add document: Привет мир")


def test_writes_do_not_make_the_graph_look_stale(tmp_vault, monkeypatch):
    """The graph rebuilds when a vault subfolder's mtime moves. The store sits two
    levels down, so a commit must not cost a full rebuild per write."""
    builds = []
    real = nx_graph._build
    monkeypatch.setattr(nx_graph, "_build", lambda root: (builds.append(1), real(root))[1])
    for i in range(3):
        save(f"Stale {i}")
        nx_graph.get(tmp_vault)
    assert len(builds) == 1


def test_the_store_is_a_valid_git_repository(tmp_vault):
    if shutil.which("git") is None:
        pytest.skip("git is not installed here; Loci itself does not need it")
    save("History One")
    store = str(vault_history.history_dir(tmp_vault))
    run = lambda *a: subprocess.run(["git", "--git-dir", store, *a], capture_output=True, text=True)
    assert run("fsck").returncode == 0
    assert run("log", "--all", "-1", "--format=%an|%s").stdout.startswith("loci|Add document: History One")
    # The timezone sign is easy to get backwards: git must read back our own offset.
    assert run("log", "--all", "-1", "--format=%ai").stdout.split()[-1] == time.strftime("%z")


def test_status_says_what_state_history_is_in(tmp_vault, monkeypatch):
    assert vault_history.status(tmp_vault)["state"] == "ready"
    save("History One")
    assert vault_history.status(tmp_vault)["state"] == "on"
    with monkeypatch.context() as broken:
        def full(*a, **k):
            raise OSError("disk full")
        broken.setattr(vault_history, "_commit", full)
        save("History Two")
    failed = vault_history.status(tmp_vault)
    assert failed["state"] == "error" and "disk full" in failed["detail"]
    save("History Three")
    assert vault_history.status(tmp_vault)["state"] == "on"
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")
    assert vault_history.status(tmp_vault)["state"] == "off"


def test_ui_server_labels_its_commits_ui_at_startup(tmp_vault):
    from fastapi.testclient import TestClient
    from loci import http_server

    with TestClient(http_server.app, base_url="http://localhost"):
        assert vault_history._source == "ui"


def test_a_recovered_proxy_node_is_committed(tmp_vault):
    from loci import mcp_server

    path = mcp_server._write_vault_proxy(tmp_vault, api.generate_uid(), {"title": "Recovered One"})
    assert subjects(tmp_vault)[0].startswith("Recover document: Recovered One")
    assert in_head(tmp_vault, str(Path(path).relative_to(tmp_vault)))


def test_health_reports_the_state_of_history(tmp_vault):
    from fastapi.testclient import TestClient
    from loci import http_server

    client = TestClient(http_server.app, base_url="http://localhost")
    assert client.get("/api/health").json()["history"]["state"] == "ready"
    save("History One")
    assert client.get("/api/health").json()["history"] == {"state": "on", "detail": ""}


def test_the_startup_notice_says_when_history_is_off(tmp_vault, monkeypatch):
    from loci import mcp_server as server

    def startup_notice():
        server._startup_notice = None
        server._first_ready_work_done = False
        server._run_first_ready_work()
        notice, server._startup_notice = server._startup_notice, None
        server._first_ready_work_done = False
        return notice or ""

    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")
    assert "Vault history is off" in startup_notice()
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")
    assert "Vault history" not in startup_notice()


def test_two_first_commits_cannot_both_win(tmp_vault):
    (tmp_vault / "a.md").write_text("a")
    repo_ = vault_history._open(tmp_vault, create=True)
    first = vault_history._commit(repo_, None, {}, {}, "one", vault_history.SERVICE_AUTHOR, force=True)[0]
    second = vault_history._commit(repo_, None, {}, {}, "two", vault_history.SERVICE_AUTHOR, force=True)[0]
    assert vault_history._advance(repo_, None, first.id) is True
    assert vault_history._advance(repo_, None, second.id) is False
    assert repo_.refs[vault_history.own_ref()] == first.id


def test_a_second_process_creating_the_store_first_is_not_an_error(tmp_vault, monkeypatch):
    vault_history._open(tmp_vault, create=True)
    real = Repo.init_bare
    monkeypatch.setattr(vault_history, "is_repo", lambda root: False)
    monkeypatch.setattr(Repo, "init_bare", staticmethod(lambda *a, **k: real(*a, **k)))
    assert vault_history._open(tmp_vault, create=True) is not None


def test_a_title_with_a_line_break_cannot_forge_the_trailer(tmp_vault):
    save("History One\n\nSource: forged")
    message = commits(tmp_vault)[0].message.decode()
    assert [l for l in message.splitlines() if l.startswith("Source:")] == ["Source: api"]
    assert message.splitlines()[0].startswith("Add document: History One Source: forged")
    assert message.rstrip().endswith("Source: api")


def test_the_first_patch_keeps_the_text_from_before_the_edit(tmp_vault, monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")
    saved = save("History One")
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "1")
    api.patch(saved["uid"], {"summary": "After the edit"})
    baseline = commits(tmp_vault)[-1]
    assert baseline.message.decode().startswith("Baseline")
    assert "After the edit" not in blob_at(tmp_vault, baseline, rel(tmp_vault, saved))
    assert "After the edit" in blob_at(tmp_vault, commits(tmp_vault)[0], rel(tmp_vault, saved))


def test_the_first_meta_edit_keeps_the_text_from_before_the_edit(tmp_vault, monkeypatch):
    (tmp_vault / "meta").mkdir(exist_ok=True)
    (tmp_vault / "meta" / "tag-dictionary.md").write_text("old tags")
    api.write_meta("tag-dictionary", "new tags")
    baseline = commits(tmp_vault)[-1]
    assert blob_at(tmp_vault, baseline, "meta/tag-dictionary.md") == "old tags"
    assert blob_at(tmp_vault, commits(tmp_vault)[0], "meta/tag-dictionary.md") == "new tags"


def test_ensure_baseline_is_a_no_op_once_history_exists(tmp_vault):
    save("History One")
    before = [c.id for c in commits(tmp_vault)]
    vault_history.ensure_baseline(tmp_vault)
    assert [c.id for c in commits(tmp_vault)] == before


def test_a_file_that_vanishes_during_the_scan_does_not_stop_the_write(tmp_vault, monkeypatch):
    (tmp_vault / "ghost.md").write_text("here")
    real_scan = vault_history.os.scandir

    class Entry:
        def __init__(self, e):
            self._e = e
            self.name, self.path = e.name, e.path
        def is_symlink(self): return self._e.is_symlink()
        def is_dir(self): return self._e.is_dir()
        def is_file(self): return self._e.is_file()
        def stat(self):
            if self.name == "ghost.md":
                raise FileNotFoundError(self.path)
            return self._e.stat()

    class Scan:
        def __init__(self, path): self._s = real_scan(path)
        def __enter__(self): return (Entry(e) for e in self._s.__enter__())
        def __exit__(self, *a): return self._s.__exit__(*a)

    # Only the vault walk is faked: dulwich lists the refs folder through the same call.
    monkeypatch.setattr(
        vault_history.os, "scandir",
        lambda path: real_scan(path) if ".loci" in str(path) else Scan(path),
    )
    save("History One")
    assert subjects(tmp_vault)[0].startswith("Add document: History One")
    assert vault_history.status(tmp_vault)["state"] == "on"


def test_a_failing_history_status_does_not_make_the_vault_look_empty(tmp_vault, monkeypatch):
    from fastapi.testclient import TestClient
    from loci import http_server

    def boom():
        raise RuntimeError("no status")

    monkeypatch.setattr(http_server.vault_api, "history_status", boom)
    body = TestClient(http_server.app, base_url="http://localhost").get("/api/health").json()
    assert body["status"] == "ok"
    assert body["history"]["state"] == "unknown"


def test_a_slow_walk_runs_at_most_once_per_interval(tmp_vault, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(vault_history, "_clock", lambda: now[0])
    monkeypatch.setattr(vault_history, "_SCAN_FAST_SECONDS", -1)      # every walk counts as slow
    monkeypatch.setattr(vault_history, "_SLOW_SCAN_INTERVAL_SECONDS", 60.0)
    save("History One")
    (tmp_vault / "by-hand.md").write_text("typed in Obsidian")
    save("History Two")
    assert "Changes made outside Loci" not in subjects(tmp_vault)
    now[0] += 61
    save("History Three")
    assert "Changes made outside Loci" in subjects(tmp_vault)
    assert in_head(tmp_vault, "by-hand.md")


def _slow_comparison(monkeypatch, now):
    """The stat walk is instant; comparing the files takes 5 s."""
    monkeypatch.setattr(vault_history, "_clock", lambda: now[0])
    real = vault_history._differences

    def slow(*args, **kwargs):
        now[0] += 5.0
        return real(*args, **kwargs)

    monkeypatch.setattr(vault_history, "_differences", slow)


def test_where_every_file_is_read_the_throttle_counts_that_time(tmp_vault, monkeypatch):
    """Windows reads every file on each walk (no trusted stat cache), so a vault
    whose stat walk is fast can still be slow to compare. Timing only the walk
    would re-read it all on every write."""
    now = [1000.0]
    _slow_comparison(monkeypatch, now)
    monkeypatch.setattr(vault_history, "_ctime_is_change_time", lambda: False)
    save("History One")
    (tmp_vault / "by-hand.md").write_text("typed in Obsidian")
    save("History Two")
    assert "Changes made outside Loci" not in subjects(tmp_vault)      # the walk was skipped
    now[0] += 61
    save("History Three")
    assert in_head(tmp_vault, "by-hand.md")


def test_where_the_cache_is_trusted_only_the_stat_walk_is_timed(tmp_vault, monkeypatch):
    now = [1000.0]
    _slow_comparison(monkeypatch, now)
    monkeypatch.setattr(vault_history, "_ctime_is_change_time", lambda: True)
    save("History One")
    (tmp_vault / "by-hand.md").write_text("typed in Obsidian")
    save("History Two")
    assert subjects(tmp_vault)[1] == "Changes made outside Loci"       # unchanged behaviour


def test_ctime_is_a_change_time_everywhere_but_windows(monkeypatch):
    for platform, expected in (("darwin", True), ("linux", True), ("win32", False)):
        monkeypatch.setattr(vault_history.sys, "platform", platform)
        assert vault_history._ctime_is_change_time() is expected


def test_a_fast_walk_runs_on_every_write(tmp_vault, monkeypatch):
    monkeypatch.setattr(vault_history, "_SCAN_FAST_SECONDS", 3600)
    save("History One")
    (tmp_vault / "by-hand.md").write_text("typed in Obsidian")
    save("History Two")
    assert subjects(tmp_vault)[1] == "Changes made outside Loci"


def test_a_skipped_walk_still_commits_the_written_file(tmp_vault, monkeypatch):
    monkeypatch.setattr(vault_history, "_SCAN_FAST_SECONDS", -1)
    save("History One")
    saved = save("History Two")
    assert in_head(tmp_vault, rel(tmp_vault, saved))
    assert subjects(tmp_vault)[0].startswith("Add document: History Two")


def test_a_held_lock_gets_one_retry_not_a_slow_series(tmp_vault, monkeypatch):
    save("History One")
    lock = ref_lock(tmp_vault)
    lock.write_text("")
    sleeps = []
    monkeypatch.setattr(vault_history.time, "sleep", lambda s: sleeps.append(s))
    save("History Two")
    assert len(sleeps) == 1


def test_a_failure_in_another_process_shows_in_status(tmp_vault):
    save("History One")
    assert vault_history.status(tmp_vault)["state"] == "on"
    vault_history._set_error(tmp_vault, "disk is read-only")
    vault_history._last_error.clear()          # the process that failed is not this one
    assert vault_history.status(tmp_vault) == {"state": "error", "detail": "disk is read-only"}


def test_the_next_good_write_clears_a_failure_shown_by_another_process(tmp_vault):
    save("History One")
    vault_history._set_error(tmp_vault, "disk is read-only")
    vault_history._last_error.clear()
    save("History Two")
    assert vault_history.status(tmp_vault)["state"] == "on"
    assert not vault_history.status_path(tmp_vault).exists()


def test_an_edit_that_keeps_the_size_and_restores_the_time_is_still_seen(tmp_vault):
    import os
    save("History One")
    hand = tmp_vault / "by-hand.md"
    hand.write_text("aaaa")
    save("History Two")
    stat = hand.stat()
    hand.write_text("bbbb")                                   # same size
    os.utime(hand, ns=(stat.st_atime_ns, stat.st_mtime_ns))   # the old modification time, as rsync -t does
    save("History Three")
    r = repo(tmp_vault)
    assert blob_at(tmp_vault, r[tip(r)], "by-hand.md") == "bbbb"


def test_obsidians_settings_folder_is_never_recorded(tmp_vault):
    (tmp_vault / ".obsidian").mkdir()
    (tmp_vault / ".obsidian" / "workspace.json").write_text("{}")
    save("History One")
    assert not in_head(tmp_vault, ".obsidian/workspace.json")
    (tmp_vault / ".obsidian" / "workspace.json").write_text('{"moved": true}')
    save("History Two")
    assert "Changes made outside Loci" not in subjects(tmp_vault)


def test_a_hand_edit_is_committed_before_a_patch_overwrites_it(tmp_vault):
    saved = save("History One")
    path = Path(saved["path"])
    path.write_text(path.read_text(encoding="utf-8") + "\nhand edit\n", encoding="utf-8")
    api.patch(saved["uid"], {"summary": "After the patch"})
    newest, before_patch = commits(tmp_vault)[0], commits(tmp_vault)[1]
    assert subjects(tmp_vault)[1] == "Changes made outside Loci"
    assert "hand edit" in blob_at(tmp_vault, before_patch, rel(tmp_vault, saved))
    assert "After the patch" not in blob_at(tmp_vault, before_patch, rel(tmp_vault, saved))
    assert "After the patch" in blob_at(tmp_vault, newest, rel(tmp_vault, saved))


def test_a_hand_edit_to_a_meta_file_is_committed_before_write_meta(tmp_vault):
    save("History One")
    meta = tmp_vault / "meta" / "tag-dictionary.md"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text("first")
    api.write_meta("tag-dictionary", "second")             # records "first" as outside, then "second"
    meta.write_text("typed by hand")
    api.write_meta("tag-dictionary", "third")
    assert blob_at(tmp_vault, commits(tmp_vault)[1], "meta/tag-dictionary.md") == "typed by hand"
    assert blob_at(tmp_vault, commits(tmp_vault)[0], "meta/tag-dictionary.md") == "third"


def test_a_hand_edit_to_a_skill_overlay_is_committed_before_write_skill(tmp_vault):
    save("History One")
    api.write_skill("one", skill="loci-save")
    overlay = tmp_vault / "skills" / "loci-save.md"
    overlay.write_text("typed by hand")
    api.write_skill("two", skill="loci-save")
    assert blob_at(tmp_vault, commits(tmp_vault)[1], "skills/loci-save.md") == "typed by hand"


def test_before_write_adds_no_commit_for_a_file_that_is_up_to_date(tmp_vault):
    saved = save("History One")
    before = len(commits(tmp_vault))
    vault_history.before_write(tmp_vault, [saved["path"]])
    assert len(commits(tmp_vault)) == before


def test_a_failure_cleared_by_another_process_is_not_shown_again(tmp_vault):
    save("History One")
    vault_history._set_error(tmp_vault, "transient")
    assert vault_history.status(tmp_vault)["state"] == "error"
    vault_history.status_path(tmp_vault).unlink()       # the MCP server's next good write does this
    assert vault_history.status(tmp_vault)["state"] == "on"


def test_the_error_is_kept_in_memory_only_when_the_file_cannot_be_written(tmp_vault, monkeypatch):
    save("History One")
    monkeypatch.setattr(Path, "write_text", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    vault_history._set_error(tmp_vault, "disk is read-only")
    monkeypatch.undo()
    assert vault_history.status(tmp_vault) == {"state": "error", "detail": "disk is read-only"}


def test_a_retry_does_not_walk_the_vault_again(tmp_vault, monkeypatch):
    save("History One")
    walks = []
    real = vault_history._scan
    monkeypatch.setattr(vault_history, "_scan", lambda root: walks.append(1) or real(root))
    real_advance = vault_history._advance
    lost = [0]

    def lose_once(repo_, old, new):
        if lost[0] == 0:
            lost[0] = 1
            return False
        return real_advance(repo_, old, new)

    monkeypatch.setattr(vault_history, "_advance", lose_once)
    monkeypatch.setattr(vault_history.time, "sleep", lambda s: None)
    save("History Two")
    assert len(walks) == 1


def test_the_file_cache_drops_files_that_are_gone(tmp_vault):
    (tmp_vault / "short-lived.md").write_text("x")
    save("History One")
    root = str(tmp_vault.resolve())
    assert (root, b"short-lived.md") in vault_history._stat_cache
    (tmp_vault / "short-lived.md").unlink()
    save("History Two")
    assert (root, b"short-lived.md") not in vault_history._stat_cache


def test_opening_the_store_puts_head_back_on_main(tmp_vault):
    save("History One")
    store = Repo(str(vault_history.history_dir(tmp_vault)))
    store.refs.set_symbolic_ref(b"HEAD", b"refs/heads/master")
    vault_history._open(tmp_vault)
    assert Repo(str(vault_history.history_dir(tmp_vault))).refs.follow(b"HEAD")[0][-1] == vault_history.LEGACY_BRANCH


def test_a_history_that_cannot_be_read_shows_as_an_error(tmp_vault, monkeypatch):
    saved = save("History One")
    monkeypatch.setattr(vault_history, "_tips", lambda r: (_ for _ in ()).throw(OSError("corrupt object")))
    assert vault_history.history(tmp_vault, saved["path"]) == []
    assert vault_history.status(tmp_vault) == {"state": "error", "detail": "corrupt object"}


# ---------------------------------------------------------------------------
# Viewing and restoring
# ---------------------------------------------------------------------------

def head_short(vault):
    r = repo(vault)
    return tip(r).decode("ascii")[:7]


def test_write_results_carry_the_commit(tmp_vault):
    saved = save("History One")
    assert saved["commit"] == head_short(tmp_vault)
    patched = api.patch(saved["uid"], {"summary": "x"})
    assert patched["commit"] == head_short(tmp_vault)
    assert api.delete(saved["uid"])["commit"]


def test_no_commit_field_when_history_is_off(tmp_vault, monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")
    assert "commit" not in save("History One")


def test_history_and_read_an_old_version(tmp_vault):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="replaced body")
    found = api.history(saved["uid"])
    assert [c["subject"].split(" ")[0] for c in found] == ["Update", "Add"]
    old = api.get(saved["uid"], commit=found[1]["commit"])
    assert "hello" in old and "replaced body" not in old
    assert "replaced body" in api.get(saved["uid"])


def test_diff_shows_the_removed_and_added_lines(tmp_vault):
    saved = save("History One")
    patched = api.patch(saved["uid"], {}, body="replaced body")
    text = api.diff(saved["uid"], patched["commit"])
    assert "-hello" in text and "+replaced body" in text


def test_restore_brings_back_a_body_overwritten_by_mistake(tmp_vault):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")
    result = api.restore(saved["uid"], saved["commit"])
    assert result["restored"] and not result["was_deleted"]
    assert "hello" in api.get(saved["uid"])
    assert log(tmp_vault)[0].split("|", 1)[1].startswith("Restore History One")


def test_restore_a_deleted_node_by_uid(tmp_vault):
    saved = save("History One")
    deleted = api.delete(saved["uid"])
    # The file and the graph entry are gone; the uid alone must find it.
    result = api.restore(saved["uid"], f"{deleted['commit']}~1")
    assert result["was_deleted"]
    assert "hello" in api.get(saved["uid"])
    assert api.history(saved["uid"])[0]["subject"].startswith("Restore")


def test_restore_saves_uncommitted_outside_edits_first(tmp_vault):
    saved = save("History One")
    path = Path(saved["path"])
    path.write_text(path.read_text() + "\nedited in a text editor\n")
    result = api.restore(saved["uid"], saved["commit"])
    assert "external_edits_saved_as" in result
    saved_as = next(c for c in commits(tmp_vault) if c.id.decode()[:7] == result["external_edits_saved_as"])
    assert "edited in a text editor" in blob_at(tmp_vault, saved_as, rel(tmp_vault, saved))
    assert "edited in a text editor" not in path.read_text()


def test_undo_last_change_reverts_a_patch(tmp_vault):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")
    out = api.undo_last_change()
    assert out["undone"].startswith("Update History One")
    assert "hello" in api.get(saved["uid"])


def test_undo_last_change_removes_a_new_node_and_a_delete_is_undone(tmp_vault):
    saved = save("History One")
    api.undo_last_change()
    assert not Path(saved["path"]).exists()
    api.undo_last_change()          # undoing the undo brings it back
    assert "hello" in api.get(saved["uid"])


def test_undo_refuses_the_baseline(tmp_vault):
    vault_history.ensure_baseline(tmp_vault)
    with pytest.raises(vault_history.HistoryError, match="baseline"):
        api.undo_last_change()


def test_a_bad_commit_reference_is_refused(tmp_vault):
    saved = save("History One")
    for bad in ["--output=/tmp/x", "main; rm -rf", "", "zzzz"]:
        with pytest.raises(vault_history.HistoryError):
            api.get(saved["uid"], commit=bad)


def test_reading_a_commit_that_deleted_the_file_explains_the_fix(tmp_vault):
    saved = save("History One")
    deleted = api.delete(saved["uid"])
    with pytest.raises(vault_history.HistoryError, match="~1"):
        api.get(saved["uid"], commit=deleted["commit"])


def test_history_with_no_store_says_so(tmp_vault):
    with pytest.raises(vault_history.HistoryError, match="no history"):
        api.history(next(tmp_vault.glob("*.md")).name)


def test_every_history_tool_the_save_skill_names_is_an_mcp_tool():
    import re
    from loci import mcp_server

    skill = Path(mcp_server.__file__).parent / "skills" / "loci-save" / "SKILL.md"
    named = set(re.findall(r"loci__(\w+_vault\w*|undo_\w+)", skill.read_text(encoding="utf-8")))
    registered = set(mcp_server.mcp._tool_manager._tools)
    assert {"history_vault", "diff_vault", "restore_vault", "undo_last_vault_change"} <= named
    assert named <= registered


def test_a_deleted_node_with_an_all_digit_uid_is_still_found(tmp_vault):
    path = tmp_vault / "digits.md"
    path.write_text("---\nuid: '12345678'\ntitle: Digits\ntype: document\n---\nbody\n")
    vault_history.record(tmp_vault, "Add digits", [path])
    path.unlink()
    vault_history.record(tmp_vault, "Delete digits", [path])
    assert vault_history.find_path(tmp_vault, "12345678") == "digits.md"


def test_undo_leaves_the_graph_fresh(tmp_vault):
    save("History One")
    nx_graph.get(tmp_vault)
    api.undo_last_change()
    assert nx_graph._built_at >= nx_graph._vault_dir_mtime(tmp_vault)


def test_a_restore_still_succeeds_when_the_graph_cannot_be_updated(tmp_vault, monkeypatch):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")

    def boom(*a, **k):
        raise RuntimeError("graph is broken")

    monkeypatch.setattr(api.graph, "index_node", boom)
    result = api.restore(saved["uid"], saved["commit"])
    assert result["restored"] and result["commit"]
    assert "hello" in Path(saved["path"]).read_text(encoding="utf-8")
    assert subjects(tmp_vault)[0].startswith("Restore History One")


def test_history_and_restore_work_for_a_deleted_file_named_by_path(tmp_vault):
    saved = save("History One")
    deleted = api.delete(saved["uid"])
    relative = rel(tmp_vault, saved)
    assert api.history(relative)[0]["subject"].startswith("Delete")
    assert "hello" in api.get(relative, commit=f"{deleted['commit']}~1")
    assert api.restore(str(Path(saved["path"])), f"{deleted['commit']}~1")["was_deleted"]
    assert Path(saved["path"]).exists()


def test_a_path_outside_the_vault_is_not_taken_for_a_deleted_node(tmp_vault):
    save("History One")
    assert api.history("../../etc/passwd") == []


def test_a_hash_prefix_that_names_two_commits_is_refused(tmp_vault):
    save("History One")
    repo_ = repo(tmp_vault)
    ids = [c.id.decode() for c in commits(tmp_vault)]
    # Make an ambiguous prefix by planting a second commit that shares the first 4 characters.
    prefix = ids[0][:4]
    real_walker = repo_.get_walker
    fake = type("E", (), {})()
    fake.commit = type("C", (), {"id": (prefix + "f" * 36).encode()})()
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(Repo, "get_walker", lambda self, **k: list(real_walker(**k)) + [fake])
        with pytest.raises(vault_history.HistoryError, match="more characters"):
            vault_history._resolve(repo_, prefix)
    finally:
        monkey.undo()


def test_a_full_hash_resolves_directly_and_an_unknown_one_is_refused(tmp_vault):
    save("History One")
    repo_ = repo(tmp_vault)
    full = tip(repo_).decode()
    assert vault_history._resolve(repo_, full) == tip(repo_)
    with pytest.raises(vault_history.HistoryError, match="No commit"):
        vault_history._resolve(repo_, "0" * 40)


def test_head_is_accepted_in_any_case(tmp_vault):
    save("History One")
    repo_ = repo(tmp_vault)
    for ref in ("HEAD", "head", "Head", "head~1"):
        assert vault_history._resolve(repo_, ref)


def test_diff_of_a_commit_with_an_empty_message_does_not_fail(tmp_vault):
    from dulwich.objects import Blob

    save("History One")
    r = repo(tmp_vault)
    head, entries = vault_history._head(r)
    made = vault_history._commit(r, head, entries, {b"empty.md": Blob.from_string(b"x")},
                                 "", vault_history.SERVICE_AUTHOR)
    assert vault_history._advance(r, head, made[0].id)
    assert "+x" in vault_history.diff(tmp_vault, made[0].id.decode()[:7], tmp_vault / "empty.md")


def test_undo_refuses_a_commit_that_holds_edits_made_outside_loci(tmp_vault):
    save("History One")
    hand = tmp_vault / "by-hand.md"
    hand.write_text("typed in Obsidian")
    vault_history.before_write(tmp_vault, [hand])
    assert subjects(tmp_vault)[0] == "Changes made outside Loci"
    with pytest.raises(vault_history.HistoryError, match="outside Loci"):
        api.undo_last_change()
    assert hand.read_text() == "typed in Obsidian"


def test_a_uid_quoted_in_another_notes_body_is_not_taken_for_its_owner(tmp_vault):
    owner = tmp_vault / "owner.md"
    owner.write_text("---\nuid: 12345678\ntitle: Owner\ntype: document\n---\nbody\n")
    vault_history.record(tmp_vault, "Add owner", [owner])
    owner.unlink()
    vault_history.record(tmp_vault, "Delete owner", [owner])
    quoting = tmp_vault / "quoting.md"
    quoting.write_text("---\nuid: abcdef01\ntitle: Quoting\ntype: document\n---\nExample:\nuid: 12345678\n")
    vault_history.record(tmp_vault, "Add quoting", [quoting])
    assert vault_history.find_path(tmp_vault, "12345678") == "owner.md"


def test_an_undo_that_cannot_read_an_old_version_changes_nothing(tmp_vault, monkeypatch):
    one, two = tmp_vault / "f1.md", tmp_vault / "f2.md"
    for f in (one, two):
        f.write_text("v1")
    save("History One")
    vault_history.record(tmp_vault, "Add files", [one, two])
    for f in (one, two):
        f.write_text("v2")
    vault_history.record(tmp_vault, "Change both", [one, two])
    real, calls = vault_history.show_bytes, []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) > 1:
            raise vault_history.HistoryError("cannot read")
        return real(*a, **k)

    monkeypatch.setattr(vault_history, "show_bytes", flaky)
    with pytest.raises(vault_history.HistoryError):
        api.undo_last_change()
    assert one.read_text() == "v2" and two.read_text() == "v2"


def test_the_history_tools_return_an_error_for_a_disk_failure(tmp_vault, monkeypatch):
    from loci import mcp_server

    def boom(*a, **k):
        raise OSError("disk is full")

    save("History One")
    monkeypatch.setattr(mcp_server.vault, "undo_last_change", boom)
    monkeypatch.setattr(mcp_server.vault, "restore", boom)
    assert mcp_server.undo_last_vault_change() == {"error": "disk is full"}
    assert mcp_server.undo_last_vault_change("abcdef0") == {"error": "disk is full"}
    assert mcp_server.restore_vault("x", "abcd") == {"error": "disk is full"}


def test_undo_refuses_when_another_write_landed_after_head_was_read(tmp_vault, monkeypatch):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")
    real = vault_history.head_changes

    def head_then_write(root):
        out = real(root)
        api.patch(saved["uid"], {}, body="newer")   # a second process commits here
        return out

    monkeypatch.setattr(vault_history, "head_changes", head_then_write)
    with pytest.raises(vault_history.HistoryError, match="changed while"):
        api.undo_last_change()
    assert "newer" in api.get(saved["uid"])


def test_undo_of_a_meta_change_resets_the_registries(tmp_vault):
    from loci.tools.type_registry import REFERENCES_DIR, get_registry, reset_registry
    (tmp_vault / "meta").mkdir()
    for name in ("ontology.yaml", "ontology-user.yaml"):
        shutil.copy(REFERENCES_DIR / name, tmp_vault / "meta" / name)
    reset_registry()
    api.define_type("zzwidget", "document", "A test type")
    assert "zzwidget" in get_registry(tmp_vault).type_names()
    api.undo_last_change()
    assert "zzwidget" not in get_registry(tmp_vault).type_names()
    reset_registry()


def test_diff_names_a_change_to_the_final_newline(tmp_vault):
    saved = save("History One")
    p = Path(saved["path"])
    text = p.read_text(encoding="utf-8")
    assert not text.endswith("\n")
    p.write_text(text + "\n", encoding="utf-8")
    commit = vault_history.record(tmp_vault, "trim newline", [p])
    assert commit
    out = vault_history.diff(tmp_vault, commit, p)
    assert "final newline" in out


def test_restore_refuses_a_version_without_a_uid(tmp_vault):
    saved = save("History One")
    p = Path(saved["path"])
    p.write_text("no frontmatter here\n", encoding="utf-8")
    api._record("break it", p)
    broken = vault_history.head_short(tmp_vault)
    with pytest.raises(ValueError, match="no uid"):
        api.restore(saved["path"], broken)


def test_find_path_walks_the_history_once_and_then_only_the_new_commits(tmp_vault, monkeypatch):
    saved = save("History One")
    assert vault_history.find_path(tmp_vault, "deadbeef") is None
    walked = []
    real = vault_history._uids_in
    monkeypatch.setattr(vault_history, "_uids_in", lambda repo, commit: walked.append(commit.id) or real(repo, commit))
    assert vault_history.find_path(tmp_vault, "deadbeef") is None
    assert not walked                      # HEAD did not move: answered from the index
    api.patch(saved["uid"], {}, body="x")
    assert vault_history.find_path(tmp_vault, "deadbeef") is None
    assert len(walked) == 1                # one new commit read, not the whole history


def test_find_path_follows_a_node_to_its_newest_path_and_through_a_delete(tmp_vault):
    saved = save("History One")
    p = Path(saved["path"])
    assert vault_history.find_path(tmp_vault, saved["uid"]) == p.name
    moved = tmp_vault / "moved.md"
    p.rename(moved)
    vault_history.record(tmp_vault, "Move", [p, moved])
    assert vault_history.find_path(tmp_vault, saved["uid"]) == "moved.md"
    moved.unlink()
    vault_history.record(tmp_vault, "Delete", [moved])
    assert vault_history.find_path(tmp_vault, saved["uid"]) == "moved.md"


def test_find_path_survives_threads_asking_while_head_moves(tmp_vault):
    import threading
    saved = save("History One")
    errors = []

    def ask():
        try:
            for _ in range(20):
                assert vault_history.find_path(tmp_vault, saved["uid"])
                vault_history.find_path(tmp_vault, "deadbeef")
        except Exception as e:      # noqa: BLE001 — any failure is the finding
            errors.append(e)

    threads = [threading.Thread(target=ask) for _ in range(4)]
    for t in threads:
        t.start()
    for i in range(5):
        api.patch(saved["uid"], {}, body=f"v{i}")
    for t in threads:
        t.join()
    assert not errors


def test_restore_writes_a_file_that_is_not_utf8_back_unchanged(tmp_vault):
    saved = save("History One")
    p = Path(saved["path"])
    original = p.read_bytes() + b"caf\xe9 \xff\n"          # Latin-1 bytes in the body
    p.write_bytes(original)
    good = vault_history.record(tmp_vault, "hand edit", [p])
    p.write_text("overwritten by mistake\n", encoding="utf-8")
    vault_history.record(tmp_vault, "bad write", [p])
    api.restore(str(p), good)
    assert p.read_bytes() == original


def test_undo_writes_a_deleted_file_that_is_not_utf8_back_unchanged(tmp_vault):
    saved = save("History One")
    p = Path(saved["path"])
    original = p.read_bytes() + b"caf\xe9 \xff\n"
    p.write_bytes(original)
    vault_history.record(tmp_vault, "hand edit", [p])
    p.unlink()
    vault_history.record(tmp_vault, "Delete", [p])
    api.undo_last_change()
    assert p.read_bytes() == original


def test_an_undo_that_cannot_be_recorded_changes_nothing(tmp_vault, monkeypatch):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")
    def failing(root, *a, **k):
        vault_history._set_error(root, "disk is full")
        return None

    monkeypatch.setattr(vault_history, "record", failing)   # history is failing
    with pytest.raises(vault_history.HistoryError, match="could not record"):
        api.undo_last_change()
    assert "oops" in api.get(saved["uid"])


def test_a_restore_that_cannot_be_recorded_changes_nothing(tmp_vault, monkeypatch):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")
    def failing(root, *a, **k):
        vault_history._set_error(root, "disk is full")
        return None

    monkeypatch.setattr(vault_history, "record", failing)   # history is failing
    with pytest.raises(vault_history.HistoryError, match="could not record"):
        api.restore(saved["path"], saved["commit"])
    assert "oops" in api.get(saved["uid"])


def test_an_undo_that_fails_part_way_puts_every_file_back(tmp_vault, monkeypatch):
    one, two = tmp_vault / "f1.md", tmp_vault / "f2.md"
    for f in (one, two):
        f.write_text("v1")
    save("History One")
    vault_history.record(tmp_vault, "Add files", [one, two])
    for f in (one, two):
        f.write_text("v2")
    vault_history.record(tmp_vault, "Change both", [one, two])
    real = Path.write_bytes

    def fail_on_second(self, data):
        if self == two and data == b"v1":
            raise OSError("permission denied")
        return real(self, data)

    monkeypatch.setattr(Path, "write_bytes", fail_on_second)
    with pytest.raises(OSError, match="permission denied"):
        api.undo_last_change()
    monkeypatch.undo()
    assert one.read_text() == "v2" and two.read_text() == "v2"
    # Nothing is left to commit as an edit "outside Loci".
    assert vault_history.before_write(tmp_vault, [one, two]) is None


def test_undo_refuses_a_commit_too_short_to_name_a_change(tmp_vault):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="first")
    shown = api.last_change()["commit"]
    with pytest.raises(vault_history.HistoryError, match="too short"):
        api.undo_last_change(shown[0])
    assert "first" in api.get(saved["uid"])


def test_the_mcp_undo_tool_takes_the_commit_and_refuses_a_stale_one(tmp_vault):
    from loci import mcp_server

    saved = save("History One")
    api.patch(saved["uid"], {}, body="first")
    shown = api.last_change()["commit"]
    api.patch(saved["uid"], {}, body="second")
    out = mcp_server.undo_last_vault_change(shown)
    assert "changed since" in out["error"]
    assert "second" in api.get(saved["uid"])


def test_last_change_reports_an_unreadable_store_instead_of_raising(tmp_vault, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("corrupt pack")

    monkeypatch.setattr(vault_history, "head_changes", boom)
    out = api.last_change()
    assert out["undoable"] is False
    assert "corrupt pack" in out["reason"]


def test_undo_refuses_when_a_newer_change_landed_after_the_one_shown(tmp_vault):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="first")
    shown = api.last_change()["commit"]
    api.patch(saved["uid"], {}, body="second")          # lands after the user saw `shown`
    with pytest.raises(vault_history.HistoryError, match="changed since"):
        api.undo_last_change(shown)
    assert "second" in api.get(saved["uid"])
    api.undo_last_change(api.last_change()["commit"])   # the change now newest does undo
    assert "first" in api.get(saved["uid"])


def test_undo_waits_for_the_lock_another_process_holds(tmp_vault):
    import threading
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")
    done = threading.Event()
    with vault_history.write_lock(tmp_vault):
        t = threading.Thread(target=lambda: (api.undo_last_change(), done.set()))
        t.start()
        assert not done.wait(0.3)                       # blocked while the lock is held
    t.join(5)
    assert done.is_set()
    assert "hello" in api.get(saved["uid"])


def test_history_of_a_vault_with_history_off_is_an_error_not_an_empty_list(tmp_vault, monkeypatch):
    saved = save("History One")
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")
    with pytest.raises(vault_history.HistoryError, match="turned off"):
        vault_history.history(tmp_vault, saved["path"])


def test_the_history_and_diff_api_error_when_history_is_off(tmp_vault, monkeypatch):
    saved = save("History One")
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")
    with pytest.raises(vault_history.HistoryError, match="turned off"):
        api.history(saved["uid"])
    with pytest.raises(vault_history.HistoryError, match="turned off"):
        api.diff(saved["uid"], saved["commit"])


def test_restore_warns_when_the_type_is_unknown_now(tmp_vault):
    saved = save("History One")
    p = Path(saved["path"])
    p.write_text(p.read_text(encoding="utf-8").replace("type: document", "type: zzgone"), encoding="utf-8")
    bad = vault_history.record(tmp_vault, "retype", [p])
    result = api.restore(saved["path"], bad)
    assert "zzgone" in result["warning"]
    assert "warning" not in api.restore(saved["path"], saved["commit"])


@contextlib.contextmanager
def held_by_another_thread(root):
    """Hold the vault's write lock on a second thread, as another process would."""
    ready, release = threading.Event(), threading.Event()

    def hold():
        with vault_history.write_lock(root):
            ready.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    ready.wait(5)
    try:
        yield
    finally:
        release.set()
        t.join()


def test_write_lock_gives_up_with_a_clear_error_when_the_holder_hangs(tmp_vault, monkeypatch):
    save("History One")
    monkeypatch.setattr(vault_history, "LOCK_TIMEOUT_S", 0.2)
    with held_by_another_thread(tmp_vault):
        with pytest.raises(vault_history.HistoryError, match="busy"):
            with vault_history.write_lock(tmp_vault):
                pytest.fail("the second holder must not get the lock")
    with vault_history.write_lock(tmp_vault):       # free again once the holder lets go
        pass


def test_an_undo_waiting_on_a_held_lock_is_a_409_not_a_hang(tmp_vault, monkeypatch):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="first")
    shown = api.last_change()["commit"]
    monkeypatch.setattr(vault_history, "LOCK_TIMEOUT_S", 0.2)
    with held_by_another_thread(tmp_vault):
        with pytest.raises(vault_history.HistoryError, match="busy"):
            api.undo_last_change(shown)
    assert "first" in api.get(saved["uid"])


def test_a_short_hash_walks_the_history_once_and_then_only_the_new_commits(tmp_vault, monkeypatch):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="first")
    first = api.last_change()["commit"]
    repo = vault_history._open(tmp_vault)
    walks = []
    real = Repo.get_walker

    def counting(self, *a, **k):
        walks.append(k)
        return real(self, *a, **k)

    monkeypatch.setattr(Repo, "get_walker", counting)
    head = vault_history._head(repo)[0]
    vault_history._commit_ids_cache.clear()
    vault_history._resolve(repo, first)
    vault_history._resolve(repo, first)
    assert len(walks) == 1                               # the second lookup used the cache
    api.patch(saved["uid"], {}, body="second")
    repo = vault_history._open(tmp_vault)
    assert vault_history._resolve(repo, first) == vault_history._resolve(repo, first)
    assert walks[-1].get("exclude")                      # extended from the cached head, not rewalked
    assert head != vault_history._head(repo)[0]


def test_a_save_waits_for_the_lock_an_undo_holds(tmp_vault, monkeypatch):
    save("History One")
    monkeypatch.setattr(vault_history, "LOCK_TIMEOUT_S", 0.2)
    with held_by_another_thread(tmp_vault):
        with pytest.raises(vault_history.HistoryError, match="busy"):
            save("History Two")
    assert save("History Three")["uid"]      # free again


def test_the_write_lock_is_reentrant_within_a_thread(tmp_vault):
    save("History One")
    with vault_history.write_lock(tmp_vault):
        with vault_history.write_lock(tmp_vault):
            pass


def test_a_failed_write_leaves_no_empty_folder_behind(tmp_vault, monkeypatch):
    target = tmp_vault / "brand-new-dir" / "deep" / "x.md"

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(api, "_record", boom)
    with pytest.raises(RuntimeError):
        api._apply_files({target: b"hello"}, "msg", {})
    assert not target.exists()
    assert not (tmp_vault / "brand-new-dir").exists()


def test_a_failure_after_the_commit_keeps_the_files_that_match_head(tmp_vault, monkeypatch):
    target = tmp_vault / "kept.md"

    calls = []

    def interrupted(*a, **k):
        calls.append(1)
        if len(calls) > 1:      # the first call is the stamp taken before the write
            raise KeyboardInterrupt()

    monkeypatch.setattr(vault_history, "error_stamp", interrupted)
    into = {}
    with pytest.raises(KeyboardInterrupt):
        api._apply_files({target: b"hello"}, "msg", into)
    assert "commit" in into
    assert target.read_bytes() == b"hello"       # HEAD has it, so the file stays


def test_the_mcp_write_tools_report_a_busy_vault_instead_of_raising(tmp_vault, monkeypatch):
    from loci import mcp_server

    saved = save("History One")
    monkeypatch.setattr(vault_history, "LOCK_TIMEOUT_S", 0.2)
    with held_by_another_thread(tmp_vault):
        written = mcp_server.write_vault(type="document", title="History Two", body="b")
        patched = mcp_server.patch_vault(saved["uid"], {}, body="x")
        deleted = mcp_server.delete_vault(saved["uid"])
    for result in (written, patched, deleted):
        assert "busy" in result["error"]
    assert not list(tmp_vault.rglob("history-two*"))     # the refused save wrote nothing
    assert api.get(saved["uid"])                          # and the delete removed nothing


def test_an_error_flag_from_an_earlier_write_does_not_fail_a_no_op_restore(tmp_vault):
    saved = save("History One")
    vault_history._set_error(tmp_vault, "an earlier write failed")
    # The node already holds this content: no bytes change, so no commit is made.
    out = api.restore(saved["path"], saved["commit"])
    assert out["restored"] and "commit" not in out


def test_a_cached_commit_list_survives_the_history_being_recreated(tmp_vault):
    first = save("History One")["commit"]
    repo = vault_history._open(tmp_vault)
    assert vault_history._resolve(repo, first)       # fills the cache
    shutil.rmtree(vault_history.history_dir(tmp_vault))
    second = save("History Two")["commit"]
    repo = vault_history._open(tmp_vault)
    assert vault_history._resolve(repo, second)      # the old head is gone from the new store
    third = save("History Three")
    assert vault_history.find_path(tmp_vault, third["uid"])


def test_an_undo_removes_the_folders_the_added_file_leaves_empty(tmp_vault):
    save("History One")
    new = tmp_vault / "fresh" / "deep" / "f.md"
    new.parent.mkdir(parents=True)
    new.write_text("v1")
    vault_history.record(tmp_vault, "Add file", [new])
    api.undo_last_change()
    assert not new.exists()
    assert not (tmp_vault / "fresh").exists()
    assert tmp_vault.exists()


def test_an_undo_that_fails_after_saving_outside_edits_says_so(tmp_vault, monkeypatch):
    one = tmp_vault / "f1.md"
    one.write_text("v1")
    save("History One")
    vault_history.record(tmp_vault, "Add file", [one])
    one.write_text("v2")
    vault_history.record(tmp_vault, "Change file", [one])
    one.write_text("hand edit")                       # an edit outside Loci
    real = Path.write_bytes

    def fail(self, data):
        if self == one and data == b"v1":
            raise OSError("permission denied")
        return real(self, data)

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(vault_history.HistoryError, match="saved as") as e:
        api.undo_last_change()
    monkeypatch.undo()
    snapshot = vault_history.head_short(tmp_vault)
    assert snapshot in str(e.value)                   # the message names the commit that is newest now
    assert one.read_text() == "hand edit"


def test_undo_checks_the_commit_argument_before_it_reads_history(tmp_vault):
    with pytest.raises(vault_history.HistoryError, match="too short"):
        api.undo_last_change("abc")


def test_write_skill_reports_a_busy_vault_instead_of_raising(tmp_vault, monkeypatch):
    from loci import mcp_server

    save("History One")
    monkeypatch.setattr(vault_history, "LOCK_TIMEOUT_S", 0.2)
    with held_by_another_thread(tmp_vault):
        result = mcp_server.write_skill("my rule")
    assert "busy" in result


def test_two_failures_with_the_same_reason_have_different_stamps(tmp_vault):
    vault_history._set_error(tmp_vault, "disk full")
    first = vault_history.error_stamp(tmp_vault)
    vault_history._set_error(tmp_vault, "disk full")
    assert vault_history.error_stamp(tmp_vault) != first


def test_an_undo_whose_cache_refresh_fails_still_reports_the_undo(tmp_vault, monkeypatch):
    saved = save("History One")
    monkeypatch.setattr(api.graph, "drop_node", lambda uid: (_ for _ in ()).throw(RuntimeError("graph broke")))
    result = api.undo_last_change()
    assert result["undone"]
    assert "could not be refreshed" in result["warning"]
    assert not Path(saved["path"]).exists()           # the undo itself happened


def test_the_write_lock_makes_no_files_where_history_was_never_started(tmp_path):
    with vault_history.write_lock(tmp_path):
        pass
    assert not (tmp_path / ".loci").exists()


def test_a_write_lock_file_that_cannot_be_opened_does_not_stop_the_write(tmp_vault, monkeypatch):
    real = open

    def refuse(file, *a, **k):
        if str(file).endswith("undo.lock"):
            raise OSError("read-only")
        return real(file, *a, **k)

    monkeypatch.setattr("builtins.open", refuse)
    with vault_history.write_lock(tmp_vault):
        pass


def test_a_restore_that_fails_after_saving_outside_edits_says_so(tmp_vault, monkeypatch):
    saved = save("History One")
    p = Path(saved["path"])
    p.write_text(p.read_text() + "\nhand edit")       # an edit outside Loci
    real = Path.write_bytes

    def fail(self, data):
        if self == p:
            raise OSError("permission denied")
        return real(self, data)

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(vault_history.HistoryError, match="saved as"):
        api.restore(saved["uid"], saved["commit"])


def test_a_lock_file_that_cannot_be_opened_stops_an_undo(tmp_vault, monkeypatch):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")
    real = vault_history.FileLock.acquire

    def refuse(lock, *a, **k):          # not os.open: filelock opens the file its own way on Windows
        if str(lock.lock_file).endswith("undo.lock"):
            raise OSError("read-only")
        return real(lock, *a, **k)

    monkeypatch.setattr(vault_history.FileLock, "acquire", refuse)
    with pytest.raises(vault_history.HistoryError, match="write lock cannot be opened"):
        api.undo_last_change()
    assert "oops" in api.get(saved["uid"])
    with vault_history.write_lock(tmp_vault):       # a plain write goes on without the lock
        pass


def test_the_lock_file_is_kept_after_release_and_reused(tmp_vault):
    save("History One")
    lock_file = vault_history.history_dir(tmp_vault).parent / f"{vault_history.computer_id()}.undo.lock"
    with vault_history.write_lock(tmp_vault):
        pass
    assert lock_file.exists()
    inode = lock_file.stat().st_ino
    with vault_history.write_lock(tmp_vault):
        pass
    assert lock_file.stat().st_ino == inode            # the same file, not made again
    assert len(list(lock_file.parent.glob("*.undo.lock"))) == 1


def test_a_filesystem_that_cannot_lock_lets_a_write_go_on_and_stops_an_undo(tmp_vault, monkeypatch):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")

    def no_locks(self, *a, **k):                    # filelock on a mount without flock
        raise NotImplementedError("flock is not supported here")

    monkeypatch.setattr(vault_history.FileLock, "acquire", no_locks)
    with vault_history.write_lock(tmp_vault):       # a plain write goes on without the lock
        pass
    with pytest.raises(vault_history.HistoryError, match="write lock cannot be opened"):
        api.undo_last_change()
    assert "oops" in api.get(saved["uid"])


def test_a_failed_release_does_not_hide_the_error_of_the_write(tmp_vault, monkeypatch, caplog):
    save("History One")

    def broken(self, *a, **k):
        raise OSError("stale handle")

    monkeypatch.setattr(vault_history.FileLock, "release", broken)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError, match="the write failed"):
            with vault_history.write_lock(tmp_vault):
                raise RuntimeError("the write failed")
    assert "release failed" in caplog.text


def test_an_undo_commit_that_is_not_a_hash_prefix_is_refused(tmp_vault):
    saved = save("History One")
    api.patch(saved["uid"], {}, body="oops")
    sha = vault_history.head_short(tmp_vault)
    for bad in (sha + "zzzz", "g" * 7, vault_history.head_id(tmp_vault) + "0"):
        with pytest.raises(vault_history.HistoryError):
            api.undo_last_change(bad)
    assert "oops" in api.get(saved["uid"])
    assert api.undo_last_change(sha)["undone"]


def test_the_history_caches_keep_only_the_newest_vaults():
    cache = {}
    for n in range(vault_history._CACHE_VAULTS + 3):
        vault_history._remember(cache, f"v{n}", n)
    assert len(cache) == vault_history._CACHE_VAULTS
    assert "v0" not in cache and f"v{vault_history._CACHE_VAULTS + 2}" in cache


# ---------------------------------------------------------------------------
# Several computers writing one synced vault
#
# A second computer is a second config folder: the computer id lives beside
# config.yml, so pointing LOCI_CONFIG elsewhere makes this process write as
# another computer into the same vault folder, as a sync tool would leave it.
# ---------------------------------------------------------------------------

@pytest.fixture
def as_computer(tmp_path, monkeypatch):
    def switch(name):
        monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / f"cfg-{name}" / "config.yml"))
        return vault_history.computer_id().encode()
    return switch


def branches(vault):
    return {n: s for n, s in repo(vault).refs.as_dict(b"refs/heads").items()}


def parents_of(vault, sha):
    return repo(vault)[sha].parents


def test_the_computer_id_is_made_once_and_kept_outside_the_vault(tmp_vault, as_computer):
    first = as_computer("a")
    assert as_computer("a") == first
    assert as_computer("b") != first
    save("History One")
    assert not any(first.decode() in p.name for p in tmp_vault.rglob("*") if p.is_file() and ".loci/history/" not in p.as_posix())
    assert (config_path().parent / "computer-id").read_text().strip() == vault_history.computer_id()


def test_a_damaged_computer_id_file_is_replaced(tmp_vault, as_computer):
    as_computer("a")
    (config_path().parent / "computer-id").write_text("not an id")
    vault_history._computer_ids.clear()
    assert vault_history.computer_id().startswith("c-")


def test_each_computer_writes_only_its_own_branch(tmp_vault, as_computer):
    a = as_computer("a")
    save("Alpha")
    a_tip = branches(tmp_vault)[a]

    b = as_computer("b")
    save("Beta")

    found = branches(tmp_vault)
    assert set(found) == {a, b}
    assert found[a] == a_tip                    # B's write never moved A's pointer
    assert b"main" not in found                 # and nobody writes the legacy line


def test_head_is_the_same_on_every_computer(tmp_vault, as_computer):
    as_computer("a")
    save("Alpha")
    head_a = (vault_history.history_dir(tmp_vault) / "HEAD").read_text()
    as_computer("b")
    save("Beta")
    assert (vault_history.history_dir(tmp_vault) / "HEAD").read_text() == head_a == "ref: refs/heads/main\n"


def test_a_vault_with_the_legacy_main_branch_is_taken_over(tmp_vault, as_computer):
    a = as_computer("a")
    first = save("Before")
    r = repo(tmp_vault)
    old = r.refs[b"refs/heads/" + a]
    r.refs.add_if_new(b"refs/heads/main", old)          # a store written before per-computer branches
    r.refs.remove_if_equals(b"refs/heads/" + a, old)
    assert set(branches(tmp_vault)) == {b"main"}

    save("After")

    found = branches(tmp_vault)
    assert found[b"main"] == old                        # the old line is left as it was
    assert parents_of(tmp_vault, found[a])              # this computer continues from it
    listed = vault_history.history(tmp_vault, first["path"])
    assert [c["subject"].split(" (")[0] for c in listed] == ["Add document: Before"]


def test_a_new_computer_starts_from_the_commits_that_are_already_there(tmp_vault, as_computer):
    as_computer("a")
    save("Alpha")
    as_computer("b")
    save("Beta")
    assert "Baseline: vault before history tracking" not in subjects(tmp_vault)[:2]
    assert subjects(tmp_vault)[-1] == "Baseline: vault before history tracking"
    assert len([s for s in subjects(tmp_vault) if s.startswith("Baseline")]) == 1


def sync_in(tmp_vault, as_computer):
    """Computer A saves Alpha, B saves Beta on top of it, and the vault folder
    holds both files while A's branch still lacks Beta: what A finds after the
    sync tool has copied B's files over."""
    a = as_computer("a")
    alpha = save("Alpha")
    b = as_computer("b")
    beta = save("Beta")
    as_computer("a")
    return a, b, alpha, beta


def test_files_that_arrive_from_another_computer_are_a_merge_not_an_outside_edit(tmp_vault, as_computer):
    a, b, alpha, beta = sync_in(tmp_vault, as_computer)

    save("Gamma")

    found = branches(tmp_vault)
    merge = repo(tmp_vault)[repo(tmp_vault)[found[a]].parents[0]]
    assert merge.message.decode().splitlines()[0] == f"Synced from {b.decode()}"
    assert merge.parents[1] == found[b]                  # the other computer's line is the second parent
    assert vault_history.OUTSIDE_MESSAGE not in subjects(tmp_vault)
    assert vault_history.find_path(tmp_vault, beta["uid"]) == rel(tmp_vault, beta)


def test_the_merge_commit_holds_exactly_what_the_other_computer_changed(tmp_vault, as_computer):
    a, b, alpha, beta = sync_in(tmp_vault, as_computer)

    save("Gamma")

    found = branches(tmp_vault)
    merge = repo(tmp_vault)[repo(tmp_vault)[found[a]].parents[0]]
    assert files_changed(tmp_vault, merge) == [rel(tmp_vault, beta)]


def test_a_file_the_other_computer_deleted_is_part_of_the_merge(tmp_vault, as_computer):
    a = as_computer("a")
    alpha = save("Alpha")
    b = as_computer("b")
    beta = save("Beta")
    api.delete(alpha["uid"])                             # B deletes what A's line still holds
    as_computer("a")                                     # the sync tool has copied B's files and the delete over

    save("Gamma")

    found = branches(tmp_vault)
    merge = repo(tmp_vault)[repo(tmp_vault)[found[a]].parents[0]]
    assert merge.message.decode().splitlines()[0] == f"Synced from {b.decode()}"
    assert merge.parents[1] == found[b]
    assert files_changed(tmp_vault, merge) == sorted([rel(tmp_vault, alpha), rel(tmp_vault, beta)])
    assert vault_history.OUTSIDE_MESSAGE not in subjects(tmp_vault)
    assert vault_history.status(tmp_vault).get("error") is None


def test_a_delete_is_not_joined_until_it_has_reached_the_vault(tmp_vault, as_computer):
    a = as_computer("a")
    alpha = save("Alpha")
    text = Path(alpha["path"]).read_bytes()              # bytes: a text round trip would turn LF into CRLF on Windows
    b = as_computer("b")
    save("Beta")
    api.delete(alpha["uid"])                             # B deletes Alpha
    as_computer("a")
    gone = Path(alpha["path"])
    gone.write_bytes(text)                               # the sync tool has not removed Alpha on A yet

    save("Gamma")

    assert f"Synced from {b.decode()}" not in subjects(tmp_vault)   # a missing delete is not a revert

    gone.unlink()                                        # now the delete arrives
    save("Delta")

    merge = next(c for c in commits(tmp_vault) if c.message.decode().startswith("Synced from"))
    assert merge.parents[1] == branches(tmp_vault)[b]
    assert rel(tmp_vault, alpha) in files_changed(tmp_vault, merge)


def test_a_file_edited_here_and_deleted_there_keeps_the_edit_and_joins_the_line(tmp_vault, as_computer):
    a = as_computer("a")
    alpha = save("Alpha")
    path = Path(alpha["path"])
    b = as_computer("b")
    save("Beta")
    api.delete(alpha["uid"])                             # B deletes Alpha
    as_computer("a")
    assert not path.exists()                             # the delete has reached this computer's folder
    path.write_bytes(b"---\nuid: " + alpha["uid"].encode() + b"\n---\nedited on A\n")   # A edited Alpha meanwhile

    save("Gamma")

    assert f"Synced from {b.decode()}" not in subjects(tmp_vault)   # the edit is not recorded yet: hold the join
    assert vault_history.OUTSIDE_MESSAGE in subjects(tmp_vault)      # now it is

    save("Delta")

    merge = next(c for c in commits(tmp_vault) if c.message.decode().startswith("Synced from"))
    assert merge.parents[1] == branches(tmp_vault)[b]
    assert path.read_bytes().endswith(b"edited on A\n")              # the edit survives
    head = repo(tmp_vault)[branches(tmp_vault)[a]]
    tree_paths = {c.new.path.decode() for c in tree_changes(repo(tmp_vault).object_store, None, head.tree)}
    assert rel(tmp_vault, alpha) in tree_paths
    assert vault_history.status(tmp_vault).get("error") is None


# A synced name can arrive in another Unicode form: "é" as one character (NFC) or
# as "e" plus an accent (NFD). It is the same file, so it is not a change.
NFC_NAME = unicodedata.normalize("NFC", "café-note.md")
NFD_NAME = unicodedata.normalize("NFD", "café-note.md")


def take_name_on_disk(tmp_vault, saved, name):
    """Rename a saved note on disk and record the move, so the history holds `name`."""
    target = tmp_vault / name
    Path(saved["path"]).rename(target)
    vault_history.snapshot_outside(tmp_vault)
    return target


def other_line_with_spelling(tmp_vault, old, new, branch=b"refs/heads/c-bbbbbbbb"):
    """Another computer's line: this computer's tip plus one commit that holds the
    file `old` under the name `new` (the same bytes, spelled in another form)."""
    r = repo(tmp_vault)
    head, entries = vault_history._head(r)
    moved = {(new.encode() if k == old.encode() else k): v for k, v in entries.items()}
    made = vault_history._commit(r, head, moved, {}, "Renamed on the other computer", "other <o@x>")
    r.refs[branch] = made[0].id
    return branch


def test_a_name_in_another_unicode_form_is_not_a_change(tmp_vault, as_computer):
    as_computer("a")
    saved = save("Alpha")
    on_disk = take_name_on_disk(tmp_vault, saved, NFC_NAME)
    before = subjects(tmp_vault)
    on_disk.rename(tmp_vault / NFD_NAME)                     # the sync tool respells the name
    if NFD_NAME not in os.listdir(tmp_vault):
        pytest.skip("this file system keeps one form of a name")

    assert vault_history.snapshot_outside(tmp_vault) is None
    assert subjects(tmp_vault) == before                     # no "Renamed" and no outside edit


def test_a_line_that_spells_a_name_in_another_form_is_still_joined(tmp_vault, as_computer):
    a = as_computer("a")
    saved = save("Alpha")
    take_name_on_disk(tmp_vault, saved, NFC_NAME)
    other = other_line_with_spelling(tmp_vault, NFC_NAME, NFD_NAME)

    save("Gamma")

    merge = next(c for c in commits(tmp_vault) if c.message.decode().startswith("Synced from"))
    assert merge.parents[1] == branches(tmp_vault)[other.split(b"/")[-1]]
    assert vault_history.OUTSIDE_MESSAGE not in subjects(tmp_vault)[:2]
    assert vault_history.status(tmp_vault).get("error") is None


def test_the_name_on_disk_is_found_where_the_file_system_tells_the_forms_apart(tmp_path, monkeypatch):
    """Linux and Windows open "é" and "e" plus an accent as two names. macOS opens
    either, so this test makes every other system's rule: a name exists only when
    a folder listing holds it exactly."""
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / NFD_NAME).write_text("x")
    monkeypatch.setattr(Path, "exists", lambda self: self.name in os.listdir(self.parent))
    key = ("folder/" + NFC_NAME).encode()

    found = vault_history._disk_key(tmp_path, key)

    assert found == ("folder/" + NFD_NAME).encode()
    assert vault_history._disk_key(tmp_path, b"folder/other.md") == b"folder/other.md"


def test_a_respelled_name_is_joined_although_this_computer_edited_the_file(tmp_vault, as_computer):
    as_computer("a")
    saved = save("Alpha")
    on_disk = take_name_on_disk(tmp_vault, saved, NFC_NAME)
    other_line_with_spelling(tmp_vault, NFC_NAME, NFD_NAME)      # B only respells the name
    on_disk.write_bytes(on_disk.read_bytes() + b"\nedited on A\n")   # A edits the note

    save("Gamma")
    save("Delta")

    assert any(s.startswith("Synced from") for s in subjects(tmp_vault))
    assert vault_history.status(tmp_vault).get("error") is None


def test_two_names_that_differ_only_in_unicode_form_are_one_file(tmp_vault):
    nfc, nfd = NFC_NAME.encode(), NFD_NAME.encode()
    (tmp_vault / NFC_NAME).write_text("new text")
    blob = vault_history.Blob.from_string(b"old text")
    entries = {nfc: (0o100644, blob.id)}
    walked = {nfc: (1, 8, 1), nfd: (1, 8, 1)}                    # both names are on disk, as on Linux

    changes = vault_history._differences(tmp_vault, entries, walked=walked)

    assert list(changes) == [nfc]                                # one change, under the commit's spelling


def test_a_local_edit_made_while_files_arrive_is_still_an_outside_edit(tmp_vault, as_computer):
    a, b, alpha, beta = sync_in(tmp_vault, as_computer)
    (tmp_vault / "by-hand.md").write_text("typed in Obsidian")

    save("Gamma")

    subs = subjects(tmp_vault)
    assert f"Synced from {b.decode()}" in subs
    assert vault_history.OUTSIDE_MESSAGE in subs
    outside = next(c for c in commits(tmp_vault) if c.message.decode().startswith(vault_history.OUTSIDE_MESSAGE))
    assert files_changed(tmp_vault, outside) == ["by-hand.md"]   # and Beta is not in it


def test_another_computers_line_is_not_joined_until_all_of_it_has_arrived(tmp_vault, as_computer):
    a = as_computer("a")
    save("Alpha")
    b = as_computer("b")
    first = save("Beta")
    second = save("Delta")
    as_computer("a")
    held_back = Path(second["path"])
    text = held_back.read_bytes()                        # bytes: a text round trip would turn LF into CRLF on Windows
    held_back.unlink()                                   # the sync tool has not delivered it yet

    save("Gamma")

    assert f"Synced from {b.decode()}" not in subjects(tmp_vault)
    assert vault_history.OUTSIDE_MESSAGE in subjects(tmp_vault)   # Beta is recorded as what it looks like

    held_back.write_bytes(text)                          # now it arrives
    save("Epsilon")

    merge = next(c for c in commits(tmp_vault) if c.message.decode().startswith("Synced from"))
    assert merge.parents[1] == branches(tmp_vault)[b]
    assert files_changed(tmp_vault, merge) == [rel(tmp_vault, second)]


def test_a_second_write_does_not_join_the_same_line_twice(tmp_vault, as_computer):
    sync_in(tmp_vault, as_computer)
    save("Gamma")
    save("Delta")
    assert len([s for s in subjects(tmp_vault) if s.startswith("Synced from")]) == 1


def test_a_line_that_the_vault_contradicts_is_not_joined(tmp_vault, as_computer):
    """Both computers changed one note: the sync tool keeps one version, so the
    vault matches only one line, and recording a merge would lie."""
    a = as_computer("a")
    note = save("Shared")
    as_computer("b")
    api.patch(rel(tmp_vault, note), updates={"summary": "from b"})
    as_computer("a")
    Path(note["path"]).write_text(Path(note["path"]).read_text().replace("from b", "from a"))   # the other version won

    save("Gamma")

    assert not any(s.startswith("Synced from") for s in subjects(tmp_vault))


def test_the_history_shows_every_computers_commits(tmp_vault, as_computer):
    a, b, alpha, beta = sync_in(tmp_vault, as_computer)
    listed = vault_history.history(tmp_vault, beta["path"])
    assert [c["subject"].split(" (")[0] for c in listed] == ["Add document: Beta"]
    save("Gamma")
    # The merge only carries Beta's file over unchanged, so, as in `git log <file>`,
    # the commit that wrote it is the one the file's history shows.
    again = vault_history.history(tmp_vault, beta["path"])
    assert [c["subject"].split(" (")[0] for c in again] == ["Add document: Beta"]


def test_a_hash_from_another_computers_line_resolves(tmp_vault, as_computer):
    a, b, alpha, beta = sync_in(tmp_vault, as_computer)
    theirs = branches(tmp_vault)[b].decode()
    assert vault_history._resolve(repo(tmp_vault), theirs[:8]) == theirs.encode()
    assert "Beta" in vault_history.show(tmp_vault, theirs[:8], beta["path"])


def test_head_means_this_computers_branch(tmp_vault, as_computer):
    a, b, alpha, beta = sync_in(tmp_vault, as_computer)
    assert vault_history._resolve(repo(tmp_vault), "HEAD") == branches(tmp_vault)[a]


def test_undo_refuses_a_commit_that_holds_another_computers_changes(tmp_vault, as_computer):
    a, b, alpha, beta = sync_in(tmp_vault, as_computer)
    assert vault_history.before_write(tmp_vault, [beta["path"]]) is None   # joins the line, adds no outside commit
    with pytest.raises(vault_history.HistoryError, match="another computer"):
        vault_history.head_changes(tmp_vault)


def test_an_error_on_one_computer_does_not_show_on_another(tmp_vault, as_computer):
    as_computer("a")
    save("Alpha")
    vault_history._set_error(tmp_vault, "disk full")
    assert vault_history.status(tmp_vault)["state"] == "error"
    as_computer("b")
    assert vault_history.status(tmp_vault)["state"] == "on"


def test_a_branch_whose_objects_have_not_arrived_is_ignored(tmp_vault, as_computer):
    as_computer("a")
    save("Alpha")
    ghost = vault_history.history_dir(tmp_vault) / "refs" / "heads" / "c-deadbeef"
    ghost.write_text("1" * 40 + "\n")                      # the ref arrived before its commit

    saved = save("Beta")

    assert vault_history.status(tmp_vault)["state"] == "on"
    assert saved.get("commit")
    assert b"c-deadbeef" not in vault_history._tips(repo(tmp_vault))


def test_two_computers_never_share_a_file_that_both_write(tmp_vault, as_computer):
    """The point of the design: after each has written, no path in the store is
    one that both computers rewrote, so a sync tool has nothing to clash on."""
    a = as_computer("a")
    save("Alpha")
    before = {p: p.read_bytes() for p in vault_history.history_dir(tmp_vault).rglob("*") if p.is_file()}
    b = as_computer("b")
    save("Beta")
    changed = [p for p, data in before.items() if p.read_bytes() != data]
    assert changed == []        # B's write only added files


def test_reads_work_while_a_branch_is_missing_older_commits(tmp_vault, as_computer):
    """A sync tool can bring a branch and its newest commit before the older
    commits. The reads answer from the lines that are whole, and keep nothing
    from the partial walk, so the full answer returns once the sync ends."""
    as_computer("a")
    alpha = save("Alpha")
    b = as_computer("b")
    save("Beta")
    save("Gamma")
    store = vault_history.history_dir(tmp_vault) / "objects"
    parent = repo(tmp_vault)[branches(tmp_vault)[b]].parents[0].decode()
    object_file = store / parent[:2] / parent[2:]
    kept = object_file.read_bytes()
    object_file.unlink()                                 # B's tip stays; its parent has not arrived
    vault_history._commit_ids_cache.clear()
    vault_history._uid_index.clear()

    listed = vault_history.history(tmp_vault, alpha["path"])
    assert [c["subject"].split(" (")[0] for c in listed] == ["Add document: Alpha"]
    assert vault_history.find_path(tmp_vault, alpha["uid"]) == rel(tmp_vault, alpha)
    assert vault_history._uid_index == {}                # the partial answer was not kept

    object_file.write_bytes(kept)                        # the sync ends
    assert vault_history.find_path(tmp_vault, alpha["uid"]) == rel(tmp_vault, alpha)
    assert vault_history._uid_index


def test_a_write_works_while_another_computers_line_is_missing_older_commits(tmp_vault, as_computer):
    as_computer("a")
    save("Alpha")
    b = as_computer("b")
    save("Beta")
    save("Gamma")
    parent = repo(tmp_vault)[branches(tmp_vault)[b]].parents[0].decode()
    (vault_history.history_dir(tmp_vault) / "objects" / parent[:2] / parent[2:]).unlink()
    as_computer("a")

    saved = save("Delta")

    assert saved.get("commit")
    assert vault_history.status(tmp_vault)["state"] == "on"


def test_an_edit_is_seen_where_ctime_is_not_a_change_time(tmp_vault, monkeypatch):
    """Windows: st_ctime is the creation time, so an edit that keeps the size and
    the modification time leaves the stat signature unchanged. The cache must
    then not be trusted, or the edit is never committed before the next write."""
    import os
    monkeypatch.setattr(vault_history, "_ctime_is_change_time", lambda: False)
    save("History One")
    hand = tmp_vault / "by-hand.md"
    hand.write_text("aaaa")
    save("History Two")
    stat = hand.stat()
    hand.write_text("bbbb")
    os.utime(hand, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    save("History Three")
    r = repo(tmp_vault)
    assert blob_at(tmp_vault, r[tip(r)], "by-hand.md") == "bbbb"
