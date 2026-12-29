"""A save must not need the settings card, and its fields must be knowable up front."""
import pytest

from loci import mcp_server
from loci.tools import write_file
from loci.tools.type_registry import TypeRegistry
from loci.tools.vault_init import REFERENCES_DIR


def _description(name):
    return " ".join(mcp_server.mcp._tool_manager.get_tool(name).description.split())


def test_settings_is_only_for_when_the_user_asks():
    text = _description("settings")
    assert "Call this only when the user asks to see or change their Loci settings." in text
    assert 'use read_meta(file="behavior"), which shows nothing. Do not call it before a save' in text


def test_write_vault_says_not_to_check_settings_first():
    assert "Do not call `settings` before a save: this tool applies the save policy itself" in _description("write_vault")


def test_write_vault_lists_every_required_field_and_enum_value():
    text = _description("write_vault")
    for td in TypeRegistry.load(REFERENCES_DIR / "ontology.yaml").types():
        line = text.split(f" {td.name}: ", 1)[1]
        for field in td.required_fields:
            shown = "|".join(field.values) if field.values else field.type
            assert f"{field.name} ({shown})" in line, td.name
    assert "conversation: participants (array), platform (claude|chatgpt|human|other)" in text
    assert "priority (high|medium|low)" in text
    assert "genre (philosophy-psychology|" in text and "for subtype book" in text


def test_the_field_list_survives_a_client_that_cuts_descriptions():
    text = mcp_server.mcp._tool_manager.get_tool("write_vault").description
    end = 'read_meta(file="ontology-user").'
    assert "Required extra_fields by type" in text and end in text
    assert text.index(end) + len(end) <= 2048
    visible = " ".join(text[:2048].split())
    assert "ask the user before allow_duplicate=true. Never construct a `url`" in visible


def test_propose_save_and_save_asset_say_where_the_required_fields_are():
    assert "whose description lists the extra_fields each type requires" in _description("propose_save")
    assert "`subtype` is required when node_type is asset" in _description("save_asset")


def test_a_missing_enum_field_names_its_values(tmp_vault):
    result = mcp_server.write_vault(type="conversation", title="Chat", body="b")
    missing = [e for e in result["errors"] if "'platform'" in e]
    assert missing and "['chatgpt', 'claude', 'human', 'other']" in missing[0], result
    assert any("'participants'" in e for e in result["errors"])


def test_one_response_lists_every_kind_of_problem(tmp_vault):
    before = set(tmp_vault.glob("*.md"))
    result = mcp_server.write_vault(
        type="conversation", title="Chat", body="b",
        relations=[{"uid": "8e8e55de", "type": "no-such-relation"}],
        extra_fields={"platform": "claude.ai", "uid": "nope",
                      "has_asset": [{"scheme": "no-such-scheme"}]},
    )
    errors = " | ".join(result["errors"])
    for part in ("'participants'", "claude.ai", "no-such-relation", "has_asset[0]", "not a valid uid"):
        assert part in errors, errors
    assert set(tmp_vault.glob("*.md")) == before


def test_a_conversation_saves_in_one_call(tmp_vault, monkeypatch):
    monkeypatch.setattr(mcp_server.notice_state, "is_shown", lambda app, version: True)
    result = mcp_server.write_vault(type="conversation", title="One call", body="b",
                                    extra_fields={"participants": ["me", "Claude"], "platform": "claude"})
    assert "uid" in result, result


def test_an_ask_first_task_is_refused_without_a_token(tmp_vault):
    (tmp_vault / "skills" / "behavior.yaml").write_text(
        "automatic_saving: true\nask_first: [task]\n", encoding="utf-8")
    before = set(tmp_vault.glob("*.md"))
    with pytest.raises(Exception, match="Saving needs a review first"):
        mcp_server.write_vault(type="task", title="T", body="b",
                               extra_fields={"status": "todo", "subtype": "chore"})
    assert set(tmp_vault.glob("*.md")) == before
