"""
tests/test_save_review.py
The save review: `propose_save` builds a draft without writing it, and the MCP
App view (`ui://loci/node-view.html`) is what turns it into a Save button.

The draft check is advisory. `write_vault` stays the authority — it runs the
same gates when the user clicks Save — so these tests pin two things: that a
draft never touches the vault, and that every problem `write_vault` would
refuse the draft for is reported here first, so the user sees it before the
click rather than after.
"""
import asyncio
import json
import re
import threading
from types import SimpleNamespace

import pytest

from loci import api, mcp_server as server
from loci import review_gate
from loci.mcp_apps import (
    NODE_VIEW_URI,
    REVIEW_LIST_URI,
    SETTINGS_URI,
    SETUP_URI,
    UI_MIME,
    node_view_html,
    review_list_html,
    settings_html,
    setup_html,
)

GOOD = dict(
    type="document",
    title="Save review draft",
    body="# Heading\n\nSome **body** text.\n",
    tags=["draft-tag"],
    summary="A draft used to test the save review.",
    extra_fields={"subtype": "note", "status": "evergreen"},
)


def _vault_files(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# api.propose_save
# ---------------------------------------------------------------------------

def test_a_draft_writes_nothing(tmp_vault):
    before = _vault_files(tmp_vault)
    result = api.propose_save(**GOOD)
    assert result["errors"] == []
    assert _vault_files(tmp_vault) == before


def test_a_draft_echoes_every_field_so_save_can_send_them_back(tmp_vault):
    draft = api.propose_save(
        **GOOD, domains=["technology-engineering"], author="self",
        references=[{"url": "https://example.com", "title": "Ex", "source_type": "article"}],
    )["draft"]
    assert draft["type"] == "document"
    assert draft["title"] == GOOD["title"]
    assert draft["body"] == GOOD["body"]
    assert draft["tags"] == ["draft-tag"]
    assert draft["domains"] == ["technology-engineering"]
    assert draft["summary"] == GOOD["summary"]
    assert draft["author"] == "self"
    assert draft["extra_fields"] == GOOD["extra_fields"]
    assert draft["references"][0]["url"] == "https://example.com"


def test_the_draft_has_no_uid_because_none_exists_until_it_is_saved(tmp_vault):
    result = api.propose_save(**GOOD)
    assert "uid" not in result["draft"]
    assert "uid" not in result


def test_relations_arrive_with_the_title_of_what_they_point_at(tmp_vault):
    result = api.propose_save(**GOOD, relations=[{"uid": "hub00001", "type": "about"}])
    assert result["errors"] == []
    rel = result["relations"][0]
    assert (rel["uid"], rel["type"]) == ("hub00001", "about")
    assert rel["title"] == "Central Hub Topic"
    assert rel["node_type"] == "topic"
    assert rel["missing"] is False


def test_a_relation_to_a_node_that_is_not_there_is_flagged_not_hidden(tmp_vault):
    rel = api.propose_save(**GOOD, relations=[{"uid": "deadbeef", "type": "about"}])["relations"][0]
    assert rel["missing"] is True
    assert rel["title"] is None


def test_an_unknown_relation_type_is_an_error(tmp_vault):
    result = api.propose_save(**GOOD, relations=[{"uid": "hub00001", "type": "no-such-relation"}])
    assert any("no-such-relation" in e for e in result["errors"])


def test_an_unknown_type_is_reported_as_an_error_not_raised(tmp_vault):
    result = api.propose_save(**{**GOOD, "type": "no-such-type"})
    assert any("no-such-type" in e for e in result["errors"])


def test_a_missing_required_field_is_reported(tmp_vault):
    result = api.propose_save(**{**GOOD, "extra_fields": {}})
    assert any("subtype" in e for e in result["errors"])


def test_an_enum_value_outside_its_set_is_reported(tmp_vault):
    result = api.propose_save(**{**GOOD, "extra_fields": {"subtype": "not-a-subtype", "status": "evergreen"}})
    assert any("not-a-subtype" in e for e in result["errors"])


def test_an_empty_title_is_an_error(tmp_vault):
    assert api.propose_save(**{**GOOD, "title": "  "})["errors"]


def test_a_duplicate_title_is_surfaced_as_similar_not_a_refusal(tmp_vault):
    result = api.propose_save(**{**GOOD, "title": "Central Hub Topic"})
    assert result["duplicate"] is None
    assert [s["uid"] for s in result["similar"]] == ["hub00001"]
    assert result["similar"][0]["title"] == "Central Hub Topic"
    assert result["similar"][0]["type"] == "topic"
    assert result["errors"] == []          # a similar title is a note, not a failure


def test_no_duplicate_is_none(tmp_vault):
    assert api.propose_save(**GOOD)["duplicate"] is None


def test_a_draft_that_save_would_accept_is_accepted_by_save(tmp_vault):
    """The two gates must agree: a clean draft saves, with the same fields."""
    result = api.propose_save(**GOOD)
    assert result["errors"] == []
    saved = api.save(**result["draft"])
    assert saved.get("uid")
    assert "errors" not in saved and not saved.get("duplicate")


@pytest.mark.parametrize("override", [
    {"type": "no-such-type"},
    {"extra_fields": {}},
    {"extra_fields": {"subtype": "nope", "status": "evergreen"}},
    {"relations": [{"uid": "hub00001", "type": "no-such-relation"}]},
])
def test_whatever_save_refuses_the_draft_check_reports_first(tmp_vault, override):
    fields = {**GOOD, **override}
    errors = api.propose_save(**fields)["errors"]
    try:
        refused = api.save(**fields).get("errors") or []
    except ValueError as exc:
        refused = [str(exc)]
    assert refused, "test setup: save should refuse this draft"
    assert errors, "propose_save accepted a draft that save refuses"


# ---------------------------------------------------------------------------
# the MCP tool
# ---------------------------------------------------------------------------

def _run_async(coro):
    """Run a coroutine to completion on its own thread. Not asyncio.run() here: under the e2e
    suite Playwright's sync API keeps a loop alive on the main thread for the whole session,
    and asyncio.run() refuses to start beside it (see tests/test_server.py)."""
    box = {}

    def target():
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:      # re-raised on the calling thread
            box["error"] = exc

    t = threading.Thread(target=target)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box["value"]


def _tools():
    return {t.name: t for t in server.mcp._tool_manager.list_tools()}


def _restore_card_off(monkeypatch, tmp_path_factory):
    """Put the server back to the default. The test may have set the env var or pointed LOCI_CONFIG
    at a file saying auto, through the same monkeypatch, which is undone only after this teardown:
    re-applying with those still in place would leave the card on for every later test."""
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path_factory.mktemp("card-off") / "config.yml"))
    assert server.apply_review_card_setting() is False


@pytest.fixture
def card_on(monkeypatch, tmp_path_factory):
    """The review card is off by default; tests of the card turn it on, and put it back off."""
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, "1")
    assert server.apply_review_card_setting() is True
    yield
    _restore_card_off(monkeypatch, tmp_path_factory)


@pytest.fixture
def card_off(monkeypatch, tmp_path_factory):
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    assert server.apply_review_card_setting() is False
    yield
    _restore_card_off(monkeypatch, tmp_path_factory)


@pytest.fixture(autouse=True)
def the_server_ends_each_test_with_the_card_off():
    """Guards the fixtures above: a test that leaves the card on would change every test after it."""
    yield
    assert server._review_card_on is False
    assert not _tools()["propose_save"].meta


def test_propose_save_is_a_tool_with_the_node_view_attached(card_on):
    tool = _tools()["propose_save"]
    assert tool.meta["ui"]["resourceUri"] == NODE_VIEW_URI


def test_propose_save_is_guarded_like_every_tool_that_touches_the_vault():
    fn = server.mcp._tool_manager.get_tool("propose_save").fn
    assert getattr(fn, "__loci_guarded__", False)


def test_propose_save_says_so_when_the_type_saves_automatically(tmp_vault):
    """The preamble makes behavior.yaml outrank the additions; if an addition
    still gated an automatic type through propose_save, the result carries a
    note the model can relay instead of treating the gate as policy."""
    out = _call("propose_save", GOOD).structuredContent

    assert out["policy_note"] == (
        "document (note) is automatic in the user's save policy (behavior.yaml), so a "
        "policy-driven review was not required; a preview the user asked for is "
        "still valid. If you called propose_save because a rule in the vault's "
        "skill additions required review, that rule contradicts the policy — tell "
        "the user in one line; otherwise say nothing about it."
    )


def test_propose_save_has_no_policy_note_for_an_ask_first_type(tmp_vault):
    """project is in ask_first, so proposing it is the policy working."""
    out = _call("propose_save", {**GOOD, "type": "project",
                                 "extra_fields": {"status": "active"}}).structuredContent

    assert "errors" in out and not out["errors"]
    assert "policy_note" not in out


