"""
tests/test_skill_assembly.py
How read_skill and write_skill put a skill together: the packaged procedure
plus the user's additions from vault/skills/<skill>.md.

The design this replaces kept a full copy of every skill in ~/.claude/skills/
with a version check at the top, and that copy ran on its own whenever the
numbers matched — so nothing composed on the server side ever reached the
model. What these tests hold in place is the other half of the stub: that the
server really does append the user's file, says how the two halves combine,
and never lets write_skill touch the packaged procedure.
"""

from pathlib import Path

import pytest

from loci import api, skill_assembly
from loci.tools.vault_init import REFERENCES_DIR

SKILLS = ["loci-save", "loci-query", "loci-inbox", "loci-ingest-directory", "loci-daily"]


def _overlay(tmp_vault, skill="loci-save") -> Path:
    return skill_assembly.overlay_path(tmp_vault, skill)


# ---------------------------------------------------------------------------
# Frontmatter
# ---------------------------------------------------------------------------

def test_split_frontmatter_keeps_the_fences_on_the_frontmatter():
    fm, body = skill_assembly.split_frontmatter("---\nname: x\n---\nbody\n")

    assert fm == "---\nname: x\n---\n"
    assert body == "body\n"


def test_split_frontmatter_with_none_is_all_body():
    assert skill_assembly.split_frontmatter("just text\n") == ("", "just text\n")
    assert skill_assembly.split_frontmatter("---\nunterminated\n") == ("", "---\nunterminated\n")


# ---------------------------------------------------------------------------
# read_skill
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("skill", SKILLS)
def test_read_skill_returns_procedure_then_additions(tmp_vault, skill):
    out = api.read_skill(skill)

    procedure = skill_assembly.split_frontmatter(
        skill_assembly.canonical_path(skill).read_text(encoding="utf-8")
    )[1].strip()
    assert procedure in out
    assert out.index(procedure) < out.index(f"# {skill_assembly.OVERLAY_HEADING}")


def test_read_skill_strips_the_frontmatter():
    """The frontmatter is Claude Code's trigger metadata, already in the stub;
    in the assembled document it is noise ahead of the preamble."""
    out = api.read_skill("loci-save")

    assert not out.startswith("---")
    assert "description: >" not in out


def test_read_skill_appends_the_vault_overlay(tmp_vault):
    _overlay(tmp_vault).parent.mkdir(exist_ok=True)
    _overlay(tmp_vault).write_text("# mine\n\n- Always tag meeting notes #meeting.\n", encoding="utf-8", newline="\n")

    out = api.read_skill("loci-save")

    assert "Always tag meeting notes #meeting." in out
    assert out.rstrip().endswith("Always tag meeting notes #meeting.")


def test_read_skill_falls_back_to_the_seed_when_the_vault_has_no_overlay(tmp_vault):
    """The fixture vault has no meta/ at all — the shape of every vault seeded
    before the overlays existed. Falling back to the packaged seed matches what
    read_meta does, so the model still gets the seed's header to append under."""
    assert not _overlay(tmp_vault).exists()

    out = api.read_skill("loci-save")

    seed = (REFERENCES_DIR / "loci-save-user.md").read_text(encoding="utf-8").strip()
    assert seed in out


def test_read_skill_labels_the_seed_fallback_as_not_the_vault_file(tmp_vault):
    """A vault whose meta/ is missing looks identical to one that has never
    been seeded — a sync folder that remounted as an empty placeholder, say. The
    seed must not be presented as the user's file, or the model reports "no
    rules" and an append lands in the placeholder, colliding with the real file
    when it comes back."""
    assert not _overlay(tmp_vault).exists()

    out = api.read_skill("loci-save")
    heading = next(l for l in out.splitlines() if l.startswith(f"# {skill_assembly.OVERLAY_HEADING}"))

    assert "packaged default" in heading
    assert "not in the vault yet" in heading
    assert "could not be loaded" in heading


def test_read_skill_labels_a_real_overlay_as_the_vault_file(tmp_vault):
    _overlay(tmp_vault).parent.mkdir(exist_ok=True)
    _overlay(tmp_vault).write_text("# mine\n", encoding="utf-8", newline="\n")

    out = api.read_skill("loci-save")
    heading = next(l for l in out.splitlines() if l.startswith(f"# {skill_assembly.OVERLAY_HEADING}"))

    assert heading == f"# {skill_assembly.OVERLAY_HEADING} (`vault/skills/loci-save.md`)"
    assert "packaged default" not in out


