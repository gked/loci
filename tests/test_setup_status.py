"""
tests/test_setup_status.py
Setup and settings: the read-only setup_status report, the settings write
(update_behavior → vault/skills/behavior.yaml), and the read-only/destructive
annotation on every MCP tool.
"""

import pytest
import yaml

from loci import api, mcp_server as server
from loci.tools import behavior_rules


def _registered_tools():
    """The tools as FastMCP holds them, keyed by name."""
    return {t.name: t for t in server.mcp._tool_manager.list_tools()}


# ---------------------------------------------------------------------------
# setup_status
# ---------------------------------------------------------------------------

def test_setup_status_reports_vault_policy_version_and_items(tmp_vault):
    out = api.setup_status()
    assert out["vault"] == {"set": True, "path": str(tmp_vault)}
    assert out["automatic_saving"] is True
    assert out["ask_first"] == ["project"]      # packaged default, merged in
    assert out["version"] == api.app_version()

    ids = [item["id"] for item in out["items"]]
    assert ids == [
        "vault",
        "automatic-saving",
        "old-rules",
        "agent-instructions",
        "daily-summary",
        "app-permission",
    ]


def test_setup_status_reports_the_type_vocabulary(tmp_vault):
    """The settings card's ask-first checkboxes come from the same report."""
    out = api.setup_status()
    # Canonical types in ontology order, exactly as the registry serves them.
    assert out["types"][:5] == ["document", "article", "bookmark", "conversation", "project"]
    assert "task" in out["types"]
    assert "entity" in out["types"]
    assert "log" in out["types"]
    # Every ask-first name is a real type from the same vocabulary.
    assert set(out["ask_first"]) <= set(out["types"])


def test_setup_status_marks_the_three_undeterminable_items_unknown(tmp_vault):
    out = api.setup_status()
    by_id = {item["id"]: item for item in out["items"]}

    # Loci cannot see the agent instructions, the scheduled task, or the app
    # permission, so those carry done=null and a detail naming what to do.
    for key in ("agent-instructions", "daily-summary", "app-permission"):
        assert by_id[key]["done"] is None
        assert by_id[key]["detail"]

    # The three Loci can determine carry a real bool and a current-value detail.
    assert by_id["vault"]["done"] is True
    assert by_id["vault"]["detail"] == str(tmp_vault)
    assert by_id["automatic-saving"]["done"] is True
    assert "Automatic saving is on" in by_id["automatic-saving"]["detail"]
    assert by_id["old-rules"]["done"] is True


def test_setup_status_reports_a_missing_vault(monkeypatch):
    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    out = api.setup_status()
    assert out["vault"] == {"set": False, "path": None}
    # No vault file, so the packaged default still answers the policy fields.
    assert out["automatic_saving"] is True
    assert out["ask_first"] == ["project"]
    by_id = {item["id"]: item for item in out["items"]}
    assert by_id["vault"]["done"] is False


def test_setup_status_reads_a_hand_edited_string_false_as_off(tmp_vault):
    (tmp_vault / "skills" / "behavior.yaml").write_text(
        'automatic_saving: "false"\n', encoding="utf-8"
    )
    out = api.setup_status()
    assert out["automatic_saving"] is False
    by_id = {item["id"]: item for item in out["items"]}
    item = by_id["automatic-saving"]
    assert item["done"] is False
    assert "Automatic saving is off" in item["detail"]


def test_setup_status_flags_the_review_before_save_override(tmp_vault, monkeypatch):
    from loci import review_gate

    monkeypatch.setenv(review_gate.ENV_VAR, "true")
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    item = by_id["automatic-saving"]
    assert item["done"] is False
    assert "review_before_save" in item["detail"]
    assert "LOCI_REVIEW_BEFORE_SAVE" in item["detail"]