def test_propose_save_has_no_policy_note_when_automatic_saving_is_off(tmp_vault):
    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text("automatic_saving: false\n", encoding="utf-8", newline="\n")

    out = _call("propose_save", GOOD).structuredContent

    assert "policy_note" not in out


def test_propose_save_has_no_policy_note_when_review_is_forced(tmp_vault, monkeypatch):
    """review_before_save makes write_vault demand a token for every type, so
    the note must not tell the model the review was unnecessary."""
    monkeypatch.setenv(review_gate.ENV_VAR, "1")

    out = _call("propose_save", GOOD).structuredContent

    assert "policy_note" not in out


def test_propose_save_has_no_policy_note_on_a_draft_with_errors(tmp_vault):
    unknown = _call("propose_save", {**GOOD, "type": "no-such-type"}).structuredContent
    assert unknown["errors"]
    assert "policy_note" not in unknown

    incomplete = _call("propose_save", {**GOOD, "extra_fields": {"status": "evergreen"}}).structuredContent
    assert incomplete["errors"]
    assert "policy_note" not in incomplete


def test_propose_save_policy_note_follows_a_subtype_rule(tmp_vault):
    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(
        "automatic_saving: true\nask_first: [project]\n"
        "types:\n  document:\n    subtypes:\n      note:\n        automatic_saving: false\n",
        encoding="utf-8", newline="\n",
    )

    asked = _call("propose_save", GOOD).structuredContent
    assert "policy_note" not in asked

    other = _call("propose_save", {**GOOD, "extra_fields": {"subtype": "essay", "status": "evergreen"}}).structuredContent
    assert "document (essay)" in other["policy_note"]


def test_propose_save_survives_a_non_string_subtype(tmp_vault):
    """A malformed subtype used to reach behavior_rules' subtype lookup in a
    policy with subtype rules and raise; propose_save reports such fields in
    errors instead."""
    from loci.tools import behavior_rules

    policy = tmp_vault / "skills" / "behavior.yaml"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(
        "automatic_saving: true\n"
        "types:\n  document:\n    subtypes:\n      note:\n        automatic_saving: false\n",
        encoding="utf-8", newline="\n",
    )
    assert behavior_rules.save_is_automatic("document", ["note"]) is True

    reply = _call("propose_save", {**GOOD, "extra_fields": {"subtype": ["note"], "status": "evergreen"}})
    assert not reply.isError
    assert reply.structuredContent["errors"]
    assert "policy_note" not in reply.structuredContent


def test_api_propose_save_keeps_the_policy_note_to_the_tool(tmp_vault):
    """It is a line for the model about the gate, not part of the draft."""
    assert "policy_note" not in api.propose_save(**GOOD)


def test_write_vault_does_not_carry_the_view():
    """Only the draft shows the card. A direct write_vault must not open one."""
    assert not (_tools()["write_vault"].meta or {}).get("ui")


def _ctx(extensions, client_name="probe"):
    caps = SimpleNamespace(model_extra={"extensions": extensions} if extensions is not None else {})
    client_info = SimpleNamespace(name=client_name, title=None)
    return SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=caps, clientInfo=client_info)))


def test_client_support_needs_the_extension_and_the_mime_type(card_on):
    ok = {"io.modelcontextprotocol/ui": {"mimeTypes": [UI_MIME]}}
    assert server._client_supports_apps(_ctx(ok)) is True
    assert server._client_supports_apps(_ctx(None)) is False
    assert server._client_supports_apps(_ctx({})) is False
    assert server._client_supports_apps(_ctx({"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]}})) is False
    assert server._client_supports_apps(_ctx({"io.modelcontextprotocol/ui": {}})) is False


def test_client_support_is_false_for_a_client_that_declares_the_but_does_not_render(card_on):
    """Dispatch declares the UI extension but its phone app and desktop relay
    render no card. A "shown" result there would promise buttons the user never sees."""
    ok = {"io.modelcontextprotocol/ui": {"mimeTypes": [UI_MIME]}}
    assert server._client_supports_apps(_ctx(ok, client_name="Dispatch")) is False
    assert server._client_supports_apps(_ctx(ok, client_name="dispatch-relay")) is False
    assert server._client_supports_apps(_ctx(ok, client_name="Agent Native")) is False
    assert server._client_supports_apps(_ctx(ok, client_name="AgentNative")) is False
    assert server._client_supports_apps(_ctx(ok, client_name="Agent.Native")) is False
    assert server._client_supports_apps(_ctx(ok, client_name="  DISPATCH  ")) is False
    titled = _ctx(ok, client_name="mcp-client")
    titled.session.client_params.clientInfo.title = "Dispatch"
    assert server._client_supports_apps(titled) is False
    assert server._client_supports_apps(_ctx(ok, client_name="Claude Desktop")) is True


def test_a_client_name_that_cannot_be_read_is_blank_and_the_declaration_decides(tmp_vault, card_on):
    assert server._client_name(object()) == ""
    assert server._client_name(None) == ""
    assert _review_seen_by(CARD, client_name="")["review"] == "shown"


def test_client_support_is_false_when_the_session_cannot_be_read():
    assert server._client_supports_apps(None) is False
    assert server._client_supports_apps(SimpleNamespace()) is False
    assert server._client_supports_apps(SimpleNamespace(session=SimpleNamespace(client_params=None))) is False


def _call(name, args):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return await client.call_tool(name, args)
    return _run_async(run())


def _handshake(extensions, client_name="probe"):
    """[tools/list, propose_save result] as a client sees them after a real initialize handshake
    declaring `extensions`.

    The other tests fake the request context; this is the one that proves the whole chain: the
    declaration crosses the wire, FastMCP hands the tool its Context, and the tool reads it."""
    import anyio
    import mcp.types as types
    from mcp.client.session import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    async def run():
        out = []
        srv = server.mcp._mcp_server
        async with create_client_server_memory_streams() as (c, s):
            async with anyio.create_task_group() as tg:
                tg.start_soon(lambda: srv.run(s[0], s[1], srv.create_initialization_options()))
                async with ClientSession(c[0], c[1]) as session:
                    caps = types.ClientCapabilities.model_validate({"extensions": extensions} if extensions else {})
                    await session.send_request(types.ClientRequest(types.InitializeRequest(
                        params=types.InitializeRequestParams(
                            protocolVersion=types.LATEST_PROTOCOL_VERSION, capabilities=caps,
                            clientInfo=types.Implementation(name=client_name, version="0")))), types.InitializeResult)
                    await session.send_notification(types.ClientNotification(types.InitializedNotification()))
                    out.append((await session.list_tools()).tools)
                    out.append((await session.call_tool("propose_save", GOOD)).structuredContent)
                    tg.cancel_scope.cancel()
        return out
    return _run_async(run())


def _review_seen_by(extensions, client_name="probe"):
    """The whole propose_save result as a client sees it after a real handshake."""
    return _handshake(extensions, client_name)[1]


@pytest.mark.parametrize("extensions, expected", [
    ({"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}, "shown"),
    (None, "unsupported"),
    ({"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html"]}}, "unsupported"),
    ({"some.other/extension": {}}, "unsupported"),
])
def test_the_card_is_offered_only_to_a_client_that_declared_it_in_the_handshake(tmp_vault, card_on, extensions, expected):
    assert _review_seen_by(extensions)["review"] == expected


def test_a_client_that_declares_the_but_does_not_render_gets_the_chat_flow(tmp_vault, card_on):
    """Dispatch declares the MCP Apps extension, but its phone app and desktop relay
    render no card. The server must not say 'shown'; it must offer the chat flow with
    a review_token the model can use."""
    out = _review_seen_by(
        {"io.modelcontextprotocol/ui": {"mimeTypes": [UI_MIME]}},
        client_name="Dispatch",
    )
    assert out["review"] == "unsupported"
    assert out["review_token"]
    assert "write_vault" in out["message"]


def test_a_dispatch_like_client_gets_a_token_that_can_write(tmp_vault, card_on, monkeypatch):
    """The unsupported path is not just a different message: its token is bound to
    the draft and spends once, so the chat flow actually saves the note."""
    from loci import review_gate

    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    review_gate.reset()
    out = _review_seen_by(
        {"io.modelcontextprotocol/ui": {"mimeTypes": [UI_MIME]}},
        client_name="Dispatch",
    )
    written = _call("write_vault", {**out["draft"], "review_token": out["review_token"]})
    assert not written.isError, written.content
    assert json_of(written).get("uid")
    again = _call("write_vault", {**out["draft"], "review_token": out["review_token"], "allow_duplicate": True})
    assert again.isError                       # single use


CARD = {"io.modelcontextprotocol/ui": {"mimeTypes": [UI_MIME]}}


@pytest.mark.parametrize("value", ["off", "OFF", " off ", "false", "no", "0"])
def test_review_card_off_sends_any_declaring_client_to_the_chat_review(tmp_vault, card_on, monkeypatch, value):
    """The general escape: a client that declares the card, shows none and is on no list.
    The user, not the model, switches it to chat; the chat review still needs its token."""
    from loci import review_gate
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, value)
    out = _review_seen_by(CARD, client_name="Some Future Host")
    assert out["review"] == "unsupported" and out["review_token"]


@pytest.mark.parametrize("value", ["auto", "AUTO", " on ", "true", "yes", "1"])
def test_review_card_auto_leaves_the_declaration_in_charge(tmp_vault, card_on, monkeypatch, value):
    from loci import review_gate
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, value)
    assert _review_seen_by(CARD, client_name="Claude Desktop")["review"] == "shown"


@pytest.mark.parametrize("value", ["maybe", "", "   "])
def test_review_card_unreadable_or_blank_is_off(tmp_vault, card_on, monkeypatch, value):
    """A typo is off, not auto: the card is experimental. A blank variable falls through to
    config.yml, and with nothing there the card is off too."""
    from loci import review_gate
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, value)
    out = _review_seen_by(CARD, client_name="Claude Desktop")
    assert out["review"] == "unsupported" and out["review_token"]


