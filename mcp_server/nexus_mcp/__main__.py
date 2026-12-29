"""Run the NEXUS MCP server.

    python -m nexus_mcp                          # stdio (Claude Desktop, Claude Code)
    python -m nexus_mcp --http --port 8765       # Streamable HTTP on 127.0.0.1:8765/mcp
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .client import Settings
from .server import create_server


def main() -> None:
    p = argparse.ArgumentParser(prog="nexus_mcp", description="NEXUS AI MCP server")
    p.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    p.add_argument("--host", default="127.0.0.1", help="HTTP bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8765, help="HTTP port (default 8765)")
    args = p.parse_args()

    # stdout carries the MCP protocol over stdio, so logs must go to stderr.
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # MCP clients start the server from their own working folder, so load the
    # .env that sits next to this package rather than one in the current folder.
    # Variables already set in the environment (e.g. a client's "env" block) win.
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    except ImportError:
        pass

    settings = Settings.from_env()
    logging.getLogger("nexus_mcp").info(
        "NEXUS MCP server -> %s (writes %s)", settings.base_url, "ON" if settings.allow_writes else "off")
    server = create_server(settings=settings)
    if args.http:
        server.run("streamable-http", host=args.host, port=args.port)
    else:
        server.run()


if __name__ == "__main__":
    main()
