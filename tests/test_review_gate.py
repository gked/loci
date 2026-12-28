"""
tests/test_review_gate.py
Review before save, enforced by the server.

A rule in the loci-save skill is advice, and Claude Desktop skipped the skill: it called
write_vault directly and the review card never appeared. With the global force on
(`review_before_save`) write_vault refuses a save that did not come through propose_save,
whatever the type. These tests pin the setting, the tokens, and what a model and the card
each see; test_behavior_rules.py covers the per-type rule that decides when the force is off.
"""
import os
import asyncio
import json
import threading

import pytest

from loci import review_gate as gate
from loci import mcp_server as server

GOOD = dict(
    type="document",
    title="Save review draft",
    body="# Heading\n\nSome **body** text.\n",
    tags=["draft-tag"],
    summary="A draft used to test the save review.",
    extra_fields={"subtype": "note", "status": "evergreen"},
)


def _run_async(coro):
    """On its own thread: under the e2e suite Playwright keeps a loop alive on the main thread and
    asyncio.run() refuses to start beside it (see tests/test_server.py)."""
    box = {}

    def target():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:
            box["error"] = exc

    t = threading.Thread(target=target)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box["value"]


def _call(name, args):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return await client.call_tool(name, args)
    return _run_async(run())


def _tools():
    return {t.name: t for t in server.mcp._tool_manager.list_tools()}


@pytest.fixture(autouse=True)
def gate_on(monkeypatch):
    """The rest of the suite runs with the gate off (tests/conftest.py); these tests want it on."""
    monkeypatch.setenv(gate.ENV_VAR, "1")
    gate.reset()


def _structured(result):
    """write_vault answers in a text block, propose_save in structuredContent: the card reads either."""
    return result.structuredContent or json.loads(result.content[0].text)


def _as_card(monkeypatch):
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: True)


def _nodes(root):
    return sorted(p.name for p in root.glob("*.md"))


def _write(args, **extra):
    return _call("write_vault", {**args, **extra})


# ---------------------------------------------------------------------------
# the setting
# ---------------------------------------------------------------------------

def test_review_is_not_required_by_default(monkeypatch):
    monkeypatch.delenv(gate.ENV_VAR)
    assert gate.review_required() is False


@pytest.mark.parametrize("value, expected", [
    ("0", False), ("false", False), ("OFF", False), ("no", False),
    ("1", True), ("true", True), ("On", True), ("yes", True),
])
def test_the_environment_turns_it_on_or_off(monkeypatch, value, expected):
    monkeypatch.setenv(gate.ENV_VAR, value)
    assert gate.review_required() is expected


def test_the_config_file_is_read_when_the_environment_says_nothing(monkeypatch, tmp_path):
    cfg = tmp_path / "config.yml"
    monkeypatch.setenv("LOCI_CONFIG", str(cfg))
    monkeypatch.delenv(gate.ENV_VAR)
    cfg.write_text("review_before_save: false\n", encoding="utf-8")
    assert gate.review_required() is False
    cfg.write_text("review_before_save: true\n", encoding="utf-8")
    assert gate.review_required() is True


def test_the_environment_beats_the_config_file(monkeypatch, tmp_path):
    cfg = tmp_path / "config.yml"
    cfg.write_text("review_before_save: false\n", encoding="utf-8")
    monkeypatch.setenv("LOCI_CONFIG", str(cfg))
    monkeypatch.setenv(gate.ENV_VAR, "1")
    assert gate.review_required() is True


@pytest.mark.parametrize("junk", ["maybe", "", "2"])
def test_a_value_it_cannot_read_falls_through_to_off(monkeypatch, tmp_path, junk):
    """A typo must not quietly force review for every type."""
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "none.yml"))
    monkeypatch.setenv(gate.ENV_VAR, junk)
    assert gate.review_required() is False