def test_review_card_is_read_from_the_config_file_and_the_env_var_wins(tmp_vault, card_on, monkeypatch, tmp_path):
    from loci import review_gate
    monkeypatch.delenv(review_gate.CARD_ENV_VAR)        # card_on started the server with it on
    cfg = tmp_path / "config.yml"
    monkeypatch.setenv("LOCI_CONFIG", str(cfg))
    cfg.write_text("review_card: off\n", encoding="utf-8")       # YAML reads a bare off as False
    assert review_gate.card_allowed() is False
    assert _review_seen_by(CARD, client_name="Claude Desktop")["review"] == "unsupported"
    cfg.write_text('review_card: "off"\n', encoding="utf-8")
    assert review_gate.card_allowed() is False
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, "auto")
    assert review_gate.card_allowed() is True
    cfg.write_text("review_card: auto\n", encoding="utf-8")
    monkeypatch.delenv(review_gate.CARD_ENV_VAR)
    assert review_gate.card_allowed() is True


def test_review_card_is_off_when_nothing_sets_it(monkeypatch, tmp_path):
    from loci import review_gate
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path / "none.yml"))
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    assert review_gate.card_allowed() is False


def test_review_card_off_still_needs_the_token_to_save(tmp_vault, card_on, monkeypatch):
    """off moves a client to the chat review; it is not a way around the review."""
    from loci import review_gate
    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, "off")
    review_gate.reset()
    assert _call("write_vault", GOOD).isError
    out = _review_seen_by(CARD, client_name="Claude Desktop")
    assert not _call("write_vault", {**out["draft"], "review_token": out["review_token"]}).isError


def test_a_shown_card_tells_the_model_what_the_user_does_when_no_card_appears():
    for text in (server._REVIEW_SHOWN, server._REVIEW_SHOWN_DUPLICATE, server._REVIEW_SHOWN_WITH_ERRORS):
        assert "review_card: off" in text and "LOCI_REVIEW_CARD" in text
        assert "do not save around it" in text and "restart" in text


@pytest.mark.parametrize("env, config, allowed", [
    ("maybe", "auto", False),      # a set env var decides, even when it is a typo (off)
    ("auto", "off", True),
    ("", "auto", True),            # a blank one is ignored
    ("   ", "auto", True),
    ("", "off", False),
    (None, "[auto]", False),       # a list is not auto
    (None, "{a: auto}", False),
    (None, "auto", True),
    (None, "1", True),
    (None, "0", False),
    (None, "no", False),
])
def test_review_card_env_and_config_combinations(monkeypatch, tmp_path, env, config, allowed):
    from loci import review_gate
    cfg = tmp_path / "config.yml"
    cfg.write_text(f"review_card: {config}\n", encoding="utf-8")
    monkeypatch.setenv("LOCI_CONFIG", str(cfg))
    if env is None:
        monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(review_gate.CARD_ENV_VAR, env)
    assert review_gate.card_allowed() is allowed


def test_a_config_file_that_is_not_utf8_reads_as_unset(monkeypatch, tmp_path):
    from loci import review_gate
    cfg = tmp_path / "config.yml"
    cfg.write_bytes(b"review_card: auto\nreview_before_save: false\n\xff\xfe")
    monkeypatch.setenv("LOCI_CONFIG", str(cfg))
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    monkeypatch.delenv(review_gate.ENV_VAR, raising=False)
    assert review_gate.card_allowed() is False
    assert review_gate.review_required() is False


# ---------------------------------------------------------------------------
# the review_card setting: off by default
# ---------------------------------------------------------------------------

APPS = {"io.modelcontextprotocol/ui": {"mimeTypes": [UI_MIME]}}


def _write_config(isolated_config, text):
    isolated_config.write_text(text, encoding="utf-8")


def test_the_card_is_off_when_nothing_turns_it_on(monkeypatch):
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    assert review_gate.card_allowed() is False


@pytest.mark.parametrize("value, expected", [
    ("1", True), ("true", True), (" ON ", True), ("yes", True), ("auto", True),
    ("0", False), ("false", False), ("off", False), ("no", False),
])
def test_the_environment_turns_the_card_on_or_off(monkeypatch, value, expected):
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, value)
    assert review_gate.card_allowed() is expected


@pytest.mark.parametrize("line, expected", [
    ("review_card: true\n", True),
    ("review_card: on\n", True),
    ("review_card: auto\n", True),
    ("review_card: off\n", False),
    ("review_card: false\n", False),
    ("review_card: maybe\n", False),       # a typo is off, not an error
    ("review_card: [true]\n", False),
    ("language: en\n", False),
    ("- not a mapping\n", False),
    ("review_card: [unclosed\n", False),    # unparseable YAML is off, not an error
])
def test_config_yml_turns_the_card_on(monkeypatch, isolated_config, line, expected):
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    _write_config(isolated_config, line)
    assert review_gate.card_allowed() is expected


def test_the_environment_wins_over_config_yml(monkeypatch, isolated_config):
    _write_config(isolated_config, "review_card: true\n")
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, "0")
    assert review_gate.card_allowed() is False
    _write_config(isolated_config, "review_card: false\n")
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, "1")
    assert review_gate.card_allowed() is True


def test_an_unrecognised_environment_value_is_off_even_over_config_yml(monkeypatch, isolated_config):
    _write_config(isolated_config, "review_card: auto\n")
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, "perhaps")
    assert review_gate.card_allowed() is False


def test_the_card_is_read_from_config_yml_even_with_a_vault_root_in_the_environment(monkeypatch, isolated_config, tmp_vault):
    """load_config() hides every key but the vault root when LOCI_VAULT_ROOT is set."""
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    _write_config(isolated_config, "review_card: true\n")
    assert review_gate.card_allowed() is True


def test_with_the_card_off_propose_save_carries_no_view_link(card_off):
    """A host renders the view for any tool that links it, whatever the result says."""
    assert _tools()["propose_save"].meta is None


@pytest.mark.parametrize("value", ["0", "false", "no", "off", " OFF "])
def test_the_environment_turns_the_card_off_even_when_config_yml_turns_it_on(monkeypatch, isolated_config, value):
    _write_config(isolated_config, "review_card: true\n")
    monkeypatch.setenv(review_gate.CARD_ENV_VAR, value)
    assert review_gate.card_allowed() is False


@pytest.mark.parametrize("line, expected", [("review_card: 1\n", True), ("review_card: 0\n", False), ("review_card: 2\n", False)])
def test_config_yml_takes_1_and_0_like_the_environment(monkeypatch, isolated_config, line, expected):
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    _write_config(isolated_config, line)
    assert review_gate.card_allowed() is expected


def test_a_config_that_is_not_utf8_leaves_the_card_off_and_does_not_raise(monkeypatch, isolated_config):
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    isolated_config.write_bytes("# caf\u00e9\nreview_card: true\n".encode("latin-1"))
    assert review_gate.card_allowed() is False


def test_a_config_that_cannot_be_opened_leaves_the_card_off(monkeypatch, tmp_path):
    """A directory where the file should be: open() raises an OSError."""
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    monkeypatch.setenv("LOCI_CONFIG", str(tmp_path))
    assert review_gate.card_allowed() is False


def _resources_listed():
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return [str(r.uri) for r in (await client.list_resources()).resources]
    return _run_async(run())


