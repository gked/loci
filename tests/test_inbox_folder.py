"""The inbox folder was once called loci-stage; an existing one must survive the rename."""

from pathlib import Path

from loci import api
from loci.tools.inbox_folder import inbox_dir, legacy_leftovers
from loci.tools.vault_init import create_vault_structure


def _old_inbox(root: Path) -> Path:
    old = root / "loci-stage"
    old.mkdir()
    (old / "paper.pdf").write_bytes(b"%PDF")
    (old / ".inbox-plan.yaml").write_text("status: approved\n", encoding="utf-8")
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
    create_vault_structure(tmp_path / "vault")
    monkeypatch.setattr(api, "_vault_root", lambda: tmp_path / "vault")

    result = api.scan_inbox()

    assert (tmp_path / "loci-stage" / "paper.pdf").exists()
    assert legacy_leftovers(tmp_path / "loci-inbox") == ["paper.pdf"]
    assert [w["path"] for w in result["extraction_warnings"]] == ["loci-stage/"]
