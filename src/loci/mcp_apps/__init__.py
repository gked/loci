"""
MCP Apps views: interactive HTML that a host renders under a tool call.

A view is one self-contained HTML file served as a `ui://` resource. It must
live inside this package — only `src/loci/` reaches the wheel — and it must
make no network request: the host's default CSP is `connect-src 'none'`, so a
view that fetches anything is broken in Claude Desktop however it looks in a
browser. Everything the view needs arrives through the host (tool results,
`tools/call`), which is also what keeps it working with the separate MCP
process rather than the web server.

The review card is experimental and off by default (`review_card` in config.yml, read
by `review_gate.card_allowed`). Off, `propose_save` carries no view link and every client
confirms in chat. The same setting covers the other cards, the View card included.
"""
from pathlib import Path

NODE_VIEW_URI = "ui://loci/node-view.html"
REVIEW_LIST_URI = "ui://loci/review-list.html"
SETUP_URI = "ui://loci/setup.html"
SETTINGS_URI = "ui://loci/settings.html"
SHOW_NOTE_URI = "ui://loci/show-note.html"
UI_MIME = "text/html;profile=mcp-app"
UI_EXTENSION = "io.modelcontextprotocol/ui"

_NODE_VIEW = Path(__file__).with_name("node_view.html")
_REVIEW_LIST = Path(__file__).with_name("review_list.html")
_SETUP = Path(__file__).with_name("setup.html")
_SETTINGS = Path(__file__).with_name("settings.html")


def node_view_html() -> str:
    """The node view, read on every call, so an edit shows without restarting the server."""
    return _NODE_VIEW.read_text(encoding="utf-8")


def review_list_html() -> str:
    """The review-list card, read on every call, so an edit shows without restarting the server."""
    return _REVIEW_LIST.read_text(encoding="utf-8")


def setup_html() -> str:
    """The setup card, read on every call, so an edit shows without restarting the server."""
    return _SETUP.read_text(encoding="utf-8")


def show_note_html() -> str:
    """The one-line View card, read on every call, so an edit shows without restarting the server.

    It renders Markdown with the node view's renderer, spliced in here so the two
    cards cannot drift apart.
    """
    node_view = node_view_html()
    start, end = node_view.index("// <markdown>"), node_view.index("// </markdown>")
    page = Path(__file__).with_name("show_note.html").read_text(encoding="utf-8")
    return page.replace("// <markdown/>", node_view[start:end])


def settings_html() -> str:
    """The settings card, read on every call, so an edit shows without restarting the server."""
    return _SETTINGS.read_text(encoding="utf-8")