def test_an_unreadable_config_file_leaves_it_off(monkeypatch, tmp_path):
    cfg = tmp_path / "config.yml"
    cfg.write_text(": : not yaml : [", encoding="utf-8")
    monkeypatch.setenv("LOCI_CONFIG", str(cfg))
    monkeypatch.delenv(gate.ENV_VAR)
    assert gate.review_required() is False


def test_with_the_setting_off_an_ask_first_type_still_needs_a_token(monkeypatch):
    """Off is no longer a way around review: with the force unset, the per-type rule
    decides, and a type the packaged behavior.yaml marks ask-first still needs a token."""
    import os
    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    os.environ[gate.ENV_VAR] = "0"
    project = dict(GOOD, type="project")
    with pytest.raises(gate.ReviewRequired, match="propose_save"):
        gate.check(project, None)


def test_with_the_setting_off_an_automatic_type_saves_without_a_token(monkeypatch):
    """With the force unset and the packaged default automatic, a document type
    (not ask-first) needs no token at all."""
    import os
    monkeypatch.delenv("LOCI_VAULT_ROOT", raising=False)
    os.environ[gate.ENV_VAR] = "0"
    gate.check(GOOD, None)          # no raise


# ---------------------------------------------------------------------------
# tokens
# ---------------------------------------------------------------------------

def test_a_save_without_a_token_is_refused_with_what_to_do():
    with pytest.raises(gate.ReviewRequired, match="propose_save"):
        gate.check(GOOD, None)


def test_an_unknown_token_is_refused():
    with pytest.raises(gate.ReviewRequired, match="not valid or has expired"):
        gate.check(GOOD, "made-up")


def test_a_chat_token_is_bound_to_the_note_it_was_issued_for():
    token = gate.issue(gate.CHAT, GOOD)
    gate.check(GOOD, token)
    with pytest.raises(gate.ReviewRequired, match="differs from the draft"):
        gate.check({**GOOD, "title": "Something else"}, token)


def test_a_card_token_is_not_bound_because_the_user_may_have_edited_on_the_card():
    token = gate.issue(gate.CARD)
    gate.check({**GOOD, "title": "Edited by the user", "body": "new body"}, token)


def test_a_draft_and_the_arguments_it_came_from_are_the_same_note():
    """propose_save reroutes a body inside extra_fields and drops empties; the model is told to send
    the draft back, and must not be refused for sending it."""
    args = dict(GOOD, body="", extra_fields={**GOOD["extra_fields"], "body": "text"}, tags=None, domains=[])
    draft = dict(GOOD, body="text", extra_fields=dict(GOOD["extra_fields"]))
    draft.pop("tags")
    assert gate.digest(args) == gate.digest(draft)


def test_an_empty_summary_and_a_missing_one_are_the_same_note():
    assert gate.digest(dict(GOOD, summary="")) == gate.digest({k: v for k, v in GOOD.items() if k != "summary"})


def test_a_token_expires(monkeypatch):
    monkeypatch.setattr(gate, "TOKEN_TTL_SECONDS", -1)
    token = gate.issue(gate.CARD)
    with pytest.raises(gate.ReviewRequired, match="expired"):
        gate.check(GOOD, token)
    assert gate.is_valid_card_token(token) is False


def test_a_token_is_spent_by_consume():
    token = gate.issue(gate.CARD)
    gate.consume(token)
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, token)


def test_only_a_card_token_counts_as_one_for_a_recheck():
    assert gate.is_valid_card_token(gate.issue(gate.CARD)) is True
    assert gate.is_valid_card_token(gate.issue(gate.CHAT, GOOD)) is False
    assert gate.is_valid_card_token(None) is False
    assert gate.is_valid_card_token("nope") is False


def test_the_store_keeps_the_newest_tokens_only(monkeypatch):
    monkeypatch.setattr(gate, "MAX_TOKENS", 3)
    tokens = [gate.issue(gate.CARD) for _ in range(5)]
    assert [gate.is_valid_card_token(t) for t in tokens] == [False, False, True, True, True]


