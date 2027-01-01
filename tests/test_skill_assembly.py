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

# Declared overrides in the overlay frontmatter
# ---------------------------------------------------------------------------

OVERRIDE_FM = "---\noverrides: [review_before_save]\n---\n\n- Ask before saving a new note.\n"


def _write_overlay(tmp_vault, text):
    _overlay(tmp_vault).parent.mkdir(exist_ok=True)
    _overlay(tmp_vault).write_text(text, encoding="utf-8", newline="\n")


def test_an_overlay_override_frontmatter_is_not_shown_as_prose(tmp_vault):
    _write_overlay(tmp_vault, OVERRIDE_FM)

    out = api.read_skill("loci-save")

    assert "- Ask before saving a new note." in out
    assert "overrides: [review_before_save]" not in out


def test_a_declared_override_that_disagrees_with_the_policy_is_flagged(tmp_vault, monkeypatch):
    """review_before_save off with automatic_saving on: the file says it overrides
    a knob the policy does not have on, and the policy outranks the file."""
    from loci import review_gate

    monkeypatch.delenv(review_gate.ENV_VAR, raising=False)
    _write_overlay(tmp_vault, OVERRIDE_FM)

    out = api.read_skill("loci-save")

    assert "declares an override of `review_before_save`" in out
    assert "tell the user in one line" in out


def test_generated_override_note_sits_above_the_additions_heading(tmp_vault):
    _write_overlay(tmp_vault, OVERRIDE_FM)

    out = api.read_skill("loci-save")

    assert (
        out.index("Generated by Loci")
        < out.index("declares an override")
        < out.index("# Your additions")
    )


def test_a_declared_override_that_agrees_shows_no_line(tmp_vault, monkeypatch):
    from loci import review_gate

    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    _write_overlay(tmp_vault, OVERRIDE_FM)

    out = api.read_skill("loci-save")

    assert "declares an override" not in out
    assert "- Ask before saving a new note." in out


def test_a_declared_override_is_flagged_in_russian(tmp_vault, monkeypatch):
    from loci import review_gate

    monkeypatch.delenv(review_gate.ENV_VAR, raising=False)
    monkeypatch.setenv("LOCI_LANGUAGE", "ru-RU")
    _write_overlay(tmp_vault, OVERRIDE_FM)

    out = api.read_skill("loci-save")

    assert "переопределение `review_before_save` расходится" in out
    assert "одной строкой" in out


def test_a_declared_automatic_saving_override_is_silent_while_saving_is_automatic(tmp_vault):
    _write_overlay(tmp_vault, "---\noverrides: [automatic_saving]\n---\n\n- Never save automatically.\n")

    out = api.read_skill("loci-save")

    assert "declares an override" not in out


def test_a_declared_automatic_saving_override_is_flagged_when_saving_is_manual(tmp_vault):
    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.write_text("automatic_saving: false\n", encoding="utf-8", newline="\n")
    _write_overlay(tmp_vault, "---\noverrides: [automatic_saving]\n---\n\n- Keep saving automatically.\n")

    out = api.read_skill("loci-save")

    assert "declares an override of `automatic_saving`" in out


def test_a_declared_automatic_saving_override_is_flagged_when_review_is_forced(tmp_vault, monkeypatch):
    from loci import review_gate

    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    _write_overlay(tmp_vault, "---\noverrides: [automatic_saving]\n---\n\n- Keep saving automatically.\n")

    out = api.read_skill("loci-save")

    assert "declares an override of `automatic_saving`" in out


def test_a_declared_ask_first_override_follows_the_list_and_the_force(tmp_vault, monkeypatch):
    from loci import review_gate

    body = "---\noverrides: [ask_first]\n---\n\n- Ask before saving projects.\n"
    _write_overlay(tmp_vault, body)

    # The packaged default has ask_first: [project], so the stance is present.
    assert "declares an override" not in api.read_skill("loci-save")

    (tmp_vault / "skills" / "behavior.yaml").write_text(
        "automatic_saving: true\nask_first: []\n", encoding="utf-8", newline="\n"
    )
    assert "declares an override of `ask_first`" in api.read_skill("loci-save")

    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    assert "declares an override" not in api.read_skill("loci-save")


