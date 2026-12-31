"""Helpers for checking classic scripts through a page's real load order."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

_SCRIPT_SRC = re.compile(
    r"<script\b[^>]*?(?<![\w-])src\s*=\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)


def page_script_paths(page_html: str) -> list[str]:
    """Return local JS paths from markup, rejecting external and traversing URLs."""
    paths = []
    for source in _SCRIPT_SRC.findall(page_html):
        parsed = urlsplit(source)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
            continue
        relative = PurePosixPath(unquote(parsed.path).lstrip("/"))
        if ".." in relative.parts or relative.suffix.lower() != ".js":
            continue
        paths.append("/" + relative.as_posix())
    return paths


def page_script_source(page_html: str, load: Callable[[str], str]) -> str:
    """Load only same-origin local scripts, in the order declared by the page."""
    return "\n".join(load(path) for path in page_script_paths(page_html))


def local_page_script_source(web_root: Path, page_html: str) -> str:
    """Read a page's declared local scripts from its web asset directory."""
    return page_script_source(
        page_html,
        lambda path: (web_root / PurePosixPath(path.lstrip("/"))).read_text(encoding="utf-8"),
    )