def test_a_batch_window_lets_saves_through_and_then_closes(monkeypatch):
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, None)
    gate.begin_batch()
    gate.check(GOOD, None)
    monkeypatch.setattr(gate, "BATCH_WINDOW_SECONDS", -1)
    gate.begin_batch()
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, None)


# ---------------------------------------------------------------------------
# through the MCP tools
# ---------------------------------------------------------------------------

def test_write_vault_refuses_a_save_that_skipped_the_review_and_writes_nothing(tmp_vault):
    before = _nodes(tmp_vault)
    result = _write(GOOD)
    assert result.isError
    assert "propose_save" in result.content[0].text
    assert _nodes(tmp_vault) == before


def test_a_client_that_cannot_show_the_card_saves_with_the_token_it_was_given(tmp_vault):
    out = _structured(_call("propose_save", GOOD))
    assert out["review"] == "unsupported" and out["review_token"]
    assert out["review_token"] in json.dumps(out)
    written = _write(out["draft"], review_token=out["review_token"])
    assert not written.isError and _structured(written)["uid"]


def test_a_chat_token_works_once(tmp_vault):
    out = _structured(_call("propose_save", GOOD))
    assert not _write(out["draft"], review_token=out["review_token"], allow_duplicate=False).isError
    again = _write(out["draft"], review_token=out["review_token"], allow_duplicate=True)
    assert again.isError


def test_a_note_changed_after_the_preview_is_refused(tmp_vault):
    out = _structured(_call("propose_save", GOOD))
    before = _nodes(tmp_vault)
    changed = _write({**out["draft"], "body": "something the user never saw"}, review_token=out["review_token"])
    assert changed.isError and "differs" in changed.content[0].text
    assert _nodes(tmp_vault) == before


def test_a_draft_with_errors_gets_no_token(tmp_vault):
    out = _structured(_call("propose_save", {**GOOD, "extra_fields": {}}))
    assert out["errors"] and "review_token" not in out


def test_the_card_token_is_in_meta_and_nowhere_the_model_reads(tmp_vault, monkeypatch):
    _as_card(monkeypatch)
    result = _call("propose_save", GOOD)
    token = (result.meta or {}).get(gate.META_KEY)
    assert token
    seen_by_model = json.dumps([c.model_dump() for c in result.content]) + json.dumps(result.structuredContent)
    assert token not in seen_by_model
    assert "review_token" not in result.structuredContent


def test_in_a_client_that_shows_the_card_only_the_card_can_save(tmp_vault, monkeypatch):
    _as_card(monkeypatch)
    out = _structured(_call("propose_save", GOOD))
    before = _nodes(tmp_vault)
    assert _write(out["draft"]).isError                              # the model has no token to send
    assert _nodes(tmp_vault) == before


def test_the_card_saves_with_its_token_even_after_the_user_edited(tmp_vault, monkeypatch):
    _as_card(monkeypatch)
    result = _call("propose_save", GOOD)
    token = result.meta[gate.META_KEY]
    edited = _write({**result.structuredContent["draft"], "title": "Edited on the card"}, review_token=token)
    assert not edited.isError
    assert "edited-on-the-card.md" in _nodes(tmp_vault)


def test_a_refused_duplicate_does_not_spend_the_token(tmp_vault, monkeypatch):
    """'Save anyway' is a second call with the same token."""
    _as_card(monkeypatch)
    server.vault.save(type="bookmark", title="Existing bookmark", body="x",
                      extra_fields={"source_url": "https://example.com/dup", "site_name": "ex", "subtype": "link"})
    first = _call("propose_save", {
        "type": "bookmark", "title": "A new bookmark", "body": "y",
        "extra_fields": {"source_url": "https://example.com/dup", "site_name": "ex", "subtype": "link"},
    })
    token = first.meta[gate.META_KEY]
    draft = first.structuredContent["draft"]
    refused = _write(draft, review_token=token)
    assert _structured(refused).get("duplicate") is True
    anyway = _write(draft, review_token=token, allow_duplicate=True)
    assert _structured(anyway).get("uid")


