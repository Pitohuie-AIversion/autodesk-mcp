"""Command-line entrypoint for the Autodesk Inventor 2025 MCP Server."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from typing import Literal, cast

from inventor_mcp import __version__
from inventor_mcp.config import load_settings
from inventor_mcp.server import LogLevel, configure_stderr_logging, create_server

Transport = Literal["stdio", "streamable-http", "sse"]


def _ensure_utf8_stderr() -> None:
    """Reconfigure ``sys.stderr`` to UTF-8 on Windows without touching ``sys.stdout``."""
    reconfigure = getattr(sys.stderr, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``inventor-mcp``."""
    parser = argparse.ArgumentParser(
        prog="inventor-mcp",
        description="Autodesk Inventor 2025 Model Context Protocol (MCP) Server",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for streamable-http / sse transports (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Bind port for streamable-http / sse transports (default: 8000).",
    )
    parser.add_argument(
        "--mode",
        choices=("attach_or_launch", "isolated"),
        default=None,
        help=(
            "Override INVENTOR_MCP_MODE: 'attach_or_launch' (default) attaches to an "
            "existing GUI session or launches headless Inventor; 'isolated' launches an "
            "owned hidden Inventor instance for testing/automation."
        ),
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        default="INFO",
        help="Logging verbosity written strictly to stderr (default: INFO).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Autodesk Inventor 2025 MCP server."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.mode is not None:
        os.environ["INVENTOR_MCP_MODE"] = args.mode

    _ensure_utf8_stderr()
    log_level = cast(LogLevel, args.log_level)
    configure_stderr_logging(log_level)

    settings = load_settings()
    server = create_server(settings=settings, log_level=log_level)
    configure_stderr_logging(log_level)

    transport = cast(Transport, args.transport)
    try:
        if transport == "stdio":
            server.run(transport="stdio")
        else:
            server.run(transport=transport, host=args.host, port=args.port)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