def test_with_the_card_off_the_view_is_not_listed_as_a_resource(card_off):
    assert NODE_VIEW_URI not in _resources_listed()


def test_with_the_card_on_the_view_is_listed_as_a_resource(card_on):
    assert NODE_VIEW_URI in _resources_listed()


@pytest.mark.parametrize("env, expected", [(None, False), ("1", True), ("0", False)])
def test_the_setting_is_applied_when_the_server_starts(tmp_path, env, expected):
    """Every other test applies the setting itself; this one checks a fresh import of the server,
    including the default: no variable and no config file means off."""
    import json as _json
    import os as _os
    import subprocess
    import sys
    code = ("import json; from loci import mcp_server as s; "
            "t = s.mcp._tool_manager.get_tool('propose_save'); "
            "print(json.dumps([s._review_card_on, t.meta, "
            "s.NODE_VIEW_URI in s.mcp._resource_manager._resources]))")
    child_env = {k: v for k, v in _os.environ.items() if k != review_gate.CARD_ENV_VAR}
    child_env["LOCI_CONFIG"] = str(tmp_path / "missing" / "config.yml")
    if env is not None:
        child_env[review_gate.CARD_ENV_VAR] = env
    out = subprocess.run([sys.executable, "-c", code], env=child_env, capture_output=True, text=True,
                         check=True, timeout=120).stdout.strip().splitlines()[-1]
    on, meta, listed = _json.loads(out)
    assert on is expected
    assert (meta or {}).get("ui", {}).get("resourceUri") == (NODE_VIEW_URI if expected else None)
    assert listed is expected


def test_with_the_card_off_a_rendering_client_is_not_offered_the_card(tmp_vault, card_off):
    tools, out = _handshake(APPS)
    meta = next(t for t in tools if t.name == "propose_save").meta or {}
    assert "ui" not in meta and "ui/resourceUri" not in meta
    assert out["review"] == "unsupported"
    assert out["message"] == server._REVIEW_UNSUPPORTED
    assert server._client_supports_apps(_ctx(APPS)) is False


def test_with_the_card_off_by_default_a_rendering_client_saves_through_chat(tmp_vault, card_off, monkeypatch):
    """What every Claude Desktop install now does: no card, a chat token bound to the draft, one save."""
    monkeypatch.setenv(review_gate.ENV_VAR, "1")
    review_gate.reset()
    out = _review_seen_by(APPS, client_name="Claude Desktop")
    assert out["review"] == "unsupported" and out["review_token"]
    assert _call("write_vault", GOOD).isError                          # no token: refused
    written = _call("write_vault", {**out["draft"], "review_token": out["review_token"]})
    assert not written.isError, written.content
    assert json_of(written).get("uid")
    again = _call("write_vault", {**out["draft"], "review_token": out["review_token"], "allow_duplicate": True})
    assert again.isError                                               # single use


@pytest.mark.parametrize("how", ["env", "config"])
def test_turning_the_card_on_while_the_server_runs_waits_for_a_restart(tmp_vault, card_off, isolated_config, monkeypatch, how):
    """Started off, propose_save has no view link in tools/list, so no host can draw the card:
    the result must not say 'shown' until a restart links it."""
    if how == "env":
        monkeypatch.setenv(review_gate.CARD_ENV_VAR, "1")
    else:
        _write_config(isolated_config, "review_card: auto\n")
    assert review_gate.card_allowed() is True                          # the setting itself is on
    tools, out = _handshake(APPS)
    assert not next(t for t in tools if t.name == "propose_save").meta
    assert out["review"] == "unsupported" and out["review_token"]
    assert server._client_supports_apps(_ctx(APPS)) is False


def test_with_the_card_on_the_same_client_gets_the_link_and_the_card(tmp_vault, card_on):
    tools, out = _handshake(APPS)
    meta = next(t for t in tools if t.name == "propose_save").meta
    assert meta["ui"]["resourceUri"] == NODE_VIEW_URI
    assert meta["ui/resourceUri"] == NODE_VIEW_URI
    assert out["review"] == "shown"


def test_the_setting_is_turned_on_from_config_yml_too(tmp_vault, isolated_config, monkeypatch):
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)
    _write_config(isolated_config, "review_card: true\n")
    try:
        assert server.apply_review_card_setting() is True
        assert _review_seen_by(APPS)["review"] == "shown"
        _write_config(isolated_config, "review_card: false\n")
        assert server.apply_review_card_setting() is False
        assert _review_seen_by(APPS)["review"] == "unsupported"
    finally:
        isolated_config.write_text("", encoding="utf-8")
        server.apply_review_card_setting()


def test_turning_the_card_on_does_not_share_the_link_between_calls(card_on):
    """The meta handed to the tool is a copy: a host-side mutation cannot leak into the constant."""
    _tools()["propose_save"].meta["ui"]["resourceUri"] = "ui://elsewhere"
    assert server._PROPOSE_SAVE_UI_META["ui"]["resourceUri"] == NODE_VIEW_URI


def test_a_host_that_cannot_render_is_told_to_confirm_in_chat(tmp_vault):
    """The in-memory client declares no UI extension, like Hermes or any text-only host."""
    result = _call("propose_save", GOOD)
    out = result.structuredContent
    assert out["review"] == "unsupported"
    assert "write_vault" in out["message"]
    assert out["draft"]["title"] == GOOD["title"]


def test_the_message_for_a_rendering_host_forbids_writing_around_the_button(tmp_vault, monkeypatch):
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: True)
    out = _call("propose_save", GOOD).structuredContent
    assert out["review"] == "shown"
    assert "do not call write_vault" in out["message"].lower()


def test_a_draft_with_errors_is_not_shown_as_ready(tmp_vault, monkeypatch):
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: True)
    out = _call("propose_save", {**GOOD, "extra_fields": {}}).structuredContent
    assert out["errors"]
    assert out["review"] == "shown"          # the user still sees the draft and the problems
    assert "fix" in out["message"].lower()


def test_propose_save_leaves_the_vault_as_it_found_it(tmp_vault):
    _call("list_vault", {})          # the first guarded call seeds meta/; that is not the draft's doing
    before = _vault_files(tmp_vault)
    _call("propose_save", GOOD)
    assert _vault_files(tmp_vault) == before


def test_a_tag_that_repeats_the_type_is_warned_about_before_the_save(tmp_vault):
    result = api.propose_save(**{**GOOD, "tags": ["document"]})
    assert result["tag_warnings"]
    assert "tag_warnings" not in api.propose_save(**GOOD)


# ---------------------------------------------------------------------------
# the view resource
# ---------------------------------------------------------------------------

def test_the_view_is_served_as_an_mcp_app_resource(card_on):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return await client.read_resource(NODE_VIEW_URI)
    content = _run_async(run()).contents[0]
    assert content.mimeType == UI_MIME == "text/html;profile=mcp-app"
    assert content.text == node_view_html()
    assert "<!doctype html>" in content.text.lower()


def test_the_view_ships_inside_the_package():
    """It is read at runtime, so it must live under src/loci/ to reach the wheel."""
    from pathlib import Path
    import loci
    assert Path(loci.__file__).parent in Path(__import__("loci.mcp_apps", fromlist=["x"]).__file__).parents
    assert len(node_view_html()) > 2000


def test_the_view_makes_no_network_requests():
    """The host's default CSP blocks them; a view that needs one is broken in Claude."""
    html = node_view_html()
    for needle in ("http://", "https://", "fetch(", "XMLHttpRequest", "WebSocket", "<script src", "@import"):
        assert needle not in html, needle


# ---------------------------------------------------------------------------
# found in review: each of these was a defect or an unpinned behaviour
# ---------------------------------------------------------------------------

def test_the_draft_leaves_out_what_is_unset_so_it_validates_against_write_vault(tmp_vault):
    """write_vault declares `summary: str = None`; an explicit null fails its schema, so a
    draft with no summary used to be rejected on the way back."""
    draft = api.propose_save(type="document", title="No summary", body="b",
                             extra_fields={"subtype": "note", "status": "evergreen"})["draft"]
    assert "summary" not in draft and "tags" not in draft and "relations" not in draft
    assert None not in draft.values()


@pytest.mark.parametrize("fields", [
    dict(type="document", title="Round trip, bare", body="b", extra_fields={"subtype": "note", "status": "evergreen"}),
    dict(GOOD, title="Round trip, full", domains=["technology-engineering"], author="alice",
         relations=[{"uid": "hub00001", "type": "about"}],
         references=[{"url": "https://example.com", "title": "Ex", "source_type": "article"}]),
])
def test_the_draft_goes_back_through_write_vault_unchanged(tmp_vault, fields):
    """The whole point of echoing it: through the MCP schema, not just the Python call."""
    draft = _call("propose_save", fields).structuredContent["draft"]
    written = _call("write_vault", draft)
    assert not written.isError, written.content
    assert json_of(written).get("uid")