def test_a_recheck_by_the_card_reuses_its_token_instead_of_issuing_another(tmp_vault, monkeypatch):
    _as_card(monkeypatch)
    token = _call("propose_save", GOOD).meta[gate.META_KEY]
    again = _call("propose_save", {**GOOD, "title": "Retitled", "review_token": token})
    assert again.meta[gate.META_KEY] == token
    stranger = _call("propose_save", {**GOOD, "review_token": "not-a-token"})
    assert stranger.meta[gate.META_KEY] != "not-a-token"


def test_begin_batch_opens_the_window_for_many_saves(tmp_vault):
    assert _write(GOOD).isError
    opened = _structured(_call("begin_batch", {"reason": "importing a folder the user approved"}))
    assert opened["window_minutes"] == gate.BATCH_WINDOW_SECONDS // 60
    assert not _write(GOOD).isError


def test_approving_an_inbox_plan_opens_the_window(tmp_vault, monkeypatch):
    monkeypatch.setattr(server.vault, "approve_inbox_plan", lambda: {"approved": True})
    assert _write(GOOD).isError
    _call("approve_inbox_plan", {})
    assert not _write(GOOD).isError


def test_a_batch_of_an_approved_plan_reopens_the_window_after_a_restart(tmp_vault, monkeypatch):
    """The window lives in memory: a plan approved before a restart, or one that outlasts two
    hours, is still the user's approval, so each content batch reopens it."""
    monkeypatch.setattr(server.vault, "get_inbox_content_batch", lambda: {"items": [], "remaining": 0})
    gate.reset()                                         # the restart
    assert _write(GOOD).isError
    _call("get_inbox_content_batch", {})
    assert not _write(GOOD).isError


def test_a_content_batch_of_an_unapproved_plan_opens_nothing(tmp_vault, monkeypatch):
    def refused():
        raise ValueError("Plan is not approved.")
    monkeypatch.setattr(server.vault, "get_inbox_content_batch", refused)
    _call("get_inbox_content_batch", {})
    assert _write(GOOD).isError


def test_a_content_batch_that_answers_with_an_error_opens_nothing(tmp_vault, monkeypatch):
    monkeypatch.setattr(server.vault, "get_inbox_content_batch", lambda: {"error": "Plan is not approved."})
    _call("get_inbox_content_batch", {})
    assert gate.batch_open() is False
    assert _write(GOOD).isError


def test_spending_or_resetting_ends_a_reservation():
    token = gate.issue(gate.CARD)
    gate.check(GOOD, token)
    gate.consume(token)
    assert not gate._store.inflight
    token = gate.issue(gate.CARD)
    gate.check(GOOD, token)
    gate.reset()
    assert not gate._store.inflight


def test_a_written_note_spends_its_token_before_the_reservation_ends(tmp_vault, monkeypatch):
    """Otherwise a second save racing on the same token could slip in between."""
    out = _structured(_call("propose_save", GOOD))
    seen = []
    real_release = gate.release
    monkeypatch.setattr(gate, "release", lambda t: (seen.append(gate._key(t) in gate._read(gate._path())), real_release(t)))
    assert not _write(out["draft"], review_token=out["review_token"]).isError
    assert seen == [False]


def test_a_failed_inbox_approval_opens_nothing(tmp_vault, monkeypatch):
    def boom():
        raise RuntimeError("no plan")
    monkeypatch.setattr(server.vault, "approve_inbox_plan", boom)
    _call("approve_inbox_plan", {})
    assert _write(GOOD).isError


def test_an_automatic_type_writes_without_a_token(tmp_vault, monkeypatch):
    """The suite's tmp_vault seeds automatic_saving: true, so a write needs no token even
    with the global force unset."""
    monkeypatch.setenv(gate.ENV_VAR, "0")
    assert not _write(GOOD).isError


