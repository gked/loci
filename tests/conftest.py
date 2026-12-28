"""
tests/conftest.py
Shared fixtures for the Loci test suite.
"""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

import pytest

FIXTURE_VAULT = Path(__file__).parent / "fixtures" / "vault"

# Set at conftest import — before any test module is imported, and so before
# loci/mcp_server.py runs check_meta_version() at *its* import. A fixture is too
# late for that: collection would already have read the developer's real
# ~/.config/loci/config.yml and migrated a project-root config.yml out from
# under them. Subprocesses the e2e suite spawns inherit this too.
#
# test_vault_init.py guards this line: it captures LOCI_CONFIG at *its* import,
# which happens after this and before the isolated_config fixture below, so
# deleting the assignment fails the suite rather than silently migrating.
#
# The folder holding it is removed when pytest exits: mkdtemp never cleans up, and
# every run left one behind. The e2e servers that inherit the variable are stopped
# before the session ends.
# Cost of the fallback: ignore_errors=True means a file still held open at exit
# (expected on Windows, if an e2e server has not quite stopped; not tested there)
# is skipped silently and the folder stays. A kill (SIGTERM/SIGKILL) skips atexit
# too. Leftovers are near-empty folders, harmless to delete by hand.
_CONFIG_DIR = Path(tempfile.mkdtemp(prefix="loci-test-config-"))
os.environ["LOCI_CONFIG"] = str(_CONFIG_DIR / "config.yml")
atexit.register(shutil.rmtree, _CONFIG_DIR, ignore_errors=True)
# The review card is decided once, when loci.mcp_server is imported. A developer's own
# LOCI_REVIEW_CARD must not decide it for the suite: tests that need the card turn it on.
os.environ.pop("LOCI_REVIEW_CARD", None)

from loci.tools import nx_graph as _nx_graph  # noqa: E402  (must follow the LOCI_CONFIG assignment above)
from loci.tools.type_registry import reset_registry as _reset_type_registry  # noqa: E402
from loci.tools.relation_registry import reset_relation_registry as _reset_relation_registry  # noqa: E402
from loci.tools.scheme_registry import reset_scheme_registry as _reset_scheme_registry  # noqa: E402
from loci.tools.vault_init import reset_ready_state as _reset_ready_state  # noqa: E402


@pytest.fixture(autouse=True)
def vault_git_off(monkeypatch):
    """Vault history scans the vault and writes a commit on every write. Off by
    default so the rest of the suite stays fast; test_vault_history.py turns it
    back on."""
    monkeypatch.setenv("LOCI_VAULT_HISTORY", "0")


@pytest.fixture(autouse=True)
def review_before_save_off(monkeypatch):
    """The global force (`review_before_save`) stays unset for the rest of the suite: it
    tests what write_vault does, not that gate. Automatic saving is what lets a write
    through now (see the behavior.yaml seeded by tmp_vault below); test_review_gate.py and
    the review-card tests turn the global force on to require a token."""
    from loci import review_gate

    monkeypatch.setenv(review_gate.ENV_VAR, "0")
    monkeypatch.delenv(review_gate.CARD_ENV_VAR, raising=False)   # the developer's own setting must not leak in
    review_gate.reset()
    yield
    review_gate.reset()


@pytest.fixture(autouse=True)
def isolated_config(tmp_path_factory, monkeypatch):
    """
    Give each test its own throwaway config file.

    The module-level LOCI_CONFIG above already keeps the suite off the real one;
    this narrows it further so a test that writes config (the API token, a
    save_config call) cannot be seen by the next one. Setting LOCI_CONFIG also
    suppresses migrate_legacy_config(), which is what keeps the developer's
    project-root config.yml untouched.

    Tests that exercise resolution or migration override LOCI_CONFIG themselves.
    """
    config = tmp_path_factory.mktemp("loci-config") / "config.yml"
    monkeypatch.setenv("LOCI_CONFIG", str(config))
    yield config


