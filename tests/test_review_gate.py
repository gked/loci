"""
tests/test_review_gate.py
Review before save, enforced by the server.

A rule in the loci-save skill is advice, and Claude Desktop skipped the skill: it called
write_vault directly and the review card never appeared. With `review_before_save` on (the
default) write_vault refuses a save that did not come through propose_save. These tests pin the
setting, the tokens, and what a model and the card each see.
"""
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

def test_review_is_required_by_default(monkeypatch):
    monkeypatch.delenv(gate.ENV_VAR)
    assert gate.review_required() is True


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
def test_a_value_it_cannot_read_falls_through_to_on(monkeypatch, tmp_path, junk):
    """A typo in a setting must not quietly turn a safeguard off."""
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "none.yml"))
    monkeypatch.setenv(gate.ENV_VAR, junk)
    assert gate.review_required() is True


def test_an_unreadable_config_file_leaves_it_on(monkeypatch, tmp_path):
    cfg = tmp_path / "config.yml"
    cfg.write_text(": : not yaml : [", encoding="utf-8")
    monkeypatch.setenv("LOCI_CONFIG", str(cfg))
    monkeypatch.delenv(gate.ENV_VAR)
    assert gate.review_required() is True


def test_with_the_setting_off_nothing_is_checked():
    import os
    os.environ[gate.ENV_VAR] = "0"
    gate.check(GOOD, None)              # no token, no error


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
    first = _call("propose_save", {**GOOD, "title": "Central Hub Topic"})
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


def test_a_failed_inbox_approval_opens_nothing(tmp_vault, monkeypatch):
    def boom():
        raise RuntimeError("no plan")
    monkeypatch.setattr(server.vault, "approve_inbox_plan", boom)
    _call("approve_inbox_plan", {})
    assert _write(GOOD).isError


def test_with_the_setting_off_write_vault_works_as_before(tmp_vault, monkeypatch):
    monkeypatch.setenv(gate.ENV_VAR, "0")
    assert not _write(GOOD).isError


# ---------------------------------------------------------------------------
# what the model is told
# ---------------------------------------------------------------------------

def test_the_model_is_told_about_the_token_everywhere_it_might_look():
    assert "review_token" in server.INSTRUCTIONS and "begin_batch" in server.INSTRUCTIONS
    assert "review_token" in server._REVIEW_UNSUPPORTED
    tools = _tools()
    assert "review_token" in tools["write_vault"].description
    assert "review_token" in tools["propose_save"].description
    assert "propose_save" in gate._NEEDS_REVIEW and "begin_batch" in gate._NEEDS_REVIEW


def test_begin_batch_says_not_to_use_it_for_a_single_note():
    text = _tools()["begin_batch"].description
    assert "single note" in text and "approved" in text