# ---------------------------------------------------------------------------
# what the model is told
# ---------------------------------------------------------------------------

def test_the_model_is_told_about_the_token_everywhere_it_might_look():
    # INSTRUCTIONS no longer carry the token: they point at the skill, which does.
    assert "read_skill" in server.INSTRUCTIONS and "Loci is the user's knowledge vault" in server.INSTRUCTIONS
    assert "review_token" in server._REVIEW_UNSUPPORTED
    tools = _tools()
    assert "review_token" in tools["write_vault"].description
    assert "review_token" in tools["propose_save"].description
    assert "propose_save" in gate._NEEDS_REVIEW
    assert "begin_batch" not in gate._NEEDS_REVIEW          # a refusal must not teach the way round it
    assert "do not propose again" in gate._NEEDS_REVIEW     # in card mode the model waits


def test_begin_batch_says_not_to_use_it_for_a_single_note():
    text = _tools()["begin_batch"].description
    assert "single note" in text and "approved" in text


# ---------------------------------------------------------------------------
# what the chat token is bound to (a model must not preview one note and save another)
# ---------------------------------------------------------------------------

_CHANGES = {
    "type": "task", "title": "Another title", "body": "another body", "tags": ["other-tag"],
    "domains": ["other-domain"], "summary": "Another summary.", "author": "Someone Else",
    "relations": [{"uid": "aaaa1111", "type": "relates_to"}],
    "references": [{"url": "https://example.org/x"}],
    "extra_fields": {"subtype": "note", "status": "evergreen", "source_url": "https://example.org"},
}


@pytest.mark.parametrize("field", sorted(_CHANGES))
def test_changing_any_field_after_the_preview_is_refused(field):
    token = gate.issue(gate.CHAT, GOOD)
    with pytest.raises(gate.ReviewRequired, match="differs from the draft"):
        gate.check({**GOOD, field: _CHANGES[field]}, token)


@pytest.mark.parametrize("a, b", [
    ({"tags": None}, {"tags": []}), ({"domains": None}, {"domains": []}),
    ({"relations": None}, {"relations": []}), ({"references": None}, {"references": []}),
    ({"extra_fields": None}, {"extra_fields": {}}), ({"author": None}, {"author": "self"}),
])
def test_an_omitted_field_and_its_empty_default_are_the_same_note(a, b):
    assert gate.digest({**GOOD, **a}) == gate.digest({**GOOD, **b})


def test_a_title_that_differs_in_case_or_spacing_is_another_note():
    token = gate.issue(gate.CHAT, GOOD)
    for title in (GOOD["title"].lower(), " " + GOOD["title"] + " "):
        with pytest.raises(gate.ReviewRequired):
            gate.check({**GOOD, "title": title}, token)


def test_a_token_that_is_not_a_string_is_refused_not_a_crash():
    for token in (123, ["x"], {"a": 1}, True):
        with pytest.raises(gate.ReviewRequired):
            gate.check(GOOD, token)
        assert gate.is_valid_card_token(token) is False
        gate.consume(token)


def test_a_token_is_long_and_unique():
    tokens = {gate.issue(gate.CARD) for _ in range(200)}
    assert len(tokens) == 200 and all(len(t) >= 32 for t in tokens)


def test_the_windows_last_what_the_docs_say(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(gate.time, "monotonic", lambda: now[0])     # the batch window
    monkeypatch.setattr(gate.time, "time", lambda: now[0])          # tokens, shared between processes
    token = gate.issue(gate.CARD)
    gate.begin_batch()
    now[0] += 2 * 3600 - 60
    gate.check(GOOD, None)
    now[0] += 120
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, None)
    now[0] = 1000.0 + 12 * 3600 - 60
    gate.check(GOOD, token)
    now[0] += 120
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, token)


def test_the_refusal_for_a_wrong_token_and_for_no_token_differ(tmp_vault):
    assert "needs a review first" in _write(GOOD).content[0].text
    assert "not valid or has expired" in _write(GOOD, review_token="bogus").content[0].text


