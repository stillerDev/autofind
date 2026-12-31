"""Lightweight dispatch for the frequently used local HTTP server."""

from __future__ import annotations

import sys
from pathlib import Path

from .cli import parse_serve_arguments


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _serve_parser():
    from .cli import _serve_argument_parser

    return _serve_argument_parser()


def _parse_serve_args(argv: list[str]) -> tuple[Path | None, str, int, bool]:
    args = parse_serve_arguments(argv)
    return (
        getattr(args, "db", None),
        getattr(args, "vector_backend", "pack"),
        args.port,
        args.no_browser,
    )


def _serve(argv: list[str]) -> int:
    db_override, vector_backend, port, no_browser = _parse_serve_args(argv)

    from .config import IndexConfig

    config = IndexConfig()
    config.vector_backend = vector_backend
    db_path = db_override or config.db_path

    from .api import serve

    serve(db_path, config, port=port, open_browser=not no_browser)
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "serve":
        _force_utf8()
        return _serve(arguments[1:])
    from .cli import main as cli_main

    return cli_main(arguments)


if __name__ == "__main__":
    raise SystemExit(main())