def test_read_skill_never_names_a_pre_v14_overlay_path(tmp_vault):
    """The preamble and the "Your additions" heading both tell the model where
    the user's rules live, and they have to agree. A preamble built from the old
    directory and the new filename names a file that has existed under neither
    layout, and it is the first thing the model reads."""
    out = api.read_skill("loci-save")

    assert "vault/meta/" not in out
    assert out.split("---", 1)[0].count(skill_assembly.overlay_display("loci-save")) == 1


def test_read_skill_names_the_override_rule_and_the_lock(tmp_vault):
    """The preamble is the contract: user wins, except under 🔒 and where the
    save policy says otherwise. Both exceptions have to be stated, and the
    marker in the preamble has to be the one the procedures actually use."""
    out = api.read_skill("loci-save")
    preamble = out.split("---", 1)[0]

    assert "additions win" in preamble
    assert skill_assembly.PROTECTED in preamble
    assert f"## {skill_assembly.PROTECTED} Ground rule" in out


def test_read_skill_puts_behavior_yaml_above_the_additions(tmp_vault):
    """The additions win over the packaged procedure, but not over the user's
    effective save policy — behavior.yaml plus any review_before_save force, as
    read_meta(file="behavior") reports it. An addition that contradicts the
    policy (asking to confirm a new save the policy makes automatic) is the
    failure this sentence resolves: follow the policy, report the conflict."""
    preamble = api.read_skill("loci-save").split("---", 1)[0]

    assert "`vault/skills/behavior.yaml`" in preamble
    assert 'loci__read_meta(file="behavior")' in preamble
    assert "outranks the additions" in preamble
    assert "follow the policy" in preamble
    assert "tell the user in one line" in preamble


def test_read_skill_puts_behavior_yaml_above_the_additions_in_russian(tmp_vault, monkeypatch):
    monkeypatch.setenv("LOCI_LANGUAGE", "ru-RU")
    preamble = api.read_skill("loci-save").split("---", 1)[0]

    assert "`vault/skills/behavior.yaml`" in preamble
    assert 'loci__read_meta(file="behavior")' in preamble
    assert "главнее дополнений" in preamble
    assert "действуйте по политике" in preamble
    assert "одной строкой" in preamble


def test_read_skill_points_at_write_skill_with_the_right_name(tmp_vault):
    out = api.read_skill("loci-query")

    assert 'loci__write_skill(skill="loci-query"' in out


def test_read_skill_warns_that_content_replaces_and_names_append(tmp_vault):
    """The preamble is the only document the model is sure to have in front of
    it when the user says "from now on, ...". If it does not say that `content`
    replaces the file, the natural call wipes every rule already there."""
    preamble = api.read_skill("loci-save").split("---", 1)[0]

    assert "replaces" in preamble
    assert "append=True" in preamble


def test_read_skill_unknown_skill_raises(tmp_vault):
    with pytest.raises(FileNotFoundError):
        api.read_skill("loci-does-not-exist")


def test_read_skill_without_a_vault_says_so(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "absent" / "config.yml"))

    out = api.read_skill("loci-save")

    assert "Ground rule" in out
    assert "No vault is configured yet" in out


# ---------------------------------------------------------------------------
# write_skill
# ---------------------------------------------------------------------------

def test_write_skill_writes_the_overlay_and_only_the_overlay(tmp_vault):
    canonical = skill_assembly.canonical_path("loci-save")
    before = canonical.read_text(encoding="utf-8")

    path = api.write_skill("# mine\n\n- rule one\n", "loci-save")

    assert Path(path) == _overlay(tmp_vault)
    assert _overlay(tmp_vault).read_text(encoding="utf-8") == "# mine\n\n- rule one\n"
    assert canonical.read_text(encoding="utf-8") == before


def test_write_skill_is_visible_on_the_next_read(tmp_vault):
    api.write_skill("- rule one\n", "loci-save")

    assert "- rule one" in api.read_skill("loci-save")


def test_write_skill_creates_meta_if_missing(tmp_vault):
    assert not (tmp_vault / "meta").exists()

    api.write_skill("- rule one\n", "loci-inbox")

    assert _overlay(tmp_vault, "loci-inbox").read_text(encoding="utf-8") == "- rule one\n"


def test_write_skill_replaces_by_default(tmp_vault):
    api.write_skill("- rule one\n", "loci-save")
    api.write_skill("- rule two\n", "loci-save")

    assert _overlay(tmp_vault).read_text(encoding="utf-8") == "- rule two\n"


def test_write_skill_append_keeps_what_was_there(tmp_vault):
    api.write_skill("- rule one", "loci-save")
    api.write_skill("- rule two\n", "loci-save", append=True)

    assert _overlay(tmp_vault).read_text(encoding="utf-8") == "- rule one\n\n- rule two\n"