def test_a_save_that_returns_errors_does_not_spend_the_token(tmp_vault, monkeypatch):
    out = _structured(_call("propose_save", GOOD))
    monkeypatch.setattr(server.vault, "save", lambda **kw: {"errors": ["uid taken"]})
    assert _structured(_write(out["draft"], review_token=out["review_token"])).get("errors")
    monkeypatch.undo()
    assert not _write(out["draft"], review_token=out["review_token"]).isError


def test_a_history_failure_after_the_file_was_written_spends_the_token(tmp_vault, monkeypatch):
    from loci.tools.vault_history import HistoryError
    out = _structured(_call("propose_save", GOOD))
    real_save = server.vault.save

    def save_then_fail_history(**kw):
        real_save(**kw)                     # the node is on disk, as it is when history fails for real
        raise HistoryError("disk")
    monkeypatch.setattr(server.vault, "save", save_then_fail_history)
    _write(out["draft"], review_token=out["review_token"])
    assert any(p.read_text(encoding="utf-8").count(GOOD["title"]) for p in tmp_vault.rglob("*.md"))
    assert gate.is_valid_card_token(out["review_token"]) is False
    with pytest.raises(gate.ReviewRequired):
        gate.check(out["draft"], out["review_token"])


def test_save_asset_refuses_a_node_type_other_than_document_or_asset(tmp_vault):
    """save_asset writes a file or media proxy node only; any other note type must not
    skip the review gate by being written here."""
    args = dict(format="md", mime_type="text/markdown", title="Entity note",
                content="# hi", node_type="entity")
    refused = _structured(_call("save_asset", args))
    assert not refused.get("uid")
    assert "node_type must be 'document' or 'asset'" in refused.get("error", "")
    assert not (tmp_vault / "entity-note.md").exists()


def test_save_asset_will_not_write_a_document_from_text_without_a_review(tmp_vault):
    args = dict(format="md", mime_type="text/markdown", title="Asset bypass", content="# hi", node_type="document")
    refused = _call("save_asset", args)
    assert "propose_save" in json.dumps(_structured(refused))
    assert not (tmp_vault / "asset-bypass.md").exists()
    gate.begin_batch()
    assert _structured(_call("save_asset", args)).get("uid")


@pytest.mark.parametrize("fmt, mime", [("md", "text/markdown"), ("bin", "application/octet-stream"), ("pdf", "application/pdf")])
def test_save_asset_will_not_take_a_note_encoded_as_base64(tmp_vault, fmt, mime):
    """Base64 is no proof of binary: text encoded to dodge the review is still a note,
    whatever format it claims."""
    import base64
    args = dict(format=fmt, mime_type=mime, title="Encoded note", node_type="document",
                content=base64.b64encode("# a note\n\nwritten as text".encode()).decode(), is_base64=True)
    refused = _structured(_call("save_asset", args))
    assert "propose_save" in json.dumps(refused) and not refused.get("uid")
    gate.begin_batch()
    assert _structured(_call("save_asset", args)).get("uid")


def test_save_asset_will_not_take_a_note_disguised_with_a_pdf_header(tmp_vault):
    import base64
    args = dict(format="pdf", mime_type="application/pdf", title="Disguised note", node_type="document",
                content=base64.b64encode(b"%PDF-1.4\n# a note\nwritten as text").decode(), is_base64=True)
    out = _structured(_call("save_asset", args))
    assert "propose_save" in json.dumps(out) and not out.get("uid")


def test_save_asset_will_not_take_a_utf16_note(tmp_vault):
    import base64
    args = dict(format="bin", mime_type="application/octet-stream", title="Wide note", node_type="document",
                content=base64.b64encode("# a note".encode("utf-16")).decode(), is_base64=True)
    assert not _structured(_call("save_asset", args)).get("uid")


