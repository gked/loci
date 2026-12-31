"""
src/loci/cli.py
The `loci` console script's entry point.

Kept lightweight on purpose. The session-end hook gives `loci` 1.5 seconds, and
the old entry point (`loci.http_server:main`) imported FastAPI and uvicorn on
every invocation, whatever the subcommand. This module dispatches every
subcommand without that cost and imports `http_server` only for the default
`serve` command — the one that actually needs a web server.
"""

from __future__ import annotations

import sys

from loci.console import use_utf8_output

# Must stay in step with `SUBCOMMANDS` in http_server.py, which still recognises
# the same words when it is invoked directly (python -m loci.http_server, tests).
SUBCOMMANDS = frozenset({"skills", "register", "setup", "telemetry", "hook"})


def split_command(argv: list[str]) -> tuple[str | None, list[str]]:
    """Peel a subcommand off the front of argv, leaving the rest untouched."""
    if argv and argv[0] in SUBCOMMANDS:
        return argv[0], argv[1:]
    return None, argv


def main() -> None:  # pragma: no cover
    """
    Entry point for the `loci` console script.

    Dispatches subcommands without importing FastAPI/uvicorn (the session-end hook
    has 1.5 seconds); only the default `serve` path imports http_server. The serve
    path delegates to http_server.main, which re-reads sys.argv and finds no
    subcommand, then parses the server flags.
    """
    use_utf8_output()
    command, rest = split_command(sys.argv[1:])

    # So an automatic update never replaces Loci under a running command. Kept
    # light: the hook has 1.5 seconds.
    from loci.tools.update_lock import mark_running

    mark_running()

    if command == "hook":
        from loci.tools import session_queue

        raise SystemExit(session_queue.run_hook(rest))

    if command == "skills":
        from loci import skills_install

        raise SystemExit(skills_install.run(rest))

    if command == "setup":
        from loci import quick_setup

        raise SystemExit(quick_setup.run(rest))

    if command == "telemetry":
        from loci import telemetry

        raise SystemExit(telemetry.run(rest))

    if command == "register":
        from loci import clients

        raise SystemExit(clients.run_register(rest))

    # Serve — the only path that needs the web server.
    from loci.http_server import main as serve_main

    serve_main()


if __name__ == "__main__":  # pragma: no cover
    main()