def test_write_skill_append_to_an_unseeded_vault_starts_from_the_seed(tmp_vault):
    """An append is "add a rule", and on a vault that predates the overlay the
    only place for it is under the seed's header — not a bare file that loses
    the explanation of what the file is for."""
    api.write_skill("- rule one\n", "loci-save", append=True)

    text = _overlay(tmp_vault).read_text(encoding="utf-8")
    assert text.startswith("# loci-save — your additions")
    assert text.rstrip().endswith("- rule one")


def test_write_skill_unknown_skill_raises_and_writes_nothing(tmp_vault):
    with pytest.raises(FileNotFoundError):
        api.write_skill("- rule\n", "loci-does-not-exist")

    assert not (tmp_vault / "meta").exists()


# ---------------------------------------------------------------------------
# Additions staleness: which procedure an overlay was written against
# ---------------------------------------------------------------------------

def _key(vault, tag="en"):
    return f"loci-save|{tag}|{skill_assembly._vault_id(vault)}"


def _stamps():
    import json

    return json.loads(skill_assembly.stamps_path().read_text(encoding="utf-8"))


def _age(key, sections, sha="f" * 64):
    import json

    data = _stamps()
    data[key].update(procedure_sha=sha, sections=list(sections))
    skill_assembly.stamps_path().write_text(json.dumps(data), encoding="utf-8")


def _note(out):
    return next(
        line for line in out.splitlines()
        if line.startswith("- Note: the packaged `loci-save`")
    )


def test_write_skill_stamps_every_shipped_language(tmp_vault, isolated_config):
    api.write_skill("- rule one\n", "loci-save")

    stamps = _stamps()
    assert stamps[_key(tmp_vault)]["procedure_sha"] == skill_assembly.procedure_digest("loci-save")
    assert stamps[_key(tmp_vault)]["sections"] == skill_assembly.procedure_sections("loci-save")
    assert stamps[_key(tmp_vault)]["loci_version"]
    assert stamps[_key(tmp_vault, "ru-RU")]["procedure_sha"] == skill_assembly.procedure_digest(
        "loci-save", "ru-RU"
    )
    assert stamps[_key(tmp_vault, "ru-RU")]["sections"] == skill_assembly.procedure_sections(
        "loci-save", "ru-RU"
    )


def test_an_unchanged_procedure_shows_no_staleness_line(tmp_vault, isolated_config):
    api.write_skill("- rule one\n", "loci-save")

    out = api.read_skill("loci-save")

    assert "procedure changed since these additions were written" not in out


def test_a_changed_procedure_is_noted_once_with_added_and_removed_headings(tmp_vault, isolated_config):
    api.write_skill("- rule one\n", "loci-save")
    current = skill_assembly.procedure_sections("loci-save")
    added, unchanged = current[1], current[0]
    _age(_key(tmp_vault), [s for s in current if s != added] + ["## Only An Old Section"])

    first = api.read_skill("loci-save")
    note = _note(first)
    assert f"added: {added}" in note
    assert "removed: ## Only An Old Section" in note
    assert unchanged not in note

    assert "procedure changed since these additions were written" not in api.read_skill("loci-save")


def test_a_second_changed_procedure_notifies_again(tmp_vault, isolated_config, monkeypatch):
    api.write_skill("- rule one\n", "loci-save")
    current = skill_assembly.procedure_sections("loci-save")
    _age(_key(tmp_vault), current, sha="f" * 64)

    monkeypatch.setattr(skill_assembly, "procedure_digest", lambda skill, language=None: "a" * 64)
    assert _note(api.read_skill("loci-save"))

    monkeypatch.setattr(skill_assembly, "procedure_digest", lambda skill, language=None: "b" * 64)
    assert _note(api.read_skill("loci-save"))


def test_write_skill_rearms_the_notice_after_it_was_shown(tmp_vault, isolated_config):
    api.write_skill("- rule one\n", "loci-save")
    current = skill_assembly.procedure_sections("loci-save")
    _age(_key(tmp_vault), current, sha="f" * 64)
    assert _note(api.read_skill("loci-save"))

    api.write_skill("- rule two\n", "loci-save")
    _age(_key(tmp_vault), current, sha="d" * 64)
    assert _note(api.read_skill("loci-save"))


def test_a_corrupt_stamp_file_is_ignored(tmp_vault, isolated_config):
    skill_assembly.stamps_path().write_text("{ not json", encoding="utf-8")

    assert "procedure changed" not in api.read_skill("loci-save")

    api.write_skill("- rule one\n", "loci-save")
    assert _key(tmp_vault) in _stamps()


