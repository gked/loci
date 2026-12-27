"""
tests/test_automatic_save_notice.py
The one-time automatic-saving notice returned by `write_vault`.

Automatic saving has just turned on, so the first automatic save from each app
must explain the change instead of writing. `write_vault` returns
`{"notice": <text>, "shown": false}` and writes nothing; the agent shows the
notice and calls again, and the second call writes. The "shown" memory lives in
`src/loci/tools/notice_state.py`, keyed by app then version.

conftest.py marks the notice "shown" for the client names the rest of the suite
resolves to (`unknown` for direct calls, `mcp` for the in-memory loop), so those
tests keep observing a write. The tests here clear that state or use a fresh app
name, so the notice fires.
"""

import json
from types import SimpleNamespace

import pytest

from loci import api as vault
from loci import mcp_server as server
from loci import review_gate
from loci.mcp_server import save_asset, write_vault
from loci.tools import notice_state

AUTOMATIC = dict(
    type="document",
    title="Automatic notice note",
    body="Body.",
    extra_fields={"subtype": "note", "status": "evergreen"},
)


def _ctx(client_name):
    """A request context whose client reports `client_name`, the way FastMCP hands one to a tool."""
    client_info = SimpleNamespace(name=client_name, title=None)
    return SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
        capabilities=SimpleNamespace(model_extra={}), clientInfo=client_info)))


def _clear_state():
    path = notice_state.state_path()
    if path.exists():
        path.unlink()


# ---------------------------------------------------------------------------
# the gate in write_vault
# ---------------------------------------------------------------------------

def test_the_first_automatic_save_returns_a_notice_and_writes_nothing_then_the_second_writes(tmp_vault):
    ctx = _ctx("noticeapp")

    first = write_vault(**AUTOMATIC, ctx=ctx)

    assert first == {"notice": server._AUTOMATIC_SAVING_NOTICE, "shown": False}
    assert server.search_vault("Automatic notice note") == []      # nothing was written
    assert notice_state.is_shown("noticeapp", vault.app_version()) is True

    second = write_vault(**AUTOMATIC, ctx=ctx)
    assert second.get("uid")
    assert [n["title"] for n in server.search_vault("Automatic notice note")] == ["Automatic notice note"]


def test_the_first_automatic_document_from_text_save_asset_returns_the_notice_then_the_second_writes(tmp_vault):
    """save_asset writes a text document as a note, so an automatic document type must
    get the same one-time notice write_vault's automatic saves do: the first call
    shows the notice and writes nothing, the second writes."""
    ctx = _ctx("assetapp")
    args = dict(format="md", mime_type="text/markdown", title="Automatic asset note",
                content="# hi", node_type="document")

    first = save_asset(**args, ctx=ctx)

    assert first == {"notice": server._AUTOMATIC_SAVING_NOTICE, "shown": False}
    assert server.search_vault("Automatic asset note") == []      # nothing was written
    assert notice_state.is_shown("assetapp", vault.app_version()) is True

    second = save_asset(**args, ctx=ctx)
    assert second.get("uid")
    assert [n["title"] for n in server.search_vault("Automatic asset note")] == ["Automatic asset note"]


def test_an_ask_first_type_still_raises_review_and_does_not_trigger_the_notice(tmp_vault):
    # project is ask-first in the packaged behavior.yaml even with automatic_saving on.
    with pytest.raises(review_gate.ReviewRequired, match="propose_save"):
        write_vault(type="project", title="Project note", body="Body.", ctx=_ctx("noticeapp"))
    assert notice_state.is_shown("noticeapp", vault.app_version()) is False


def test_a_save_with_a_review_token_does_not_trigger_the_notice(tmp_vault, monkeypatch):
    monkeypatch.setenv(review_gate.ENV_VAR, "1")     # the token is genuinely required
    token = review_gate.issue(review_gate.CHAT, AUTOMATIC)
    result = write_vault(**AUTOMATIC, review_token=token, ctx=_ctx("noticeapp"))
    assert result.get("uid")
    assert "notice" not in result
    assert notice_state.is_shown("noticeapp", vault.app_version()) is False


def test_an_ask_first_type_with_a_node_review_item_writes_without_the_notice(tmp_vault):
    """A note that is its own review (`node` item) is let through by the gate but is
    still an ask-first type, so the notice must not fire for it."""
    result = write_vault(
        type="project",
        title="Project with node review",
        body="Body.",
        extra_fields={"status": "active", "needs_user_review": [{"item": "node"}]},
        ctx=_ctx("noticeapp"),
    )
    assert result.get("uid")
    assert "notice" not in result
    assert notice_state.is_shown("noticeapp", vault.app_version()) is False


def test_a_batch_save_does_not_trigger_the_notice(tmp_vault):
    """A batch (an approved inbox plan or directory import) is an explicit approval
    of many writes; its first automatic save must not be answered with the notice."""
    review_gate.begin_batch()
    result = write_vault(**AUTOMATIC, ctx=_ctx("batchapp"))
    assert result.get("uid")
    assert "notice" not in result
    assert notice_state.is_shown("batchapp", vault.app_version()) is False


def test_the_notice_is_per_app(tmp_vault):
    assert write_vault(**AUTOMATIC, ctx=_ctx("appone"))["shown"] is False
    # Same app, same version: already shown, so it writes.
    assert write_vault(**{**AUTOMATIC, "title": "App one second note"}, ctx=_ctx("appone")).get("uid")
    # A different app still gets the notice.
    assert write_vault(**{**AUTOMATIC, "title": "App two note"}, ctx=_ctx("apptwo"))["shown"] is False


def test_the_notice_is_per_version(tmp_vault, monkeypatch):
    ctx = _ctx("versionedapp")
    monkeypatch.setattr(server.vault, "app_version", lambda: "1.0.0")
    assert write_vault(**AUTOMATIC, ctx=ctx)["shown"] is False

    # Same app, new version: shown again.
    monkeypatch.setattr(server.vault, "app_version", lambda: "2.0.0")
    assert write_vault(**{**AUTOMATIC, "title": "Version two note"}, ctx=ctx)["shown"] is False

    # Same app, the original version: already shown, so it writes.
    monkeypatch.setattr(server.vault, "app_version", lambda: "1.0.0")
    assert write_vault(**{**AUTOMATIC, "title": "Version one again"}, ctx=ctx).get("uid")


# ---------------------------------------------------------------------------
# notice_state: tolerance and structure
# ---------------------------------------------------------------------------

def test_a_missing_state_file_means_not_shown():
    _clear_state()
    assert notice_state.is_shown("any-app", "0.9.2") is False


def test_an_unreadable_state_file_means_not_shown():
    _clear_state()
    notice_state.state_path().parent.mkdir(parents=True, exist_ok=True)
    notice_state.state_path().write_text("{ not json", encoding="utf-8")
    assert notice_state.is_shown("any-app", "0.9.2") is False


def test_mark_shown_round_trips_to_the_documented_structure():
    _clear_state()
    notice_state.mark_shown("my-app", "1.2.3")
    assert notice_state.is_shown("my-app", "1.2.3") is True
    assert notice_state.is_shown("other-app", "1.2.3") is False
    assert notice_state.is_shown("my-app", "9.9.9") is False
    data = json.loads(notice_state.state_path().read_text(encoding="utf-8"))
    assert data == {"my-app": {"1.2.3": True}}