@pytest.fixture(autouse=True)
def notice_already_shown(isolated_config):
    """
    Mark the one-time automatic-saving notice "shown" for the client names the
    suite resolves to, so a test of write_vault observes a write rather than the
    notice. Direct calls to the tool resolve to "unknown" (no MCP context), and
    the in-memory MCP loop resolves to "mcp" (the library's default client info);
    the notice itself is exercised by tests/test_automatic_save_notice.py, which
    clears the state or uses a fresh app name.
    """
    from loci import api as vault
    from loci.tools import notice_state

    version = vault.app_version()
    for app in ("unknown", "mcp"):
        notice_state.mark_shown(app, version)


@pytest.fixture(autouse=True)
def no_inherited_git_env(monkeypatch):
    """
    Keep every git a test runs inside the test's own directory.

    git exports GIT_DIR to a hook fired from a linked worktree, and the
    pre-push hook runs this suite. A test that shells out to git — to build a
    throwaway repo in tmp_path, or through release_notes — inherits it, and
    every one of its commands then acts on the real repository: that once
    marked the checkout bare and committed fixture files onto the branch
    being pushed. Dropping the whole GIT_* family here means no test has to
    remember to.
    """
    for name in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def no_web_app(monkeypatch):
    """A `loci` server the developer has running must not show up in results.
    test_web_link.py puts the real probe back."""
    from loci import web_link

    monkeypatch.setattr(web_link, "_ui_info", lambda port: {})


@pytest.fixture
def tmp_vault(tmp_path):
    """
    Copy the static fixture vault to a fresh temp directory.
    Sets LOCI_VAULT_ROOT so api.py and nx_graph pick up the right root.
    Resets the graph singleton before and after so each test gets a clean build.

    Readiness is reset alongside them: ensure_ready() caches the root it last
    verified, and every test here gets a different one, so a stale cache would
    let one test's vault vouch for the next test's.
    """
    vault_path = tmp_path / "vault"
    shutil.copytree(FIXTURE_VAULT, vault_path)
    # The suite writes notes through write_vault and expects them to land; it does not test
    # the review gate (those tests turn the global force on). Make saving automatic in this
    # vault so a write is not refused for want of a token. Tests of behavior_rules and of the
    # gate itself build their own vaults rather than relying on this.
    (vault_path / "skills").mkdir(exist_ok=True)
    (vault_path / "skills" / "behavior.yaml").write_text("automatic_saving: true\n", encoding="utf-8")
    os.environ["LOCI_VAULT_ROOT"] = str(vault_path)

    _nx_graph._graph = None   # force rebuild from the temp vault
    _nx_graph._built_at = 0.0
    _reset_type_registry()
    _reset_relation_registry()
    _reset_scheme_registry()
    _reset_ready_state()

    yield vault_path

    del os.environ["LOCI_VAULT_ROOT"]
    _nx_graph._graph = None
    _nx_graph._built_at = 0.0
    _reset_type_registry()
    _reset_relation_registry()
    _reset_scheme_registry()
    _reset_ready_state()


@pytest.fixture
def loci_api(tmp_vault):
    """
    Return a thin wrapper object with MCP-compatible method signatures,
    backed by nx_graph functions acting on the tmp_vault.
    """
    _nx_graph.get(tmp_vault)  # eagerly build the graph from the temp vault

    class _API:
        @staticmethod
        def find_nodes(
            type=None,
            tag=None,
            status=None,
            due_before=None,
            due_after=None,
            created_after=None,
            updated_after=None,
            related_to=None,
            language=None,
        ):
            return _nx_graph.find(
                node_type=type,
                tag=tag,
                status=status,
                due_before=due_before,
                due_after=due_after,
                created_after=created_after,
                updated_after=updated_after,
                related_to=related_to,
                language=language,
            )

        @staticmethod
        def query_related(uid, depth=2):
            return _nx_graph.related(uid, depth)

        @staticmethod
        def query_path(uid_from, uid_to):
            return _nx_graph.path(uid_from, uid_to)

        @staticmethod
        def search_vault(query):
            return _nx_graph.search(query)

    return _API()
