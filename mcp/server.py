"""Entry point for the Mozaik MCP server and its internal UIA worker."""

from __future__ import annotations

import sys


def _arg_value(argv: list[str], flag: str) -> str | None:
    try:
        idx = argv.index(flag)
        return argv[idx + 1] if idx + 1 < len(argv) else None
    except ValueError:
        return None


if "--worker" in sys.argv:
    from mozaik_app import worker

    sys.exit(worker.main(_arg_value(sys.argv, "--desktop-name")))

from mozaik_app.server_impl import main

if __name__ == "__main__":
    main()