def test_frontmatter_without_overrides_is_shown_as_prose(tmp_vault):
    text = "---\ntags: [a]\n---\n\n- a rule\n"
    _write_overlay(tmp_vault, text)

    out = api.read_skill("loci-save")

    assert "tags: [a]" in out
    assert "- a rule" in out
    assert "override knob" not in out


def test_malformed_or_scalar_overrides_are_shown_as_prose(tmp_vault):
    _write_overlay(tmp_vault, "---\noverrides: [unclosed\n---\n\n- a rule\n")
    assert "overrides: [unclosed" in api.read_skill("loci-save")

    _write_overlay(tmp_vault, "---\noverrides: review_before_save\n---\n\n- a rule\n")
    assert "overrides: review_before_save" in api.read_skill("loci-save")


def test_an_invalid_yaml_value_in_a_leading_block_does_not_crash(tmp_vault):
    """PyYAML constructors raise ValueError on a bad date; the overlay is prose."""
    raw = "---\ndate: 2026-02-30\n---\n\n- a rule\n"
    _write_overlay(tmp_vault, raw)

    out = api.read_skill("loci-save")
    assert "date: 2026-02-30" in out

    api.write_skill("- replaced\n", "loci-save")
    api.write_skill("- appended\n", "loci-save", append=True)
    assert "- appended" in _overlay(tmp_vault).read_text(encoding="utf-8")


def test_mixed_overrides_block_is_warned_about(tmp_vault):
    text = "---\noverrides: [ask_first]\ntags: [x]\n---\n\n- a rule\n"
    api.write_skill(text, "loci-save")

    assert "tags: [x]" in api.read_skill("loci-save")
    assert skill_assembly.override_warnings(text) == [
        "`overrides` must be the only key in its frontmatter block"
    ]