def test_a_stamp_from_a_newer_loci_is_silent(tmp_vault, isolated_config):
    import json

    api.write_skill("- rule one\n", "loci-save")
    data = _stamps()
    data[_key(tmp_vault)].update(procedure_sha="f" * 64, loci_version="99.0.0")
    skill_assembly.stamps_path().write_text(json.dumps(data), encoding="utf-8")

    out = api.read_skill("loci-save")

    assert "procedure changed since these additions were written" not in out


def test_an_overlay_written_before_stamps_existed_is_left_alone(tmp_vault, isolated_config):
    _overlay(tmp_vault).parent.mkdir(exist_ok=True)
    _overlay(tmp_vault).write_text("- written by hand\n", encoding="utf-8", newline="\n")

    out = api.read_skill("loci-save")

    assert "procedure changed since these additions were written" not in out


def test_a_seed_fallback_shows_no_staleness_note(tmp_vault, isolated_config):
    api.write_skill("- rule one\n", "loci-save")
    _age(_key(tmp_vault), [], sha="f" * 64)
    _overlay(tmp_vault).unlink()

    out = api.read_skill("loci-save")

    assert "procedure changed since these additions were written" not in out


def test_the_russian_notice_names_russian_headings(tmp_vault, isolated_config, monkeypatch):
    api.write_skill("- rule one\n", "loci-save")
    ru = skill_assembly.procedure_sections("loci-save", "ru-RU")
    added = ru[1]
    _age(_key(tmp_vault, "ru-RU"), [s for s in ru if s != added] + ["## Старый раздел"])
    monkeypatch.setenv("LOCI_LANGUAGE", "ru-RU")

    out = api.read_skill("loci-save")

    note = next(
        line for line in out.splitlines()
        if line.startswith("- Примечание: поставляемая процедура `loci-save` изменилась")
    )
    assert f"добавлены: {added}" in note
    assert "удалены: ## Старый раздел" in note


def test_an_english_only_change_says_nothing_in_russian(tmp_vault, isolated_config, monkeypatch):
    api.write_skill("- rule one\n", "loci-save")
    _age(_key(tmp_vault), [], sha="f" * 64)

    monkeypatch.setenv("LOCI_LANGUAGE", "ru-RU")
    assert "изменилась" not in api.read_skill("loci-save")

    monkeypatch.delenv("LOCI_LANGUAGE")
    assert _note(api.read_skill("loci-save"))


def test_version_newer_ignores_prerelease_and_local_suffixes():
    assert skill_assembly._version_newer("0.12.0", "0.11.1")
    assert not skill_assembly._version_newer("0.11.0rc1", "0.11.0")
    assert not skill_assembly._version_newer("0.11.0+local", "0.11.0")
    assert not skill_assembly._version_newer("dev", "0.11.0")
    assert not skill_assembly._version_newer("0.11.0", "0.11")
    assert not skill_assembly._version_newer("0.11", "0.11.0")
    assert not skill_assembly._version_newer("9" * 4301, "0.11.0")


def test_a_wrong_shaped_stamp_does_not_crash_or_suppress_the_notice(tmp_vault, isolated_config):
    import json

    api.write_skill("- rule one\n", "loci-save")
    data = _stamps()
    data[_key(tmp_vault)].update(procedure_sha="f" * 64, sections=[1, 2])
    data[_key(tmp_vault)].pop("notified_sha", None)
    skill_assembly.stamps_path().write_text(json.dumps(data), encoding="utf-8")

    out = api.read_skill("loci-save")

    assert "procedure changed since these additions were written" in out


def test_stamps_are_scoped_to_the_vault(tmp_vault, isolated_config, tmp_path, monkeypatch):
    api.write_skill("- rule one\n", "loci-save")
    _age(_key(tmp_vault), [], sha="f" * 64)
    other = tmp_path / "other-vault"
    (other / "skills").mkdir(parents=True)
    (other / "skills" / "loci-save.md").write_text("- hand written\n", encoding="utf-8", newline="\n")
    (other / "skills" / "behavior.yaml").write_text("automatic_saving: true\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(other))

    out = api.read_skill("loci-save")
    assert "procedure changed since these additions were written" not in out

    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_vault))
    assert _note(api.read_skill("loci-save"))


def test_the_staleness_note_sits_above_the_additions_heading(tmp_vault, isolated_config):
    api.write_skill("- rule one\n", "loci-save")
    current = skill_assembly.procedure_sections("loci-save")
    _age(_key(tmp_vault), current, sha="f" * 64)

    out = api.read_skill("loci-save")

    assert out.index("Generated by Loci") < out.index("- Note:") < out.index("# Your additions")