def test_setup_status_reports_review_forced_at_the_top_level(tmp_vault, monkeypatch):
    from loci import review_gate

    assert api.setup_status()["review_forced"] is False

    monkeypatch.setenv(review_gate.ENV_VAR, "true")
    assert api.setup_status()["review_forced"] is True


def test_setup_status_flags_an_old_rule_that_blocks_automatic_saving(tmp_vault):
    (tmp_vault / "skills" / "loci-save.md").write_text(
        "## Rules\n\n"
        "Do not write anything without asking me first.\n"
        "Keep titles short.\n",
        encoding="utf-8",
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    old = by_id["old-rules"]
    assert old["done"] is False
    assert "Do not write anything without asking me first." in old["detail"]
    assert "Keep titles short." not in old["detail"]


def test_setup_status_old_rules_done_with_no_blocking_line(tmp_vault):
    (tmp_vault / "skills" / "loci-save.md").write_text(
        "## Rules\n\nKeep titles short.\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is True
    assert by_id["old-rules"]["detail"] == "No rules block automatic saving."


def test_setup_status_old_rules_done_with_no_overlay(tmp_vault):
    # The fixture vault has no skills/loci-save.md, so there is nothing to change.
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is True


def test_old_rules_block_on_a_verb_plus_a_confirm_word(tmp_vault):
    (tmp_vault / "skills" / "loci-save.md").write_text(
        "## Rules\n\n"
        "Always confirm with me before saving.\n"
        "Ask me before you save anything.\n"
        "Don't save until I say yes.\n"
        "Do not save without my approval.\n",
        encoding="utf-8",
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is False
    detail = by_id["old-rules"]["detail"]
    for phrase in (
        "Always confirm with me before saving.",
        "Ask me before you save anything.",
        "Don't save until I say yes.",
        "Do not save without my approval.",
    ):
        assert phrase in detail


def test_old_rules_do_not_flag_a_verb_without_a_confirm_word(tmp_vault):
    (tmp_vault / "skills" / "loci-save.md").write_text(
        "## Rules\n\nDon't write summaries longer than 5 lines.\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is True


@pytest.mark.parametrize(
    "rule",
    [
        "Всегда подтверждай со мной перед сохранением.",
        "Спроси меня, прежде чем что-то сохранять.",
        "Не сохраняй, пока не скажу да.",
        "Не сохраняй без моего одобрения.",
    ],
)
def test_old_rules_block_on_russian_equivalents(tmp_vault, rule):
    (tmp_vault / "skills" / "loci-save.md").write_text(
        f"## Rules\n\n{rule}\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is False
    assert rule in by_id["old-rules"]["detail"]


@pytest.mark.parametrize(
    "rule",
    [
        "Спрашивай меня перед сохранением.",
        "Спрашивай перед записью.",
    ],
)
def test_old_rules_block_on_the_new_confirm_phrases(tmp_vault, rule):
    (tmp_vault / "skills" / "loci-save.md").write_text(
        f"## Rules\n\n{rule}\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is False
    assert rule in by_id["old-rules"]["detail"]


@pytest.mark.parametrize(
    "rule",
    [
        "Check with me before saving.",
        "Only save after I say so.",
        "Get my OK before saving.",
    ],
)
def test_old_rules_block_on_a_save_verb_plus_a_consent_phrase(tmp_vault, rule):
    # A save verb plus a consent phrase ("check with me", "I say so", "my OK")
    # is the user asking to be asked, so it blocks automatic saving.
    (tmp_vault / "skills" / "loci-save.md").write_text(
        f"## Rules\n\n{rule}\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is False
    assert rule in by_id["old-rules"]["detail"]


@pytest.mark.parametrize(
    "rule",
    [
        "Check for duplicates before saving.",
        "Check for duplicate titles before saving anything.",
    ],
)
def test_old_rules_do_not_flag_a_check_for_duplicates_rule(tmp_vault, rule):
    # "check" is not a consent word on its own: a rule to verify duplicates is
    # FOR automatic saving, not against it — the earlier false positive must
    # not come back with the new consent phrases.
    (tmp_vault / "skills" / "loci-save.md").write_text(
        f"## Rules\n\n{rule}\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is True


@pytest.mark.parametrize(
    "rule",
    [
        "Check for duplicates before saving.",
        "Before saving, search for duplicates.",
        "Do not ask before saving.",
        "Don't ask, just save.",
    ],
)
def test_old_rules_do_not_flag_the_standalone_before_check_triggers(tmp_vault, rule):
    # `before` and `check` are not confirm words on their own: these are rules
    # FOR automatic saving (verify duplicates, or don't ask), not against it.
    (tmp_vault / "skills" / "loci-save.md").write_text(
        f"## Rules\n\n{rule}\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is True


@pytest.mark.parametrize(
    "rule",
    [
        "Always save notes without asking me first.",
        "Never ask me before saving.",
        "Always save without checking with me before.",
        "Не спрашивай перед сохранением.",
        "Сохраняй заметки, не спрашивая меня.",
    ],
)
def test_old_rules_do_not_flag_a_rule_that_says_save_freely(tmp_vault, rule):
    (tmp_vault / "skills" / "loci-save.md").write_text(
        f"## Rules\n\n{rule}\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is True


def test_old_rules_still_flag_a_negated_save_without_asking(tmp_vault):
    # "do not write … without asking" negates the save, not the asking: the user
    # is asking to be asked, so this still blocks automatic saving.
    (tmp_vault / "skills" / "loci-save.md").write_text(
        "## Rules\n\nDo not write anything without asking me first.\n", encoding="utf-8"
    )
    by_id = {item["id"]: item for item in api.setup_status()["items"]}
    assert by_id["old-rules"]["done"] is False
    assert "Do not write anything without asking me first." in by_id["old-rules"]["detail"]


def test_setup_status_tool_answers_without_a_vault(monkeypatch):
    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    out = server.setup_status()
    assert out["vault"]["set"] is False


def test_test_loci_saves_finds_and_removes_the_throwaway_note(tmp_vault):
    result = server.test_loci()

    assert result["saved"]
    assert result["found"] is True
    assert result["removed"] is True
    # The note is gone: reading its uid back fails, and no file carries it.
    with pytest.raises(FileNotFoundError):
        api.get(result["saved"])
    assert not list(tmp_vault.glob("loci-setup-check*.md"))


# ---------------------------------------------------------------------------
# update_behavior (the settings write)
# ---------------------------------------------------------------------------

def test_update_behavior_round_trips_and_preserves_types(tmp_vault):
    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.write_text(
        "automatic_saving: false\n"
        "ask_first: [project]\n"
        "types:\n"
        "  document:\n"
        "    automatic_saving: false\n"
        "custom_key: keep-me\n",
        encoding="utf-8",
    )

    result = api.update_behavior(True, ["task"])

    assert result["automatic_saving"] is True
    assert result["ask_first"] == ["task"]

    saved = yaml.safe_load(policy.read_text(encoding="utf-8"))
    assert saved["automatic_saving"] is True
    assert saved["ask_first"] == ["task"]
    assert saved["types"] == {"document": {"automatic_saving": False}}
    assert saved["custom_key"] == "keep-me"

    # The review gate now reads the new values through the same loader.
    rules = behavior_rules.load(tmp_vault)
    assert rules["automatic_saving"] is True
    assert rules["ask_first"] == ["task"]
    assert rules["types"] == {"document": {"automatic_saving": False}}


def test_update_behavior_creates_the_file_when_absent(tmp_vault):
    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.unlink()

    result = api.update_behavior(False)

    assert result["automatic_saving"] is False
    assert result["ask_first"] == ["project"]      # packaged default when omitted

    saved = yaml.safe_load(policy.read_text(encoding="utf-8"))
    assert saved["automatic_saving"] is False
    assert saved["ask_first"] == ["project"]
    assert saved["types"] == {}


def test_update_behavior_leaves_ask_first_when_omitted(tmp_vault):
    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.write_text("automatic_saving: true\nask_first: [project, task]\n", encoding="utf-8")

    api.update_behavior(False)

    saved = yaml.safe_load(policy.read_text(encoding="utf-8"))
    assert saved["automatic_saving"] is False
    assert saved["ask_first"] == ["project", "task"]


def test_update_behavior_can_clear_ask_first(tmp_vault):
    api.update_behavior(True, [])
    saved = yaml.safe_load((tmp_vault / "skills" / "behavior.yaml").read_text(encoding="utf-8"))
    assert saved["ask_first"] == []


def test_update_behavior_refuses_an_unknown_ask_first_type(tmp_vault):
    policy = tmp_vault / "skills" / "behavior.yaml"
    before = policy.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="Valid types"):
        api.update_behavior(True, ["not-a-type"])

    assert policy.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "damaged",
    [
        "automatic_saving: [unclosed\n",  # YAML syntax error
        "- just\n- a list\n",              # a mapping is required, not a list
        "just a string\n",                 # nor a scalar
    ],
)
def test_update_behavior_refuses_a_damaged_behavior_yaml(tmp_vault, damaged):
    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.write_text(damaged, encoding="utf-8")

    with pytest.raises(ValueError, match="behavior.yaml"):
        api.update_behavior(True, ["task"])

    assert policy.read_text(encoding="utf-8") == damaged


@pytest.mark.parametrize(
    "content",
    [
        "",                        # an empty file
        "# just a comment\n",      # comments only
        "\n\n# a comment-only file\n# with blank lines\n",
    ],
)
def test_update_behavior_treats_an_empty_file_as_the_default(tmp_vault, content):
    """An empty (or comment-only) behavior.yaml is the default, not an error:
    the write seeds the file instead of refusing "not a YAML mapping"."""
    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.write_text(content, encoding="utf-8")

    result = api.update_behavior(False, ["task"])

    assert result["automatic_saving"] is False
    assert result["ask_first"] == ["task"]
    saved = yaml.safe_load(policy.read_text(encoding="utf-8"))
    assert saved["automatic_saving"] is False
    assert saved["ask_first"] == ["task"]
    assert saved["types"] == {}


def test_update_behavior_tool_refuses_without_user_confirmed(tmp_vault):
    before = (tmp_vault / "skills" / "behavior.yaml").read_text(encoding="utf-8")
    result = server.update_behavior(False, ["task"], user_confirmed=False)
    assert "error" in result
    after = (tmp_vault / "skills" / "behavior.yaml").read_text(encoding="utf-8")
    assert after == before


def test_update_behavior_tool_writes_with_user_confirmed(tmp_vault):
    result = server.update_behavior(False, ["task"], user_confirmed=True)
    assert result["automatic_saving"] is False
    assert result["ask_first"] == ["task"]


# ---------------------------------------------------------------------------
# Tool labels: every tool is read-only or destructive
# ---------------------------------------------------------------------------

def test_every_tool_has_a_read_only_or_destructive_annotation():
    bad = []
    for name, tool in _registered_tools().items():
        annotations = tool.annotations
        if annotations is None:
            bad.append(f"{name}: no annotation")
            continue
        read_only = bool(annotations.readOnlyHint)
        destructive = bool(annotations.destructiveHint)
        if read_only == destructive:  # both False, or both True
            bad.append(f"{name}: readOnly={read_only} destructive={destructive}")
    assert bad == []


def test_get_inbox_content_batch_is_marked_destructive():
    """get_inbox_content_batch reopens the two-hour no-question batch window, so
    it must not be labelled read-only."""
    tool = _registered_tools()["get_inbox_content_batch"]
    assert tool.annotations.destructiveHint is True
    assert not tool.annotations.readOnlyHint