def json_of(result):
    import json
    return result.structuredContent or json.loads(result.content[0].text)


def test_the_draft_echoes_a_custom_author(tmp_vault):
    assert api.propose_save(**GOOD, author="alice")["draft"]["author"] == "alice"


def test_a_check_that_raises_becomes_an_error_the_card_can_show(tmp_vault):
    result = api.propose_save(**{**GOOD, "extra_fields": {"subtype": ["a"], "status": "evergreen"}})
    assert result["errors"] and result["draft"]["title"] == GOOD["title"]


def test_a_malformed_uid_is_an_error(tmp_vault):
    r = api.propose_save(**{**GOOD, "extra_fields": {**GOOD["extra_fields"], "uid": "XYZ"}})
    assert any("not a valid uid" in e for e in r["errors"])


def test_a_taken_uid_is_an_error(tmp_vault):
    from loci.tools.frontmatter import load_frontmatter
    taken = next(
        str(fm["uid"]) for p in tmp_vault.glob("*.md")
        for fm in [load_frontmatter(p.read_text(encoding="utf-8"))[0] or {}]
        if re.fullmatch(r"[0-9a-f]{8}", str(fm.get("uid", "")))
    )
    r = api.propose_save(**{**GOOD, "extra_fields": {**GOOD["extra_fields"], "uid": taken}})
    assert any("already belongs" in e for e in r["errors"])


def test_has_asset_problems_are_reported_both_ways(tmp_vault):
    bad = api.propose_save(**{**GOOD, "extra_fields": {**GOOD["extra_fields"], "has_asset": [{"scheme": "nope", "path": "x"}]}})
    assert any("has_asset" in e for e in bad["errors"])
    soft = api.propose_save(**{**GOOD, "extra_fields": {**GOOD["extra_fields"], "has_asset": "nonsense://x"}})
    assert soft["errors"] == [] and any("has_asset" in w for w in soft["warnings"])


def test_body_inside_extra_fields_is_rerouted_like_write_item_does(tmp_vault):
    used = api.propose_save(**{**GOOD, "body": "", "extra_fields": {**GOOD["extra_fields"], "body": "from extra"}})
    assert used["draft"]["body"] == "from extra"
    assert "body" not in used["draft"]["extra_fields"]
    assert any("used as the body" in w for w in used["warnings"])
    kept = api.propose_save(**{**GOOD, "body": "argument", "extra_fields": {**GOOD["extra_fields"], "body": "extra"}})
    assert kept["draft"]["body"] == "argument" and "body" not in kept["draft"]["extra_fields"]
    assert any("argument won" in w for w in kept["warnings"])


def test_a_duplicate_source_url_is_reported_under_a_different_title(tmp_vault):
    first = api.save(type="bookmark", title="First bookmark", body="x",
                     extra_fields={"source_url": "https://example.com/a", "site_name": "ex", "subtype": "link"})
    assert first.get("uid"), first
    r = api.propose_save(type="bookmark", title="A different title", body="y",
                         extra_fields={"source_url": "https://example.com/a", "site_name": "ex", "subtype": "link"})
    assert r["duplicate"] and r["duplicate"]["uid"] == first["uid"]
    assert r["similar"] == []          # a URL match is a refusal, not a title similarity


def test_a_url_match_is_not_listed_as_similar_even_when_the_title_matches(tmp_vault):
    first = api.save(type="bookmark", title="Same title", body="x",
                     extra_fields={"source_url": "https://example.com/same", "site_name": "ex", "subtype": "link"})
    r = api.propose_save(type="bookmark", title="same title", body="y",
                         extra_fields={"source_url": "https://example.com/same", "site_name": "ex", "subtype": "link"})
    assert r["duplicate"]["uid"] == first["uid"]
    assert r["similar"] == []          # the node is the URL refusal, not a title-only similarity


def test_an_unknown_type_never_looks_up_a_duplicate(tmp_vault):
    r = api.propose_save(**{**GOOD, "type": "no-such-type", "title": "Central Hub Topic"})
    assert r["duplicate"] is None and r["errors"]


def test_an_unreadable_graph_does_not_call_relations_missing(tmp_vault, monkeypatch):
    def boom(root):
        raise RuntimeError("graph is broken")
    monkeypatch.setattr(api.graph, "get", boom)
    rel = api.propose_save(**GOOD, relations=[{"uid": "hub00001", "type": "about"}])["relations"][0]
    assert rel["missing"] is False and rel["title"] is None


def test_tag_advice_knows_the_subtype_and_the_relations(tmp_vault):
    assert api.propose_save(**{**GOOD, "tags": ["note"]})["tag_warnings"], "a tag repeating the subtype"
    bare = api.propose_save(**{**GOOD, "tags": ["central-hub-topic"]})["tag_warnings"][0]
    linked = api.propose_save(**{**GOOD, "tags": ["central-hub-topic"],
                                 "relations": [{"uid": "hub00001", "type": "about"}]})["tag_warnings"][0]
    assert "relation" in bare and "already links" in linked


def test_each_review_state_gets_its_own_instruction(tmp_vault, monkeypatch):
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: True)
    first = api.save(type="bookmark", title="Existing bookmark", body="x",
                     extra_fields={"source_url": "https://example.com/dup", "site_name": "ex", "subtype": "link"})
    clean = _call("propose_save", GOOD).structuredContent
    dup = _call("propose_save", {
        "type": "bookmark", "title": "A different bookmark", "body": "y",
        "extra_fields": {"source_url": "https://example.com/dup", "site_name": "ex", "subtype": "link"},
    }).structuredContent
    bad = _call("propose_save", {**GOOD, "extra_fields": {}}).structuredContent
    assert clean["message"] == server._REVIEW_SHOWN
    assert dup["message"] == server._REVIEW_SHOWN_DUPLICATE and "do not ask about the duplicate" in dup["message"].lower()
    assert bad["message"] == server._REVIEW_SHOWN_WITH_ERRORS and "once more" in bad["message"]
    # the gate's own advice ("ask the user whether to update...") would send the model to ask again in chat
    assert dup["duplicate"]["uid"] == first["uid"] and "message" not in dup["duplicate"]
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: False)
    out = _call("propose_save", GOOD).structuredContent
    assert out["message"] == server._REVIEW_UNSUPPORTED and "do not call write_vault" not in out["message"].lower()


def test_the_tool_description_says_to_stop_when_the_card_is_shown():
    assert "do not call" in _tools()["propose_save"].description.lower()


def test_an_empty_summary_is_kept_because_save_would_store_it(tmp_vault):
    assert api.propose_save(**{**GOOD, "summary": ""})["draft"]["summary"] == ""


def test_a_relation_to_a_node_that_is_not_there_is_a_warning_the_model_sees(tmp_vault):
    out = api.propose_save(**GOOD, relations=[{"uid": "nosuchid", "type": "about"}])
    assert out["errors"] == [] and any("nosuchid" in w for w in out["warnings"])


def test_propose_save_is_marked_read_only_so_a_host_need_not_ask_per_call():
    assert _tools()["propose_save"].annotations.readOnlyHint is True


def test_the_messages_tell_the_model_what_to_say_about_a_stale_card_and_how_often_to_retry():
    assert "out of date" in server._REVIEW_SHOWN
    assert "at most once" in server._REVIEW_SHOWN_WITH_ERRORS and "never invent" in server._REVIEW_SHOWN_WITH_ERRORS
    assert "out of date" in server._REVIEW_SHOWN_WITH_ERRORS


def test_the_russian_save_skill_also_passes_the_review_token_and_keeps_text_out_of_save_asset():
    from loci.skill_assembly import SKILLS_DIR
    for name in ("SKILL.md", "SKILL.ru-RU.md"):
        text = (SKILLS_DIR / "loci-save" / name).read_text(encoding="utf-8")
        assert "review_token" in text, name
        assert "is_base64=<bool>" not in text, name     # text goes through propose_save, not save_asset


def test_the_save_skill_tells_the_model_to_stop_at_the_card_and_what_to_do_after():
    text = api.read_skill("loci-save")
    step = text[text.index("loci__propose_save"):]
    for phrase in ('review: "shown"', "stop", "never call `loci__write_vault` yourself", "unsupported", "show the draft from `draft`", "review_token", "ask-first"):
        assert phrase in step, phrase


def test_every_shown_message_that_can_be_followed_by_a_new_proposal_warns_about_the_old_card():
    for text in (server._REVIEW_SHOWN, server._REVIEW_SHOWN_DUPLICATE, server._REVIEW_SHOWN_WITH_ERRORS):
        assert "out of date" in text
    assert "Do not call write_vault" in server._REVIEW_SHOWN_WITH_ERRORS
    assert "once" in server._REVIEW_UNSUPPORTED and "ask what to change" in server._REVIEW_UNSUPPORTED