def test_save_asset_still_takes_a_text_asset_as_base64(tmp_vault):
    """The check is for notes (documents). An SVG is text and an asset; it is not reviewed."""
    import base64
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    out = _structured(_call("save_asset", dict(format="svg", mime_type="image/svg+xml", title="A drawing",
                                               content=base64.b64encode(svg).decode(), is_base64=True,
                                               node_type="asset", subtype="visual")))
    assert out.get("uid"), out


@pytest.mark.parametrize("data, mime, fmt, expected", [
    (b"%PDF-1.4\n%\xe2\xe3\xcf\xd3", "application/pdf", "pdf", False),   # binary bytes: not UTF-8
    (b"abc\x00def", "application/octet-stream", "bin", False),            # a NUL byte
    (b"\xff\xfa\xfb", None, "bin", False),                                  # not UTF-8, no BOM
    (b"plain", None, "bin", True),                                         # sniffed as text
    (b"%PDF-1.4 but text", "application/pdf", "pdf", True),                # no %PDF exemption
    (b"caf\xe9 note", "text/plain", "bin", True),                          # declared text type wins
    (b"caf\xe9 note", None, "md", True),                                   # declared text format wins
    ("# note".encode("utf-16"), None, "bin", True),                        # UTF-16 with a BOM
])
def test_is_text_decides_on_each_signal(data, mime, fmt, expected):
    assert server._is_text(data, mime, fmt) is expected


def test_a_token_in_use_is_not_accepted_by_a_second_save_until_released():
    token = gate.issue(gate.CHAT, GOOD)
    gate.check(GOOD, token)
    with pytest.raises(gate.ReviewRequired, match="in progress"):
        gate.check(GOOD, token)
    gate.release(token)
    gate.check(GOOD, token)
    gate.consume(token)
    with pytest.raises(gate.ReviewRequired, match="not valid"):
        gate.check(GOOD, token)


def test_save_asset_still_takes_a_binary_document_as_base64(tmp_vault):
    import base64
    pdf = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n"
    out = _structured(_call("save_asset", dict(format="pdf", mime_type="application/pdf", title="A report",
                                               content=base64.b64encode(pdf).decode(), is_base64=True,
                                               node_type="document", subtype="report")))
    assert out.get("uid"), out


def test_save_asset_still_takes_media_with_the_gate_on(tmp_vault):
    import base64
    out = _structured(_call("save_asset", dict(format="png", mime_type="image/png", title="A picture",
                                               content=base64.b64encode(b"\x89PNG").decode(), is_base64=True,
                                               node_type="asset", subtype="visual")))
    assert out.get("uid")


def _as_another_process(monkeypatch):
    """A second server: the same token file, none of this one's memory."""
    monkeypatch.setattr(gate, "_store", gate._Store())


def test_a_token_is_not_honoured_for_another_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "one"))
    token = gate.issue(gate.CARD)
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "two"))
    assert gate.is_valid_card_token(token) is False
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, token)
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "one"))
    assert gate.is_valid_card_token(token) is True


def test_the_token_file_holds_no_token_and_is_private():
    token = gate.issue(gate.CARD)
    assert token not in gate._path().read_text(encoding="utf-8")
    if os.name == "posix":
        assert gate._path().stat().st_mode & 0o077 == 0


def test_a_reservation_holds_across_processes_and_only_its_owner_ends_it(monkeypatch):
    token = gate.issue(gate.CARD)
    first = gate._store
    gate.check(GOOD, token)
    _as_another_process(monkeypatch)
    gate.release(token)                                  # not ours to end
    with pytest.raises(gate.ReviewRequired, match="in progress"):
        gate.check(GOOD, token)
    monkeypatch.setattr(gate, "_store", first)
    gate.release(token)
    _as_another_process(monkeypatch)
    gate.check(GOOD, token)


