"""
tests/test_behavior_rules.py
The per-type save rule: behavior.yaml, its loader/resolver, and how review_gate.check
consults it. PR 3 turns automatic saving on by default — every type saves automatically
unless the policy marks it ask-first.
"""

from pathlib import Path

import pytest
import yaml

from loci import review_gate
from loci.tools import behavior_rules, vault_init
from loci.tools.type_registry import REFERENCES_DIR, reset_registry


@pytest.fixture(autouse=True)
def _clean_type_registry():
    """save_is_automatic reads the type registry to walk inheritance; reset the
    singleton around every test so a user type defined in one cannot leak into the next."""
    reset_registry()
    yield
    reset_registry()


def _write_policy(monkeypatch, tmp_path, content):
    """Point LOCI_VAULT_ROOT at a fresh vault whose skills/behavior.yaml holds `content`
    (or none, when content is None — so load() falls back to the packaged default)."""
    vault = tmp_path / "vault"
    (vault / "skills").mkdir(parents=True, exist_ok=True)
    if content is not None:
        (vault / "skills" / "behavior.yaml").write_text(content, encoding="utf-8")
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(vault))
    return vault


# ---------------------------------------------------------------------------
# load()
# ---------------------------------------------------------------------------

def test_load_falls_back_to_the_packaged_default_when_the_file_is_missing(tmp_path):
    vault = tmp_path / "vault"
    (vault / "skills").mkdir(parents=True)
    rules = behavior_rules.load(vault)
    assert rules["automatic_saving"] is True
    assert rules["ask_first"] == ["project"]


def test_load_reads_the_vault_file_over_the_packaged(tmp_path):
    vault = tmp_path / "vault"
    (vault / "skills").mkdir(parents=True)
    (vault / "skills" / "behavior.yaml").write_text("automatic_saving: true\n", encoding="utf-8")
    rules = behavior_rules.load(vault)
    assert rules["automatic_saving"] is True
    assert rules["ask_first"] == ["project"]     # a key the user omitted keeps its default


def test_load_falls_back_on_a_malformed_vault_file(tmp_path):
    vault = tmp_path / "vault"
    (vault / "skills").mkdir(parents=True)
    (vault / "skills" / "behavior.yaml").write_text(": : not yaml : [", encoding="utf-8")
    assert behavior_rules.load(vault)["automatic_saving"] is True


def test_load_falls_back_on_a_non_mapping_vault_file(tmp_path):
    vault = tmp_path / "vault"
    (vault / "skills").mkdir(parents=True)
    (vault / "skills" / "behavior.yaml").write_text("- just\n- a list\n", encoding="utf-8")
    assert behavior_rules.load(vault)["automatic_saving"] is True


# ---------------------------------------------------------------------------
# save_is_automatic()
# ---------------------------------------------------------------------------

def test_the_global_default_is_automatic(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, None)      # no file -> packaged default
    assert behavior_rules.save_is_automatic("document") is True


def test_the_global_automatic_saving_decides_when_nothing_more_specific(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, "automatic_saving: false\n")
    assert behavior_rules.save_is_automatic("document") is False
    _write_policy(monkeypatch, tmp_path, "automatic_saving: true\n")
    assert behavior_rules.save_is_automatic("document") is True


def test_an_ask_first_type_never_saves_automatically(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, "automatic_saving: true\nask_first: [project]\n")
    assert behavior_rules.save_is_automatic("project") is False
    assert behavior_rules.save_is_automatic("document") is True


def test_a_non_list_ask_first_falls_back_to_the_packaged_default(monkeypatch, tmp_path):
    """A hand-edited `ask_first: 5` must not make the membership test raise; it is
    treated as not overridden, so the packaged `ask_first: [project]` applies."""
    _write_policy(monkeypatch, tmp_path, "automatic_saving: true\nask_first: 5\n")
    assert behavior_rules.save_is_automatic("project") is False
    assert behavior_rules.save_is_automatic("document") is True


def test_a_per_type_override_beats_the_global(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, (
        "automatic_saving: false\n"
        "types:\n"
        "  document:\n"
        "    automatic_saving: true\n"
    ))
    assert behavior_rules.save_is_automatic("document") is True
    assert behavior_rules.save_is_automatic("task") is False


def test_a_per_subtype_override_beats_the_type_and_the_global(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, (
        "automatic_saving: true\n"
        "types:\n"
        "  document:\n"
        "    automatic_saving: true\n"
        "    subtypes:\n"
        "      essay:\n"
        "        automatic_saving: false\n"
    ))
    assert behavior_rules.save_is_automatic("document", "essay") is False
    assert behavior_rules.save_is_automatic("document", "note") is True


