"""show_note: the one-line View card, and what a client without it gets."""
import re
from pathlib import Path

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
    assert (out["uid"], out["title"], out["type"], out["subtype"]) == (uid, "Shown note", "document", "note")
    assert result.meta["loci/summary"] == "Short."
    assert "Short." not in result.content[0].text and "summary" not in out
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
    for text in ("The body.", "Short."):
        assert text not in result.model_dump_json()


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


@pytest.mark.parametrize("path, sentence", [
    ("loci-save/SKILL.md", "If it has `view_card: true` and the user asked for this save "
     "(not the conversation note or a batch), call `loci__show_note` once."),
    ("loci-save/SKILL.ru-RU.md", "Если в нём есть `view_card: true` и пользователь сам просил это сохранить "
     "(не заметка о разговоре и не пакет), один раз вызовите `loci__show_note`."),
])
def test_the_save_skill_calls_it_only_where_a_card_shows(path, sentence):
    text = (Path(web_link.__file__).parent / "skills" / path).read_text(encoding="utf-8")
    assert sentence in text


@pytest.mark.parametrize("on", [True, False])
def test_a_save_says_whether_a_card_can_show_it(tmp_vault, monkeypatch, on):
    _card(monkeypatch, on)
    result = mcp_server.write_vault(type="document", title="Flag", body="b",
                                    extra_fields={"status": "draft", "subtype": "note"})
    assert result.get("view_card", False) is on
    asset = mcp_server.save_asset(format="bin", mime_type="application/octet-stream", title="A file",
                                  content="AAEC", is_base64=True, subtype="visual")
    assert asset.get("view_card", False) is on, asset


@pytest.mark.parametrize("path, words", [
    ("loci-query/SKILL.md", "asks only to open a note or for a link to it, call `loci__show_note(uid=<uid>)`"),
    ("loci-query/SKILL.ru-RU.md", "просит только открыть заметку или дать на неё ссылку, вместо этого вызовите `loci__show_note(uid=<uid>)`"),
    ("loci-query/SKILL.md", "When they ask for a link, give the result's `url` (or `path`) as well."),
    ("loci-query/SKILL.ru-RU.md", "Если просят ссылку, дайте также `url` (или `path`) из результата."),
])
def test_the_query_skill_tells_opening_from_reading(path, words):
    assert words in (Path(web_link.__file__).parent / "skills" / path).read_text(encoding="utf-8")


def test_the_tool_leaves_reading_to_read_vault():
    doc = " ".join(mcp_server.show_note.__doc__.split())
    assert "to read, quote, explain or summarise a note, use read_vault" in doc


def test_asset_content_is_not_part_of_the_note(tmp_vault, tmp_path, monkeypatch):
    uid = _save("own body")
    _card(monkeypatch)
    asset = tmp_path / "a.txt"
    asset.write_text("ASSETLINE", encoding="utf-8")
    path = mcp_server.vault.node_path(uid)
    text = path.read_text(encoding="utf-8").replace(
        "---\n", f"---\nhas_asset:\n- locations:\n  - {asset.as_posix()}\n", 1)
    path.write_text(text, encoding="utf-8")
    assert mcp_server.show_note(uid).meta["loci/body"] == "own body"


