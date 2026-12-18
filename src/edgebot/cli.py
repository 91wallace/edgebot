"""Unified CLI entrypoint for EdgeBot."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from edgebot import __version__


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="edgebot",
        description="EdgeBot — painel web local, servidor MCP e ponte da extensão Chrome.",
    )
    parser.add_argument("--version", action="version", version=f"edgebot {__version__}")
    parser.add_argument(
        "command",
        nargs="?",
        choices=("web", "mcp", "bridge"),
        help="Subcomando a executar: web, mcp ou bridge",
    )
    args, rest = parser.parse_known_args(list(argv) if argv is not None else sys.argv[1:])
    if args.command is None:
        parser.print_help()
        raise SystemExit(0)

    if args.command == "web":
        from edgebot.web import main as web_main
        web_main(rest)
    elif args.command == "mcp":
        from edgebot.mcp_server import main as mcp_main
        mcp_main(rest)
    elif args.command == "bridge":
        if rest:
            parser.error(f"argumentos não reconhecidos para 'bridge': {' '.join(rest)}")
        from edgebot.extension_bridge import main as bridge_main
        bridge_main()


if __name__ == "__main__":
    main()