def test_a_draft_that_is_a_duplicate_and_invalid_gets_the_errors_message(tmp_vault, monkeypatch):
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: True)
    first = api.save(type="document", title="Existing", body="x",
                     extra_fields={"source_url": "https://example.com/dup-invalid", "status": "evergreen", "subtype": "note"})
    out = _call("propose_save", {
        "type": "document", "title": "Another", "body": "y",
        "extra_fields": {"source_url": "https://example.com/dup-invalid"},
    }).structuredContent
    assert out["message"] == server._REVIEW_SHOWN_WITH_ERRORS
    assert out["duplicate"]["uid"] == first["uid"] and "message" not in out["duplicate"]


def test_the_russian_skill_says_the_same_about_the_save_flow():
    from pathlib import Path
    import loci
    ru = (Path(loci.__file__).parent / "skills" / "loci-save" / "SKILL.ru-RU.md").read_text(encoding="utf-8")
    for phrase in ("loci__propose_save", "ask-first", "review_token", "остановитесь", "не вызывайте"):
        assert phrase in ru, phrase


def test_the_errors_message_tells_the_model_what_the_card_can_and_cannot_fix():
    text = server._REVIEW_SHOWN_WITH_ERRORS
    assert "empty title" in text and "remove a relation" in text and "supply one" in text
    assert "Mention any `warnings`" in server._REVIEW_UNSUPPORTED


def test_the_chat_review_message_shows_the_similar_list_as_a_heads_up():
    assert "`similar`" in server._REVIEW_UNSUPPORTED
    assert "non-blocking heads-up" in server._REVIEW_UNSUPPORTED


def test_the_view_is_linked_by_both_spellings_of_the_resource_key(card_on):
    meta = _tools()["propose_save"].meta
    assert meta["ui"]["resourceUri"] == meta["ui/resourceUri"] == server.NODE_VIEW_URI


def test_the_views_type_colours_are_the_apps():
    """The card copies the React app's palette. A colour changed in one place must fail here."""
    import re
    from pathlib import Path
    from loci.mcp_apps import node_view_html
    view = dict(re.findall(r'(\w+): "(#[0-9a-f]{6})"', re.search(r"const TYPE_COLOR = \{(.*?)\};", node_view_html(), re.S).group(1)))
    root = Path(__file__).resolve().parent.parent / "app" / "src" / "constants.js"
    if not root.exists():
        pytest.skip("the app is not part of this checkout")
    app = dict(re.findall(r'\["(\w+)", "(#[0-9a-f]{6})"\]', root.read_text(encoding="utf-8").split("export const TYPE_COLOR")[0]))
    assert view == app


def test_a_request_to_preview_a_note_is_answered_with_the_card_not_chat_text():
    """The model once described the draft in chat when asked for a preview and only showed the card on a second ask."""
    assert "preview" in _tools()["propose_save"].description.lower()
    assert 'On `review: "shown"` the card is the preview' in api.read_skill("loci-save")


def test_with_the_card_off_by_default_the_skill_shows_the_draft_in_chat():
    """Every client takes the 'unsupported' branch by default, and its message asks for the whole draft."""
    skill = api.read_skill("loci-save")
    assert "while the review card is off" in skill and "show the draft from `draft`" in skill


def test_the_russian_skill_says_the_same(monkeypatch):
    monkeypatch.setenv("LOCI_LANGUAGE", "ru-RU")
    skill = api.read_skill("loci-save")
    assert 'При `review: "shown"` карточка и есть предпросмотр' in skill
    assert "покажите черновик из `draft`" in skill
    assert "пока карточка проверки выключена" in skill


def test_a_model_that_never_reads_the_skill_is_still_told_to_read_it():
    """Claude Desktop skipped loci-save and called write_vault; the handshake now carries the
    standing instructions, which point at the skill rather than repeating the save procedure."""
    assert "read_skill" in server.INSTRUCTIONS and "Loci is the user's knowledge vault" in server.INSTRUCTIONS
    assert server.mcp.instructions == server.INSTRUCTIONS
    description = _tools()["write_vault"].description
    assert "propose_save" in description and "confirmed" in description


def test_the_instructions_reach_the_client_in_the_handshake(tmp_vault):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return (await client.initialize()).instructions

    assert "Loci is my main long-term memory" in _run_async(run())


# ---------------------------------------------------------------------------
# save_asset: the per-type rule guards documents written from text, not only the force
# ---------------------------------------------------------------------------

def test_save_asset_refuses_a_document_from_text_when_the_type_is_ask_first(tmp_vault):
    """review_before_save is unset here (conftest keeps it off); the per-type rule alone
    must refuse a document written from text, exactly as write_vault would."""
    (tmp_vault / "skills" / "behavior.yaml").write_text("automatic_saving: false\n", encoding="utf-8")
    args = dict(format="md", mime_type="text/markdown", title="Ask first note",
                content="# hi", node_type="document")
    refused = json_of(_call("save_asset", args))
    assert not refused.get("uid")
    assert "propose_save" in json.dumps(refused)
    assert not (tmp_vault / "ask-first-note.md").exists()


def test_save_asset_refuses_a_document_from_base64_text_when_the_type_is_ask_first(tmp_vault):
    """The base64 call site consults the same per-type rule, so text encoded to dodge the
    review is still refused when the document type is ask-first."""
    import base64
    (tmp_vault / "skills" / "behavior.yaml").write_text("automatic_saving: false\n", encoding="utf-8")
    args = dict(format="md", mime_type="text/markdown", title="Encoded note", node_type="document",
                content=base64.b64encode("# hi".encode()).decode(), is_base64=True)
    refused = json_of(_call("save_asset", args))
    assert not refused.get("uid")
    assert "propose_save" in json.dumps(refused)


def test_save_asset_writes_a_document_from_text_when_the_type_is_automatic(tmp_vault):
    """review_before_save is unset; an automatic document type writes straight through
    (tmp_vault seeds automatic_saving: true)."""
    args = dict(format="md", mime_type="text/markdown", title="Automatic note",
                content="# hi", node_type="document")
    written = json_of(_call("save_asset", args))
    assert written.get("uid"), written


def test_save_asset_refuses_a_subtypeless_document_from_text_when_note_is_ask_first(tmp_vault):
    """A document with no subtype is stored as a note, so the note subtype's per-subtype
    rule must decide: automatic_saving: true globally, but note is ask-first, so a
    subtypeless document written from text is refused exactly as write_vault would."""
    (tmp_vault / "skills" / "behavior.yaml").write_text(
        "automatic_saving: true\n"
        "types:\n"
        "  document:\n"
        "    subtypes:\n"
        "      note:\n"
        "        automatic_saving: false\n",
        encoding="utf-8",
    )
    args = dict(format="md", mime_type="text/markdown", title="Note ask first",
                content="# hi", node_type="document")
    refused = json_of(_call("save_asset", args))
    assert not refused.get("uid")
    assert "propose_save" in json.dumps(refused)
    assert not (tmp_vault / "note-ask-first.md").exists()


# ---------------------------------------------------------------------------
# Gate-2 review fix: extra_fields.type must not bypass the per-type gate
# ---------------------------------------------------------------------------

def test_write_vault_refuses_a_type_inside_extra_fields_that_differs(tmp_vault):
    """extra_fields merges over the frontmatter after the gate checked the `type`
    argument, so a different type there must be refused before the gate runs."""
    out = json_of(_call("write_vault", {
        "type": "topic", "title": "Bypass", "body": "b",
        "extra_fields": {"type": "project"},
    }))
    assert not out.get("uid")
    assert "extra_fields.type" in out.get("error", "")
    assert not (tmp_vault / "bypass.md").exists()


def test_a_type_inside_extra_fields_that_matches_is_not_refused(tmp_vault):
    """A redundant-but-agreeing extra_fields.type is harmless and still saves."""
    out = json_of(_call("write_vault", {
        "type": "topic", "title": "Agreeing", "body": "b",
        "extra_fields": {"type": "topic", "status": "active"},
    }))
    assert out.get("uid"), out


def test_propose_save_reports_a_type_inside_extra_fields_that_differs(tmp_vault):
    result = api.propose_save(type="topic", title="Bypass", body="b",
                              extra_fields={"type": "project", "status": "active"})
    assert any("extra_fields.type" in e for e in result["errors"])


# ---------------------------------------------------------------------------
# the review-list card
# ---------------------------------------------------------------------------