def test_a_reservation_left_by_a_dead_process_is_never_handed_on(monkeypatch):
    token = gate.issue(gate.CARD)
    gate.check(GOOD, token)
    _as_another_process(monkeypatch)
    later = gate.time.time() + 3600
    monkeypatch.setattr(gate.time, "time", lambda: later)
    with pytest.raises(gate.ReviewRequired, match="in progress"):
        gate.check(GOOD, token)


def _unwritable(*_):
    raise PermissionError("read-only")


def test_a_release_the_file_missed_is_recorded_later(monkeypatch):
    token = gate.issue(gate.CARD)
    gate.check(GOOD, token)
    real = gate._write
    monkeypatch.setattr(gate, "_write", _unwritable)
    gate.release(token)
    monkeypatch.setattr(gate, "_write", real)
    gate.check(GOOD, token)


def test_a_spend_the_file_missed_is_not_reusable_elsewhere(monkeypatch):
    token = gate.issue(gate.CARD)
    gate.check(GOOD, token)
    real = gate._write
    monkeypatch.setattr(gate, "_write", _unwritable)
    gate.consume(token)
    monkeypatch.setattr(gate, "_write", real)
    # Spent, not merely still reserved: the next write that works drops it from the file.
    with pytest.raises(gate.ReviewRequired, match="not valid or has expired"):
        gate.check(GOOD, token)
    assert gate._key(token) not in gate._read(gate._path())
    _as_another_process(monkeypatch)
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, token)


def test_expired_tokens_are_dropped_when_another_is_issued(monkeypatch):
    monkeypatch.setattr(gate, "TOKEN_TTL_SECONDS", -1)
    old = gate.issue(gate.CARD)
    monkeypatch.setattr(gate, "TOKEN_TTL_SECONDS", 60)
    new = gate.issue(gate.CARD)
    assert list(gate._read(gate._path())) == [gate._key(new)]
    assert gate._key(old) != gate._key(new)


def test_a_failed_reservation_of_a_stored_token_is_refused_and_leaves_nothing_behind(monkeypatch):
    token = gate.issue(gate.CARD)
    monkeypatch.setattr(gate, "_write", _unwritable)
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, token)
    assert not gate._store.inflight


def test_the_vault_changing_during_a_save_still_spends_the_token(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "one"))
    token = gate.issue(gate.CARD)
    gate.check(GOOD, token)
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "two"))
    gate.consume(token)
    monkeypatch.setenv("LOCI_VAULT_ROOT", str(tmp_path / "one"))
    assert gate.is_valid_card_token(token) is False


@pytest.mark.parametrize("content", [b"not json", b"[1]", b"\xff\xfe", b'{"a":1}', b'{"a":{}}', b"[" * 100000])
def test_a_damaged_token_file_refuses_old_tokens_and_takes_new_ones(content):
    token = gate.issue(gate.CARD)
    gate._path().write_bytes(content)
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, token)
    gate.check(GOOD, gate.issue(gate.CARD))


def test_an_unwritable_store_still_works_once_in_this_process(monkeypatch):
    def refuse(*_):
        raise PermissionError("read-only")
    monkeypatch.setattr(gate, "_write", refuse)
    token = gate.issue(gate.CARD)
    gate.check(GOOD, token)
    gate.consume(token)
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, token)


def test_a_token_stays_spent_when_the_file_cannot_be_updated(monkeypatch):
    token = gate.issue(gate.CARD)                        # in the file
    gate.check(GOOD, token)
    real = gate._write
    monkeypatch.setattr(gate, "_write", lambda *_: (_ for _ in ()).throw(PermissionError("read-only")))
    gate.consume(token)
    monkeypatch.setattr(gate, "_write", real)
    with pytest.raises(gate.ReviewRequired):
        gate.check(GOOD, token)


def test_a_refused_save_says_in_the_server_log_whether_a_token_arrived(capsys):
    for token, word in ((None, "missing"), ("bogus", "not known")):
        with pytest.raises(gate.ReviewRequired):
            gate.check(GOOD, token)
        err = capsys.readouterr().err
        assert f"review_token {word}" in err and "bogus" not in err