def test_a_readable_file_cannot_be_named_by_path(tmp_vault, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("---\ntitle: secret\n---\nbody\n", encoding="utf-8")
    inside = mcp_server.vault.node_path(_save())
    for name in (str(outside), str(inside), inside.name):
        assert set(mcp_server.show_note(name).structuredContent) == {"error"}, name


def _rewrite(uid, pattern, line):
    """Replace one frontmatter line of a saved note."""
    path = mcp_server.vault.node_path(uid)
    text, count = re.subn(pattern, lambda m: line, path.read_text(encoding="utf-8"), count=1, flags=re.M)
    assert count == 1, text
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("escaped, shown", [(r"Party \ud83c\udf89", "Party \U0001F389"), (r"\ud800", "\ufffd")])
def test_surrogate_escapes_in_frontmatter_do_not_break_the_result(tmp_vault, monkeypatch, escaped, shown):
    uid = _save()
    _card(monkeypatch)
    _rewrite(uid, r"^title:.*$", f'title: "{escaped}"')
    _rewrite(uid, r"^summary:.*$", f'summary: "{escaped}"')
    result = mcp_server.show_note(uid)
    result.model_dump_json()        # what the server does to send it
    assert result.structuredContent["title"] == shown
    assert result.meta["loci/summary"] == shown


def test_returned_fields_are_bounded_strings(tmp_vault, monkeypatch):
    uid = _save()
    _card(monkeypatch)
    _rewrite(uid, r"^title:.*$", "title: 2026-01-01")
    _rewrite(uid, r"^summary:.*$", "summary: " + "s" * 5000)
    result = mcp_server.show_note(uid)
    assert result.structuredContent["title"] == "2026-01-01"
    assert len(result.meta["loci/summary"]) == 1000


def test_a_file_that_is_not_text_is_an_error(tmp_vault):
    uid = _save()
    mcp_server.vault.node_path(uid).write_bytes(b"---\ntitle: \xff\xfe\n---\n")
    assert set(mcp_server.show_note(uid).structuredContent) == {"error"}


def test_a_name_that_only_starts_like_a_uid_is_not_read(tmp_vault):
    note = mcp_server.vault.node_path(_save())
    note.with_name("deadbeef-notes.md").write_text(note.read_text(encoding="utf-8"), encoding="utf-8")
    assert set(mcp_server.show_note("deadbeef-notes.md").structuredContent) == {"error"}


def test_a_body_of_exactly_the_limit_is_not_marked_cut(tmp_vault, monkeypatch):
    uid = _save("x" * mcp_server._SHOW_NOTE_BODY_MAX)
    _card(monkeypatch)
    assert mcp_server.show_note(uid).meta["loci/truncated"] is False


def test_the_card_gets_the_vaults_language(tmp_vault, monkeypatch):
    uid = _save()
    _card(monkeypatch)
    monkeypatch.setattr(mcp_server, "get_language", lambda: "ru-RU")
    assert mcp_server.show_note(uid).meta["loci/language"] == "ru-RU"


def _doc():
    return dict(type="document", title="Twice", body="b",
                extra_fields={"status": "draft", "subtype": "note", "source_url": "https://example.com/twice"})


def _file():
    return dict(format="bin", mime_type="application/octet-stream", title="Twice", content="AAEC",
                is_base64=True, subtype="visual")


@pytest.mark.parametrize("tool, args", [("write_vault", _doc()), ("save_asset", _file())])
def test_both_saves_pass_the_client_on_and_a_duplicate_gets_no_card(tmp_vault, monkeypatch, tool, args):
    client = object()
    monkeypatch.setattr(mcp_server, "_client_supports_apps", lambda ctx: ctx is client)
    save = getattr(mcp_server, tool)
    first = save(**args, ctx=client)
    assert first.get("view_card") is True, first
    second = save(**args, ctx=client)
    assert second.get("duplicate"), second
    assert "view_card" not in second


def test_the_tool_points_at_the_view_under_both_keys_with_its_mime_type(monkeypatch):
    try:
        monkeypatch.setenv("LOCI_REVIEW_CARD", "auto")
        mcp_server.apply_review_card_setting()
        assert mcp_server.mcp._tool_manager.get_tool("show_note").meta["ui/resourceUri"] == SHOW_NOTE_URI
        assert mcp_server.mcp._resource_manager._resources[SHOW_NOTE_URI].mime_type == "text/html;profile=mcp-app"
    finally:
        monkeypatch.undo()
        mcp_server.apply_review_card_setting()


def test_the_docstring_covers_links_and_missing_cards():
    doc = " ".join(mcp_server.show_note.__doc__.split())
    assert ('If they asked for a link, give the `url` (or `path`) even when `view` is "shown", '
            "and do the same if they say they see no card.") in doc
    assert "returns neither the note's body nor its summary" in doc
    assert "That includes being asked what a note says." in doc
    assert "not after a save made on the review card" in doc


def test_a_note_without_a_summary_sends_an_empty_one(tmp_vault, monkeypatch):
    uid = _save()
    _card(monkeypatch)
    _rewrite(uid, r"^summary:.*$", "summary:")
    assert mcp_server.show_note(uid).meta["loci/summary"] == ""


@pytest.mark.parametrize("key", ["type", "subtype"])
def test_surrogates_in_the_type_fields_are_replaced_too(tmp_vault, key):
    uid = _save()
    _rewrite(uid, rf"^{key}:.*$", key + r': "\ud800"')
    result = mcp_server.show_note(uid)
    result.model_dump_json()
    assert result.structuredContent[key] == "\ufffd"