def _seed_review_question():
    """A task with one open review question, through the real write path, so
    review_list has something to show and the fallback is never empty."""
    result = api.save(
        type="task",
        title="Send the plan",
        body="Body for Send the plan.",
        relations=[],
        extra_fields={
            "status": "todo",
            "subtype": "chore",
            "needs_user_review": [{"item": "task", "reason": "user said 'maybe'", "added": "2026-12-19"}],
        },
    )
    assert "errors" not in result, result
    return result


def test_review_list_is_a_tool_with_the_view_attached(card_on):
    tool = _tools()["review_list"]
    assert tool.meta["ui"]["resourceUri"] == REVIEW_LIST_URI
    assert tool.meta["ui/resourceUri"] == REVIEW_LIST_URI


def test_review_list_is_guarded_like_every_tool_that_touches_the_vault():
    fn = server.mcp._tool_manager.get_tool("review_list").fn
    assert getattr(fn, "__loci_guarded__", False)


def test_review_list_is_marked_read_only():
    assert _tools()["review_list"].annotations.readOnlyHint is True


def test_with_the_card_off_review_list_carries_no_view_link(card_off):
    assert _tools()["review_list"].meta is None


def test_with_the_card_off_the_review_list_view_is_not_listed_as_a_resource(card_off):
    assert REVIEW_LIST_URI not in _resources_listed()


def test_with_the_card_on_the_review_list_view_is_listed_as_a_resource(card_on):
    assert REVIEW_LIST_URI in _resources_listed()


def test_review_list_returns_plain_text_without_apps(tmp_vault):
    _seed_review_question()
    result = server.review_list(offset=0, limit=5)          # card off by default → text
    assert result.structuredContent is None
    text = result.content[0].text
    assert "open review question" in text
    assert "user said 'maybe'" in text
    assert "task" in text
    assert "Yes, keep" in text and "Edit" in text and "Delete" in text


def test_review_list_text_fallback_is_never_empty(tmp_vault):
    """An empty vault is not an error: the model gets a readable answer either way."""
    assert server.review_list(offset=0, limit=5).content[0].text == "No open review questions."


def test_review_list_returns_the_card_when_apps_are_supported(tmp_vault, monkeypatch):
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: True)
    _seed_review_question()
    result = server.review_list(offset=0, limit=5)
    assert result.structuredContent["review"] == "shown"
    assert result.structuredContent["total"] == 1
    assert result.structuredContent["entries"][0]["kind"] == "task"
    assert result.meta == {"loci/language": "en"}


def test_the_review_list_card_is_offered_only_to_a_client_that_declared_it(tmp_vault, card_on):
    tools, out = _handshake(APPS)
    meta = next(t for t in tools if t.name == "review_list").meta
    assert meta["ui"]["resourceUri"] == REVIEW_LIST_URI
    assert out["review"] == "shown"
    # A client that declares no extension gets the text list, not a card.
    text = _call("review_list", {}).content[0].text
    assert "open review question" in text or "No open review questions" in text


def test_the_review_list_view_is_served_as_an_mcp_app_resource(card_on):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return await client.read_resource(REVIEW_LIST_URI)
    content = _run_async(run()).contents[0]
    assert content.mimeType == UI_MIME == "text/html;profile=mcp-app"
    assert content.text == review_list_html()
    assert "<!doctype html>" in content.text.lower()


def test_the_review_list_view_ships_inside_the_package():
    from pathlib import Path
    import loci
    assert Path(loci.__file__).parent in Path(__import__("loci.mcp_apps", fromlist=["x"]).__file__).parents
    assert len(review_list_html()) > 2000


def test_the_review_list_view_makes_no_network_requests():
    html = review_list_html()
    for needle in ("http://", "https://", "fetch(", "XMLHttpRequest", "WebSocket", "<script src", "@import"):
        assert needle not in html, needle


def test_the_review_list_view_has_answer_buttons_and_a_freeform_box():
    html = review_list_html()
    for testid in ("rl-card", "rl-entry", "rl-question", "rl-kind", "rl-answer",
                   "rl-freeform-input", "rl-freeform-submit", "rl-target", "rl-notes",
                   "rl-candidate-box", "rl-candidates", "rl-candidate", "rl-no-candidates",
                   "rl-someone-else"):
        assert testid in html, testid


def test_the_review_list_view_speaks_english_and_russian():
    html = review_list_html()
    for needle in ("Review", "Send", "No open review questions"):
        assert needle in html, needle
    for needle in ("Проверка", "Отправить", "открытых вопросов"):
        assert needle in html, needle


def test_the_review_list_view_translates_answer_labels_and_kinds():
    """The card shows the same RU answer-label translations as the web app
    (app/src/lib/i18n.js), keeping the English label as the value it sends."""
    html = review_list_html()
    for en, ru in (
        ("Yes", "Да"),
        ("Remove the link", "Убрать связь"),
        ("Keep both", "Оставить оба"),
        ("Merge", "Объединить"),
        ("Yes, keep", "Да, оставить"),
        ("Edit", "Изменить"),
        ("Delete", "Удалить"),
        ("Someone else", "Кто-то ещё"),
        ("Yes, it is this type", "Да, это этот тип"),
        ("Change type", "Сменить тип"),
        ("Another <type>", "Другой <type>"),
        ("relation", "связь"),
        ("duplicate", "дубликат"),
        ("task", "задача"),
        ("node", "заметка"),
    ):
        assert en in html, en
        assert ru in html, ru
    # Exact table entries: the archive answer labels and kind must be their own
    # map entries, not merely substrings (since "Архивировать" already appears
    # in the question and "Оставить" in "Оставить оба").
    for snippet in (
        '"Archive": "Архивировать"',
        '"Keep": "Оставить"',
        'archive: "архив"',
    ):
        assert snippet in html, snippet


def test_the_review_list_view_translates_the_questions():
    """The card shows the question each kind asks, English and Russian, exactly
    as the web app (app/src/lib/i18n.js) and the plain-text fallback do."""
    html = review_list_html()
    for en, ru in (
        ("What does it belong to?", "К чему это относится?"),
        ("Do I already have it?", "Это у меня уже есть?"),
        ("Do you want this task or project?", "Хотите эту задачу или проект?"),
        ("Do you want to keep this note?", "Хотите оставить эту заметку?"),
    ):
        assert en in html, en
        assert ru in html, ru
    assert '"Archive this completed item?": "Архивировать завершённый элемент?"' in html


def test_the_review_list_view_fills_the_answer_type_from_the_subtype():
    """"Another <type>" prefers the target's subtype over its type, so a person
    target shows "Another person", not "Another entity"."""
    html = review_list_html()
    assert "entry.target.subtype" in html
    assert "entry.target.type" in html


def test_the_review_list_view_offers_keep_both_and_merge_for_duplicates():
    """A duplicate question offers "Keep both" and "Merge" (English labels, sent
    to the API) — "Update the existing note" is gone entirely."""
    html = review_list_html()
    assert "Keep both" in html
    assert "Merge" in html
    assert "Объединить" in html
    assert "Update the existing note" not in html
    assert "HIDDEN_ANSWERS" not in html


def test_the_review_list_view_sends_the_exact_reason_and_every_note_uid():
    """The answer message must carry the reason exactly as stored (the server
    matches on it) and every note uid — no 300-char clip, no 30-note truncation.
    The free-form `extra` is likewise sent exactly, not clipped at 400 chars."""
    html = review_list_html()
    assert "exact(entry.reason)" in html
    assert "line(entry.reason, 300)" not in html
    assert "exact(extra)" in html
    assert "line(extra, 400)" not in html
    assert "some(entry.notes" not in html


def test_the_review_list_view_applies_simple_answers_and_copies_edits():
    """A simple answer goes through apply_review_answer directly — not a message
    to the model, which a Desktop host ignores — and an edit answer is copied to
    the clipboard for the assistant to apply."""
    html = review_list_html()
    assert 'callTool("apply_review_answer"' in html
    assert "user_confirmed: true" in html
    assert "copyToClipboard" in html
    assert "Resolved" in html and "Применено" in html
    assert "Copied — paste it in the chat and press Enter." in html
    assert "Скопировано — вставьте это в чат и нажмите Enter." in html
    assert "Could not copy the text." in html
    assert "ui/message" not in html
    assert "ui/update-model-context" not in html
    assert "tellAssistant" not in html
    # The free-form answers still build the assistant's message for the copy path.
    assert "answerMessage" in html
    assert "exact(entry.reason)" in html


# ---------------------------------------------------------------------------
# the setup and settings cards
# ---------------------------------------------------------------------------

def test_setup_status_is_a_tool_with_the_setup_view_attached(card_on):
    tool = _tools()["setup_status"]
    assert tool.meta["ui"]["resourceUri"] == SETUP_URI
    assert tool.meta["ui/resourceUri"] == SETUP_URI