def test_clearing_overrides_with_a_leading_blank_line_still_clears(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("\n---\noverrides: []\n---\n\n- rule\n", "loci-save")

    text = _overlay(tmp_vault).read_text(encoding="utf-8")
    assert "review_before_save" not in text
    assert "declares an override" not in api.read_skill("loci-save")


def test_an_appended_overrides_block_keeps_the_existing_body_as_written(tmp_vault):
    api.write_skill("---\noverrides: [review_before_save]\n---\n\n- one\n", "loci-save")
    api.write_skill("---\noverrides: [ask_first]\n---\n\n- two\n", "loci-save", append=True)

    assert _overlay(tmp_vault).read_text(encoding="utf-8") == (
        "---\noverrides: [review_before_save, ask_first]\n---\n\n- one\n\n- two\n"
    )


def test_an_overrides_only_append_adds_no_blank_tail(tmp_vault):
    api.write_skill("- one\n", "loci-save")
    api.write_skill("---\noverrides: [ask_first]\n---\n", "loci-save", append=True)

    assert _overlay(tmp_vault).read_text(encoding="utf-8") == (
        "---\noverrides: [ask_first]\n---\n- one\n"
    )


def test_clearing_overrides_with_a_leading_crlf_still_clears(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("\r\n---\r\noverrides: []\r\n---\r\n\r\n- rule\r\n", "loci-save")

    assert "review_before_save" not in _overlay(tmp_vault).read_text(encoding="utf-8")


def test_replacing_a_non_utf8_overlay_does_not_raise(tmp_vault):
    _overlay(tmp_vault).parent.mkdir(exist_ok=True)
    _overlay(tmp_vault).write_bytes(b"\xff\xfe- old cp1251 rule\n")

    api.write_skill("- replaced\n", "loci-save")

    assert "replaced" in _overlay(tmp_vault).read_text(encoding="utf-8")


def test_stances_are_judged_at_the_top_level_not_per_type(tmp_vault):
    (tmp_vault / "skills" / "behavior.yaml").write_text(
        "automatic_saving: true\nask_first: []\n"
        "types:\n  document:\n    subtypes:\n      note:\n        automatic_saving: false\n",
        encoding="utf-8", newline="\n",
    )
    _write_overlay(tmp_vault, "---\noverrides: [ask_first]\n---\n\n- a rule\n")

    assert "declares an override of `ask_first`" in api.read_skill("loci-save")


def test_prose_that_starts_with_a_horizontal_rule_is_not_eaten(tmp_vault):
    text = "---\n- a rule between rules\n---\n\n- another rule\n"
    _write_overlay(tmp_vault, text)

    out = api.read_skill("loci-save")

    assert "- a rule between rules" in out
    assert "- another rule" in out


def test_split_frontmatter_ignores_a_bom_and_a_fence_at_end_of_file():
    assert skill_assembly.split_frontmatter("\ufeff---\noverrides: [a]\n---\nbody\n") == (
        "---\noverrides: [a]\n---\n",
        "body\n",
    )
    assert skill_assembly.split_frontmatter("---\noverrides: [a]\n---") == (
        "---\noverrides: [a]\n---\n",
        "",
    )


def test_appended_frontmatter_joins_the_top_block(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("---\noverrides: [ask_first]\n---\n\n- Second rule\n", "loci-save", append=True)

    text = _overlay(tmp_vault).read_text(encoding="utf-8")

    assert text.startswith("---\noverrides: [review_before_save, ask_first]\n---\n")
    assert text.count("overrides:") == 1
    assert "- Second rule" in text


def test_replacing_the_additions_keeps_their_overrides(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("- replaced rule\n", "loci-save")

    text = _overlay(tmp_vault).read_text(encoding="utf-8")

    assert text.startswith("---\noverrides: [review_before_save]\n---")
    assert "- replaced rule" in text and "Ask before saving" not in text


def test_replacing_with_an_empty_overrides_list_clears_them(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("---\noverrides: []\n---\n\n- replaced rule\n", "loci-save")

    assert "declares an override" not in api.read_skill("loci-save")
    assert "overrides: []" in _overlay(tmp_vault).read_text(encoding="utf-8")


def test_an_unknown_override_knob_is_reported_and_ignored(tmp_vault):
    _write_overlay(tmp_vault, "---\noverrides: [not_a_knob]\n---\n\n- a rule\n")

    out = api.read_skill("loci-save")

    assert "Unknown override knob `not_a_knob`" in out
    assert "automatic_saving, ask_first, review_before_save" in out
    assert "- a rule" in out


def test_an_unknown_override_knob_is_reported_in_russian(tmp_vault, monkeypatch):
    monkeypatch.setenv("LOCI_LANGUAGE", "ru-RU")
    _write_overlay(tmp_vault, "---\noverrides: [not_a_knob]\n---\n\n- a rule\n")

    out = api.read_skill("loci-save")

    assert "Неизвестный ключ переопределения `not_a_knob`" in out


def test_write_skill_append_keeps_the_override_frontmatter_first(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("- Second rule\n", "loci-save", append=True)

    text = _overlay(tmp_vault).read_text(encoding="utf-8")

    assert text.startswith("---\noverrides: [review_before_save]\n---")
    assert text.rstrip().endswith("- Second rule")


def test_a_block_mixing_overrides_with_other_keys_is_shown_as_prose(tmp_vault):
    _write_overlay(tmp_vault, "---\noverrides: [ask_first]\ntags: [x]\n---\n\n- a rule\n")

    out = api.read_skill("loci-save")

    assert "tags: [x]" in out
    assert "declares an override" not in out

    api.write_skill("---\noverrides: [automatic_saving]\n---\n\n- new rule\n", "loci-save", append=True)
    saved = _overlay(tmp_vault).read_text(encoding="utf-8")
    assert "tags: [x]" in saved and "- a rule" in saved


def test_overrides_frontmatter_round_trips_odd_names():
    names = ["weird]name", "a, b", "review_before_save"]
    text = skill_assembly._overrides_frontmatter(names)

    known, unknown, _ = skill_assembly.split_overlay(text + "\n- r\n")

    assert known == ["review_before_save"]
    assert unknown == ["weird]name", "a, b"]


def test_override_warnings_ignores_prose_that_mentions_overrides():
    assert skill_assembly.override_warnings("---\noverrides are fine\n---\n\n- r\n") == []


def test_override_warnings_detects_quoted_or_indented_overrides_keys():
    assert skill_assembly.override_warnings('---\n"overrides": [unclosed\n---\n\n- r\n')
    assert skill_assembly.override_warnings("---\n  overrides: [unclosed\n---\n\n- r\n")


def test_packaged_ask_first_is_the_packaged_default():
    from loci.tools import behavior_rules

    assert behavior_rules.packaged_ask_first() == ["project"]


def test_crlf_override_frontmatter_is_recognized(tmp_vault):
    _overlay(tmp_vault).parent.mkdir(exist_ok=True)
    _overlay(tmp_vault).write_bytes(
        b"---\r\noverrides: [review_before_save]\r\n---\r\n\r\n- crlf rule\r\n"
    )

    out = api.read_skill("loci-save")

    assert "declares an override of `review_before_save`" in out
    assert "- crlf rule" in out
    assert "overrides: [review_before_save]" not in out


def test_a_manual_policy_satisfies_the_review_and_ask_first_stances(tmp_vault):
    (tmp_vault / "skills" / "behavior.yaml").write_text(
        "automatic_saving: false\nask_first: []\n", encoding="utf-8", newline="\n"
    )
    _write_overlay(tmp_vault, "---\noverrides: [review_before_save, ask_first]\n---\n\n- a rule\n")

    out = api.read_skill("loci-save")

    assert "declares an override of `review_before_save`" not in out
    assert "declares an override of `ask_first`" not in out


def test_replacing_with_another_frontmatter_block_keeps_the_declaration(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("---\ntags: [a]\n---\n\n- rule\n", "loci-save")

    text = _overlay(tmp_vault).read_text(encoding="utf-8")

    assert text.startswith("---\noverrides: [review_before_save]\n---\n")
    assert "tags: [a]" in text


def test_replacing_with_a_mixed_block_keeps_the_declaration(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("---\noverrides: [ask_first]\ntags: [x]\n---\n\n- rule\n", "loci-save")

    text = _overlay(tmp_vault).read_text(encoding="utf-8")

    assert text.startswith("---\noverrides: [review_before_save]\n---\n")
    assert "tags: [x]" in text


def test_appending_overrides_to_a_bom_prefixed_overlay_drops_the_bom(tmp_vault):
    _overlay(tmp_vault).parent.mkdir(exist_ok=True)
    _overlay(tmp_vault).write_bytes("\ufeff- existing\n".encode("utf-8"))

    api.write_skill("---\noverrides: [ask_first]\n---\n\n- new\n", "loci-save", append=True)

    text = _overlay(tmp_vault).read_text(encoding="utf-8")
    assert text.startswith("---\noverrides: [ask_first]\n---\n")
    assert "\ufeff" not in text


def test_appending_an_empty_overrides_list_clears_the_declaration(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("---\noverrides: []\n---\n\n- Second rule\n", "loci-save", append=True)

    text = _overlay(tmp_vault).read_text(encoding="utf-8")

    assert "overrides:" not in text
    assert "- Second rule" in text


def test_a_non_string_knob_is_reported_and_does_not_clear_on_append(tmp_vault):
    api.write_skill(OVERRIDE_FM, "loci-save")
    api.write_skill("---\noverrides: [123]\n---\n\n- Second rule\n", "loci-save", append=True)

    text = _overlay(tmp_vault).read_text(encoding="utf-8")
    assert "review_before_save" in text
    assert "123" in text
    assert "Unknown override knob `123`" in api.read_skill("loci-save")


def test_a_non_list_ask_first_keeps_the_ask_first_stance(tmp_vault):
    (tmp_vault / "skills" / "behavior.yaml").write_text(
        "automatic_saving: true\nask_first: 5\n", encoding="utf-8", newline="\n"
    )
    _write_overlay(tmp_vault, "---\noverrides: [ask_first]\n---\n\n- a rule\n")

    assert "declares an override of `ask_first`" not in api.read_skill("loci-save")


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