def test_an_append_does_not_drop_a_pending_notice(tmp_vault, isolated_config):
    api.write_skill("- rule one\n", "loci-save")
    current = skill_assembly.procedure_sections("loci-save")
    _age(_key(tmp_vault), [s for s in current if s != current[1]] + ["## Old section"])

    api.write_skill("- appended rule\n", "loci-save", append=True)

    assert _note(api.read_skill("loci-save"))


def test_an_append_after_the_notice_moves_the_baseline(tmp_vault, isolated_config):
    api.write_skill("- rule one\n", "loci-save")
    current = skill_assembly.procedure_sections("loci-save")
    _age(_key(tmp_vault), current, sha="f" * 64)
    assert _note(api.read_skill("loci-save"))

    api.write_skill("- appended rule\n", "loci-save", append=True)

    record = _stamps()[_key(tmp_vault)]
    assert record["procedure_sha"] == skill_assembly.procedure_digest("loci-save")
    assert "notified_sha" not in record


def test_an_unreadable_stamp_file_is_not_overwritten(tmp_vault, isolated_config, monkeypatch):
    import builtins

    api.write_skill("- one\n", "loci-save")
    before = skill_assembly.stamps_path().read_text(encoding="utf-8")
    real_open = builtins.open

    def locked(file, *args, **kwargs):
        if str(file).endswith("skill-stamps.json"):
            raise PermissionError("held by another process")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", locked)

    api.write_skill("- two\n", "loci-save")
    out = api.read_skill("loci-save")

    assert skill_assembly.stamps_path().read_text(encoding="utf-8") == before
    assert "- two" in _overlay(tmp_vault).read_text(encoding="utf-8")
    assert "procedure changed" not in out


def test_a_stamp_failure_does_not_fail_write_skill_or_leave_a_temp_file(
    tmp_vault, isolated_config, monkeypatch
):
    from loci.tools import fs_retry

    def locked(src, dst):
        raise OSError("locked by another process")

    monkeypatch.setattr(fs_retry, "replace", locked)

    api.write_skill("- rule one\n", "loci-save")

    assert "- rule one" in _overlay(tmp_vault).read_text(encoding="utf-8")
    assert not list(skill_assembly.stamps_path().parent.glob("skill-stamps.json.*.tmp"))


def test_procedure_sections_skips_headings_inside_code_fences(monkeypatch):
    monkeypatch.setattr(
        skill_assembly,
        "_packaged_body",
        lambda skill, language=None: "## A\n```sh\n# a comment\n```\n## B\n",
    )

    assert skill_assembly.procedure_sections("loci-save") == ["## A", "## B"]


def test_procedure_sections_ignores_non_headings_and_tilde_fences(monkeypatch):
    monkeypatch.setattr(
        skill_assembly,
        "_packaged_body",
        lambda skill, language=None: "# A\n#1 not a heading\n~~~sh\n# inside tilde\n~~~\n## B\n",
    )

    assert skill_assembly.procedure_sections("loci-save") == ["# A", "## B"]


# ---------------------------------------------------------------------------
# The seeds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("skill", SKILLS)
def test_overlay_seed_carries_no_rules(skill):
    """The seed is appended to the skill verbatim, so anything instruction-
    shaped in it is a rule the user never wrote. Explanation and an empty
    section, nothing else — examples belong in the docs."""
    seed = (REFERENCES_DIR / skill_assembly.seed_filename(skill)).read_text(encoding="utf-8")

    rules = seed.split("## Rules", 1)[1].strip()
    assert rules == "_None yet._"
    assert skill in seed
    assert skill_assembly.PROTECTED in seed


@pytest.mark.parametrize("skill", SKILLS)
def test_overlay_seed_says_the_save_policy_outranks_it(skill):
    """The seed lands verbatim in the user's vault file, so its header states
    the same contract as the preamble: this file loses to the save policy."""
    seed = (REFERENCES_DIR / skill_assembly.seed_filename(skill)).read_text(encoding="utf-8")

    assert "`vault/skills/behavior.yaml`" in seed
    assert "outranks this file" in seed
    assert "review_before_save" in seed


def test_preamble_says_tool_names_vary_by_client():
    """Procedures write `loci__x`; Hermes shows `mcp_loci_x`, Claude `mcp__loci__x`.
    The preamble is where the model learns they are the same tools."""
    preamble = api.read_skill("loci-save").split("---", 1)[0]

    assert "mcp_loci_<tool>" in preamble
    assert "mcp__loci__<tool>" in preamble