def test_settings_is_a_tool_with_the_settings_view_attached(card_on):
    tool = _tools()["settings"]
    assert tool.meta["ui"]["resourceUri"] == SETTINGS_URI
    assert tool.meta["ui/resourceUri"] == SETTINGS_URI


def test_setup_status_and_settings_are_marked_read_only():
    assert _tools()["setup_status"].annotations.readOnlyHint is True
    assert _tools()["settings"].annotations.readOnlyHint is True


def test_inspect_vault_is_marked_read_only():
    assert _tools()["inspect_vault"].annotations.readOnlyHint is True


def test_inspect_vault_reports_what_a_folder_is(tmp_path):
    result = server.inspect_vault(str(tmp_path))
    assert result == {"exists": True, "had_vault": False, "empty": True}


def test_inspect_vault_returns_an_error_for_a_blank_or_relative_path():
    assert "error" in server.inspect_vault("")
    assert "error" in server.inspect_vault("relative/vault")


def test_with_the_card_off_setup_status_and_settings_carry_no_view_link(card_off):
    assert _tools()["setup_status"].meta is None
    assert _tools()["settings"].meta is None


def test_with_the_card_off_the_setup_and_settings_views_are_not_listed(card_off):
    assert SETUP_URI not in _resources_listed()
    assert SETTINGS_URI not in _resources_listed()


def test_with_the_card_on_the_setup_and_settings_views_are_listed(card_on):
    assert SETUP_URI in _resources_listed()
    assert SETTINGS_URI in _resources_listed()


def test_setup_status_returns_the_card_when_apps_are_supported(tmp_vault, monkeypatch):
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: True)
    result = server.setup_status()
    assert result.structuredContent["setup"] == "shown"
    assert result.structuredContent["items"]
    assert result.structuredContent["types"]
    assert result.meta == {"loci/language": "en"}


def test_setup_status_returns_the_dict_without_apps(tmp_vault):
    """The text fallback stays the plain dict setup_status always returned."""
    result = server.setup_status()          # card off by default → dict
    assert isinstance(result, dict)
    assert "items" in result and "types" in result
    assert "setup" not in result


def test_settings_returns_the_card_when_apps_are_supported(tmp_vault, monkeypatch):
    monkeypatch.setattr(server, "_client_supports_apps", lambda ctx: True)
    result = server.settings()
    assert result.structuredContent["settings"] == "shown"
    assert result.structuredContent["automatic_saving"] is True
    assert result.structuredContent["types"]
    assert result.meta == {"loci/language": "en"}


def test_settings_returns_text_without_apps(tmp_vault):
    result = server.settings()              # card off by default → text
    assert result.structuredContent is None
    text = result.content[0].text
    assert "Automatic saving is on" in text
    assert "Ask-first types: project" in text


def test_the_setup_view_is_served_as_an_mcp_app_resource(card_on):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return await client.read_resource(SETUP_URI)
    content = _run_async(run()).contents[0]
    assert content.mimeType == UI_MIME == "text/html;profile=mcp-app"
    assert content.text == setup_html()
    assert "<!doctype html>" in content.text.lower()


def test_the_settings_view_is_served_as_an_mcp_app_resource(card_on):
    from mcp.shared.memory import create_connected_server_and_client_session as connect

    async def run():
        async with connect(server.mcp._mcp_server) as client:
            return await client.read_resource(SETTINGS_URI)
    content = _run_async(run()).contents[0]
    assert content.mimeType == UI_MIME == "text/html;profile=mcp-app"
    assert content.text == settings_html()
    assert "<!doctype html>" in content.text.lower()


def test_the_setup_and_settings_views_ship_inside_the_package():
    from pathlib import Path
    import loci
    assert Path(loci.__file__).parent in Path(__import__("loci.mcp_apps", fromlist=["x"]).__file__).parents
    assert len(setup_html()) > 2000
    assert len(settings_html()) > 2000


def test_the_setup_and_settings_views_make_no_network_requests():
    for html in (setup_html(), settings_html()):
        for needle in ("http://", "https://", "fetch(", "XMLHttpRequest", "WebSocket", "<script src", "@import"):
            assert needle not in html, needle


def test_the_setup_view_speaks_english_and_russian():
    html = setup_html()
    for needle in ("Setup", "Re-run", "Vault location", "Automatic saving", "done", "to do"):
        assert needle in html, needle
    for needle in ("Настройка", "Обновить", "Расположение хранилища", "Автосохранение", "готово", "сделать"):
        assert needle in html, needle


def test_the_settings_view_speaks_english_and_russian():
    html = settings_html()
    for needle in ("Settings", "Save", "Automatic saving", "Ask before saving these types", "Save policy"):
        assert needle in html, needle
    for needle in ("Настройки", "Сохранить", "Автосохранение", "Спрашивать перед сохранением этих типов", "Политика сохранения"):
        assert needle in html, needle


def test_the_setup_view_has_the_checklist_testids():
    html = setup_html()
    for testid in ("sp-card", "sp-title", "sp-item", "sp-item-mark", "sp-item-label",
                   "sp-item-state", "sp-item-detail", "sp-rerun",
                   "sp-item-remove", "sp-vault-change", "sp-vault-input", "sp-vault-note",
                   "sp-vault-kind", "sp-vault-confirm", "sp-vault-confirm-yes",
                   "sp-vault-confirm-no", "sp-vault-error", "sp-copy-text", "sp-copy-done",
                   "sp-copy-error", "sp-setup", "sp-result"):
        assert testid in html, testid
    assert "sp-test" not in html
    assert "sp-sent" not in html


def test_the_setup_card_stages_a_message_instead_of_calling_tools():
    """The setup card's "Set up" no longer calls set_vault_root/update_behavior
    itself; it copies a ready-to-send message for the user to paste in the chat."""
    html = setup_html()
    assert "Proceed with the setup." in html
    assert 'read_meta(file="agent-instructions")' in html
    assert 'callTool("set_vault_root"' not in html
    assert 'callTool("update_behavior"' not in html
    assert "user_confirmed: true" not in html
    assert "ui/message" not in html
    assert "ui/update-model-context" not in html
    assert "Remaining steps happen in the chat:" not in html


def test_the_setup_view_calls_inspect_vault_and_gates_on_confirmation():
    """The card debounce-inspects the typed path through the read-only inspect_vault
    tool and refuses to set a non-vault, non-empty folder until it is confirmed."""
    html = setup_html()
    assert '"inspect_vault"' in html
    assert "confirmNeeded" in html


def test_the_setup_card_skips_the_vault_step_when_vault_is_removed():
    """A removed vault item must not be set: the vault step is gated on the removed flag."""
    html = setup_html()
    assert '!S.removed.has("vault")' in html


def test_the_settings_view_has_the_toggle_and_checkbox_testids():
    html = settings_html()
    for testid in ("st-card", "st-title", "st-policy", "st-automatic-toggle",
                   "st-ask-first", "st-ask-first-option", "st-save", "st-sent",
                   "st-review-forced", "st-dropped"):
        assert testid in html, testid
    # The save path calls update_behavior directly through the host — the card no
    # longer messages the model to apply the change.
    assert "update_behavior" in html
    assert "user_confirmed: true" in html
    assert "ui/message" not in html
    assert "ui/update-model-context" not in html


def test_the_settings_view_sends_only_the_fields_the_user_edited():
    """The card must not re-send a stale full policy: automatic_saving is taken from
    the fresh read when the user did not edit it, and ask_first is included only when
    the user changed that control."""
    html = settings_html()
    assert "automaticEdited" in html
    assert "askFirstEdited" in html


def test_the_settings_view_merges_deltas_over_a_fresh_read():
    """The card re-reads setup_status on save and applies only the user's deltas over
    the fresh policy, so an unedited field keeps a concurrent change on disk."""
    html = settings_html()
    assert "automaticBase" in html
    assert "askFirstBase" in html
    assert "No changes to save." in html
    assert "setup_status" in html


def test_the_settings_view_advances_the_base_when_update_behavior_succeeds():
    """The card writes the policy itself, so a successful update_behavior folds the
    values into the base and clears the edited flags; a failed call keeps the base and
    flags so the next save re-sends the pending delta."""
    html = settings_html()
    assert 'callTool("update_behavior"' in html
    assert "S.automaticBase = S.automatic" in html
    assert "S.automaticEdited = false" in html


def test_the_settings_view_drops_unknown_ask_first_types_on_save():
    """The card filters the saved ask-first list to known types, and renders a
    removed type unchecked and disabled, so update_behavior never receives an unknown
    name (which would raise and write nothing) — matching the Settings page."""
    html = settings_html()
    assert ".filter((name) => known.has(name))" in html
    assert "option(name, false, true)" in html