def test_a_subtype_rule_works_without_a_type_rule(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, (
        "automatic_saving: false\n"
        "types:\n"
        "  document:\n"
        "    subtypes:\n"
        "      note:\n"
        "        automatic_saving: true\n"
    ))
    assert behavior_rules.save_is_automatic("document", "note") is True
    assert behavior_rules.save_is_automatic("document", "essay") is False
    assert behavior_rules.save_is_automatic("document") is False


def test_a_user_type_inherits_its_parents_ask_first_rule(monkeypatch, tmp_path):
    """client-project extends project; a custom type inherits the rule of the type it
    extends, so ask_first: [project] refuses client-project even with automatic_saving on."""
    vault = tmp_path / "vault"
    (vault / "skills").mkdir(parents=True, exist_ok=True)
    (vault / "meta").mkdir(parents=True, exist_ok=True)
    # A vault copy of the ontology must be complete: get_registry() only reads
    # ontology-user.yaml alongside an ontology.yaml that exists in the vault.
    (vault / "meta" / "ontology.yaml").write_text(
        (REFERENCES_DIR / "ontology.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (vault / "meta" / "ontology-user.yaml").write_text(
        "types:\n"
        "  - name: client-project\n"
        "    extends: project\n"
        "    description: A client project.\n",
        encoding="utf-8",
    )
    (vault / "skills" / "behavior.yaml").write_text(
        "automatic_saving: true\nask_first: [project]\n", encoding="utf-8")
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(vault))
    assert behavior_rules.save_is_automatic("client-project") is False


def test_a_user_type_inherits_its_parents_subtype_rule(monkeypatch, tmp_path):
    """spec extends document; a custom type inherits the subtype rules of the type
    it extends, so a per-subtype override on document decides for spec too."""
    vault = tmp_path / "vault"
    (vault / "skills").mkdir(parents=True, exist_ok=True)
    (vault / "meta").mkdir(parents=True, exist_ok=True)
    # A vault copy of the ontology must be complete: get_registry() only reads
    # ontology-user.yaml alongside an ontology.yaml that exists in the vault.
    (vault / "meta" / "ontology.yaml").write_text(
        (REFERENCES_DIR / "ontology.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (vault / "meta" / "ontology-user.yaml").write_text(
        "types:\n"
        "  - name: spec\n"
        "    extends: document\n"
        "    description: A specification document.\n",
        encoding="utf-8",
    )
    (vault / "skills" / "behavior.yaml").write_text(
        "automatic_saving: true\n"
        "types:\n"
        "  document:\n"
        "    subtypes:\n"
        "      plan:\n"
        "        automatic_saving: false\n", encoding="utf-8")
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(vault))
    assert behavior_rules.save_is_automatic("spec", "plan") is False
    assert behavior_rules.save_is_automatic("spec", "note") is True


def test_the_builtin_skill_inherits_procedures_ask_first_rule(monkeypatch, tmp_path):
    """skill extends procedure in the canonical ontology, so ask_first: [procedure]
    must refuse skill even with automatic_saving on."""
    _write_policy(monkeypatch, tmp_path, "automatic_saving: true\nask_first: [procedure]\n")
    assert behavior_rules.save_is_automatic("skill") is False


def test_a_parent_ask_first_rule_is_beat_by_a_concrete_type_override(monkeypatch, tmp_path):
    """A per-type override on the concrete type still wins over a parent's ask_first,
    exactly as it wins over the concrete type's own ask_first."""
    _write_policy(monkeypatch, tmp_path, (
        "automatic_saving: false\n"
        "ask_first: [project]\n"
        "types:\n"
        "  project:\n"
        "    automatic_saving: true\n"
    ))
    assert behavior_rules.save_is_automatic("project") is True


# ---------------------------------------------------------------------------
# review_required(): the global force defaults to unset
# ---------------------------------------------------------------------------

def test_review_required_defaults_to_false(monkeypatch):
    monkeypatch.delenv(review_gate.ENV_VAR, raising=False)
    assert review_gate.review_required() is False


def test_review_required_is_true_when_the_env_var_says_so(monkeypatch):
    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    assert review_gate.review_required() is True


def test_review_required_is_true_when_config_says_so(monkeypatch, tmp_path):
    cfg = tmp_path / "config.yml"
    cfg.write_text("review_before_save: true\n", encoding="utf-8")
    monkeypatch.setenv("LOCI_CONFIG", str(cfg))
    monkeypatch.delenv(review_gate.ENV_VAR, raising=False)
    assert review_gate.review_required() is True


