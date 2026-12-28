"""show_note: the one-line View card, and what a client without it gets."""
import re

import pytest

from loci import mcp_server, web_link
from loci.mcp_apps import SHOW_NOTE_URI, show_note_html


def _save(body="The body."):
    result = mcp_server.write_vault(
        type="document", title="Shown note", body=body, summary="Short.",
        extra_fields={"status": "draft", "subtype": "note"},
    )
    assert "uid" in result, result
    return result["uid"]


def _card(monkeypatch, on=True):
    monkeypatch.setattr(mcp_server, "_client_supports_apps", lambda ctx: on)


def test_card_client_gets_the_body_outside_the_models_context(tmp_vault, monkeypatch):
    uid = _save()
    _card(monkeypatch)
    result = mcp_server.show_note(uid)
    out = result.structuredContent
    assert out["view"] == "shown"
    assert (out["uid"], out["title"], out["type"], out["subtype"], out["summary"]) == (
        uid, "Shown note", "document", "note", "Short.")
    assert result.meta["loci/body"] == "The body."
    assert result.meta["loci/truncated"] is False
    assert "The body." not in result.content[0].text


def test_other_clients_get_the_path_and_no_body(tmp_vault, monkeypatch):
    uid = _save()
    _card(monkeypatch, on=False)
    result = mcp_server.show_note(uid)
    assert result.structuredContent["view"] == "unsupported"
    assert result.structuredContent["path"].endswith(".md")
    assert "url" not in result.structuredContent
    assert result.meta is None


def test_the_link_is_included_while_the_app_runs(tmp_vault, monkeypatch):
    uid = _save()
    monkeypatch.setattr(web_link, "_ui_info", lambda port: {"vault_root": str(tmp_vault), "ui": True})
    assert mcp_server.show_note(uid).structuredContent["url"].endswith(f"/#/node/{uid}")


def test_a_long_body_is_cut(tmp_vault, monkeypatch):
    uid = _save("x" * (mcp_server._SHOW_NOTE_BODY_MAX + 5))
    _card(monkeypatch)
    meta = mcp_server.show_note(uid).meta
    assert len(meta["loci/body"]) == mcp_server._SHOW_NOTE_BODY_MAX
    assert meta["loci/truncated"] is True


@pytest.mark.parametrize("uid", ["ffffffff", "../../etc/passwd", "/etc/hosts", "meta/ontology.yaml", ""])
def test_only_a_known_uid_is_read(tmp_vault, uid):
    result = mcp_server.show_note(uid)
    assert set(result.structuredContent) == {"error"}
    assert result.meta is None


def test_the_card_links_only_while_cards_are_on(monkeypatch):
    tool = mcp_server.mcp._tool_manager.get_tool("show_note")
    resources = mcp_server.mcp._resource_manager._resources
    try:
        monkeypatch.setenv("LOCI_REVIEW_CARD", "auto")
        mcp_server.apply_review_card_setting()
        assert tool.meta["ui"]["resourceUri"] == SHOW_NOTE_URI
        assert SHOW_NOTE_URI in resources
        monkeypatch.setenv("LOCI_REVIEW_CARD", "off")
        mcp_server.apply_review_card_setting()
        assert tool.meta is None
        assert SHOW_NOTE_URI not in resources
    finally:
        monkeypatch.delenv("LOCI_REVIEW_CARD", raising=False)
        mcp_server.apply_review_card_setting()


def test_the_view_makes_no_network_request_and_builds_no_html():
    html = show_note_html()
    assert not re.search(r"https?://|fetch\(|@import|innerHTML|insertAdjacentHTML", html)


@pytest.mark.parametrize("path", ["loci-save/SKILL.md", "loci-save/SKILL.ru-RU.md"])
def test_the_save_skill_calls_it(path):
    from pathlib import Path

    text = (Path(web_link.__file__).parent / "skills" / path).read_text(encoding="utf-8")
    assert "`loci__show_note`" in text
