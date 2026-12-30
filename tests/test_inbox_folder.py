"""The inbox folder was once called loci-stage; an existing one must survive the rename."""

from pathlib import Path

import pytest

from loci import api
from loci.tools.inbox_folder import inbox_dir, legacy_leftovers
from loci.tools.vault_init import create_vault_structure


def _old_inbox(root: Path) -> Path:
    old = root / "loci-stage"
    old.mkdir()
    (old / "paper.pdf").write_bytes(b"%PDF")
    (old / ".inbox-plan.yaml").write_text("status: approved\nitems: []\n", encoding="utf-8")
    return old


def test_an_old_folder_is_renamed_with_its_files_and_plan(tmp_path):
    old = _old_inbox(tmp_path)

    new = inbox_dir(tmp_path)

    assert new == tmp_path / "loci-inbox"
    assert not old.exists()
    assert (new / "paper.pdf").read_bytes() == b"%PDF"
    assert (new / ".inbox-plan.yaml").exists()


def test_setting_up_a_vault_renames_the_old_folder(tmp_path):
    _old_inbox(tmp_path)

    create_vault_structure(tmp_path / "vault")

    assert (tmp_path / "loci-inbox" / "paper.pdf").exists()
    assert not (tmp_path / "loci-stage").exists()


def test_a_refused_rename_keeps_the_old_folder_in_use(tmp_path, monkeypatch):
    old = _old_inbox(tmp_path)

    def refuse(self, target):
        raise PermissionError("folder is open")

    monkeypatch.setattr(Path, "rename", refuse)

    assert inbox_dir(tmp_path) == old
    assert (old / "paper.pdf").exists()


def test_when_both_exist_nothing_moves_and_the_scan_says_so(tmp_path, monkeypatch):
    _old_inbox(tmp_path)
    (tmp_path / "loci-inbox").mkdir()
    (tmp_path / "loci-inbox" / "other.txt").write_text("new", encoding="utf-8")
    create_vault_structure(tmp_path / "vault")
    monkeypatch.setattr(api, "_vault_root", lambda: tmp_path / "vault")

    result = api.scan_inbox()

    assert (tmp_path / "loci-stage" / "paper.pdf").exists()
    assert legacy_leftovers(tmp_path / "loci-inbox") == [".inbox-plan.yaml", "paper.pdf"]
    assert [w["path"] for w in result["extraction_warnings"]] == ["loci-stage/"]


def test_an_empty_new_folder_still_receives_the_old_contents(tmp_path):
    _old_inbox(tmp_path)
    (tmp_path / "loci-inbox").mkdir()

    new = inbox_dir(tmp_path)

    assert (new / "paper.pdf").exists() and (new / ".inbox-plan.yaml").exists()
    assert legacy_leftovers(new) == []


def test_an_approved_plan_is_still_there_after_the_move(tmp_path, monkeypatch):
    _old_inbox(tmp_path)
    monkeypatch.setattr(api, "_vault_root", lambda: tmp_path / "vault")

    assert api.get_inbox_plan()["status"] == "approved"


def test_a_plan_left_behind_is_reported_when_reading_the_plan(tmp_path, monkeypatch):
    _old_inbox(tmp_path)
    (tmp_path / "loci-inbox").mkdir()
    (tmp_path / "loci-inbox" / "other.pdf").write_bytes(b"%PDF")
    monkeypatch.setattr(api, "_vault_root", lambda: tmp_path / "vault")

    result = api.get_inbox_plan()

    assert result["status"] == "no-plan"
    assert "2 item(s)" in result["extraction_warnings"][0]["error"]


def test_losing_the_rename_race_uses_the_new_folder(tmp_path, monkeypatch):
    _old_inbox(tmp_path)
    real = Path.rename

    def other_process_wins(self, target):
        real(self, target)
        raise FileNotFoundError(self)

    monkeypatch.setattr(Path, "rename", other_process_wins)

    assert inbox_dir(tmp_path) == tmp_path / "loci-inbox"


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")


def test_a_compatibility_link_is_not_reported_as_leftovers(tmp_path):
    (tmp_path / "loci-inbox").mkdir()
    (tmp_path / "loci-inbox" / "paper.pdf").write_bytes(b"%PDF")
    _link(tmp_path / "loci-stage", tmp_path / "loci-inbox")

    assert legacy_leftovers(inbox_dir(tmp_path)) == []


def test_a_link_to_a_missing_drive_is_not_replaced_by_an_empty_folder(tmp_path):
    _link(tmp_path / "loci-stage", tmp_path / "unmounted")

    create_vault_structure(tmp_path / "vault")

    assert not (tmp_path / "loci-inbox").exists()
    assert (tmp_path / "loci-stage").is_symlink()