# ---------------------------------------------------------------------------
# review_gate.check(): the per-type rule decides when the force is off
# ---------------------------------------------------------------------------

def _fields(**extra):
    return {"type": "document", "title": "t", "body": "b", **extra}


def test_check_an_automatic_type_passes_without_a_token(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, "automatic_saving: true\n")
    review_gate.check(_fields(), None)          # no raise


def test_check_an_ask_first_type_without_a_token_raises(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, "automatic_saving: false\n")
    with pytest.raises(review_gate.ReviewRequired, match="propose_save"):
        review_gate.check(_fields(), None)


def test_check_an_ask_first_type_with_a_node_review_item_passes(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, "automatic_saving: false\n")
    fields = _fields(extra_fields={"needs_user_review": [{"item": "node"}]})
    review_gate.check(fields, None)             # the note is its own review


def test_check_applies_the_per_subtype_rule(monkeypatch, tmp_path):
    """A subtype marked ask-first is refused without a token even when the type and the
    global are automatic; an automatic subtype still passes."""
    _write_policy(monkeypatch, tmp_path, (
        "automatic_saving: true\n"
        "types:\n"
        "  document:\n"
        "    automatic_saving: true\n"
        "    subtypes:\n"
        "      essay:\n"
        "        automatic_saving: false\n"
    ))
    essay = {"type": "document", "title": "t", "body": "b", "extra_fields": {"subtype": "essay"}}
    with pytest.raises(review_gate.ReviewRequired, match="propose_save"):
        review_gate.check(essay, None)
    review_gate.check({**essay, "extra_fields": {"subtype": "note"}}, None)   # no raise


def test_check_global_force_requires_a_token_for_an_automatic_type(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, "automatic_saving: true\n")
    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    with pytest.raises(review_gate.ReviewRequired):
        review_gate.check(_fields(), None)


def test_check_the_batch_window_still_short_circuits(monkeypatch, tmp_path):
    _write_policy(monkeypatch, tmp_path, "automatic_saving: false\n")
    monkeypatch.setenv(review_gate.ENV_VAR, "1")   # even the global force yields to it
    with pytest.raises(review_gate.ReviewRequired):
        review_gate.check(_fields(), None)
    review_gate.begin_batch()
    review_gate.check(_fields(), None)             # no raise


# ---------------------------------------------------------------------------
# seeding
# ---------------------------------------------------------------------------

def test_create_vault_structure_seeds_the_packaged_behavior_file(tmp_path):
    vault = tmp_path / "vault"
    vault_init.create_vault_structure(vault)
    seeded = vault / "skills" / "behavior.yaml"
    assert seeded.is_file()
    assert seeded.read_text(encoding="utf-8") == (
        vault_init.REFERENCES_DIR / "behavior.yaml"
    ).read_text(encoding="utf-8")


def test_create_vault_structure_does_not_overwrite_an_existing_behavior_file(tmp_path):
    vault = tmp_path / "vault"
    vault_init.create_vault_structure(vault)
    owned = vault / "skills" / "behavior.yaml"
    owned.write_text("automatic_saving: true\n# mine\n", encoding="utf-8")
    vault_init.create_vault_structure(vault)          # a second seed must not clobber it
    text = owned.read_text(encoding="utf-8")
    assert "automatic_saving: true" in text
    assert "mine" in text


def test_the_behavior_file_is_its_own_seeded_kind():
    """behavior.yaml is neither a meta file nor a skill overlay; it needs its own list."""
    assert "behavior.yaml" in vault_init.POLICY_FILES
    assert "behavior.yaml" not in vault_init.META_FILES
    assert "behavior.yaml" not in vault_init.USER_META_FILES
    assert "behavior.yaml" not in vault_init.USER_SKILL_OVERLAYS


def test_the_behavior_file_ships_inside_the_package():
    import loci

    package_root = Path(loci.__file__).parent
    src = vault_init.REFERENCES_DIR / "behavior.yaml"
    assert src.is_file()
    assert src.is_relative_to(package_root)


def test_the_packaged_behavior_file_saves_automatically_by_default():
    """PR 3 flips the packaged default: a fresh vault saves automatically."""
    data = yaml.safe_load(
        (vault_init.REFERENCES_DIR / "behavior.yaml").read_text(encoding="utf-8")
    )
    assert data["automatic_saving"] is True
    assert data["ask_first"] == ["project"]
