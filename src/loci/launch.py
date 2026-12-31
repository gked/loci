"""
The console scripts. Each takes the install lock before importing the rest of
Loci, so a process never starts on a half-replaced install.
"""

import sys

from loci.tools import update_lock


def cli() -> None:  # pragma: no cover
    # The session-end hook has 1.5 seconds in all.
    update_lock.mark_running(0.8 if sys.argv[1:2] == ["hook"] else update_lock.WAIT_SECONDS)
    from loci.cli import main

    main()


def mcp() -> None:  # pragma: no cover
    update_lock.mark_running()
    from loci.mcp_server import main

    main()
