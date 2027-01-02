"""MCP server: let an AI agent search this machine's index.

Speaks JSON-RPC 2.0 over stdio, one JSON object per line, which is what Claude
Desktop, Cursor and the rest of the MCP clients expect from a stdio server.
Read-only by design: every tool here only reads the index, and `open`/`reveal`
are deliberately absent — an agent may look, not act.

The shape of the surface is borrowed from kensaku (MIT): a search with a cursor,
a bounded snippet reader, index state, and a regex escape hatch. Snippets are
size-budgeted so a tool call can never flood a model's context.
"""

from __future__ import annotations

import difflib
import heapq
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote

from . import vault as vault_mod
from .__version__ import __version__
from .config import IndexConfig, read_index_rules
from .embed import get_embedder
from .personal import expand_aliases
from .query import understand
from .search import search_page
from .search_output import format_file_date
from .store import Store

PROTOCOL_VERSION = "2024-11-05"
# Clients on a newer revision are answered in their own version when it is
# listed here; anything else falls back to PROTOCOL_VERSION.
SUPPORTED_PROTOCOL_VERSIONS = frozenset({PROTOCOL_VERSION, "2025-03-26", "2025-06-18"})
SERVER_NAME = "autofind"
# Five good hits beat ten mediocre ones, and the cursor costs 40 ms. The
# default page is also the single biggest lever on what a call costs.
DEFAULT_PAGE = 5
MAX_PAGE = 50
# A snippet exists to show *where* the query matched. Ninety characters is the
# sentence around the hit; the rest of the file is one `read_snippet` away.
SNIPPET_CHARS = 90
# Default window for `read_snippet`: ~20 lines, the size of one function. The
# whole file is thousands of tokens; this is a third of that and answers the
# question that made the agent open the file.
SNIPPET_BUDGET = 1200
# `read_matches` returns matching lines, not the lines around one match. A
# line of 120 characters is one fact; 1200 characters of window is usually
# five facts and seven paragraphs of boilerplate.
MATCH_LINE_CHARS = 120
MATCH_DEFAULT_CHARS = 900
# Channels that mean "the query matched inside this file". A file that matched
# only by name has nothing to centre a snippet on, so it gets no snippet at all.
CONTENT_CHANNELS = frozenset({"bm25", "vector", "fuzzy", "cjk", "tri"})
_WHITESPACE = re.compile(r"\s+")
# CRLF is one separator, as in str.splitlines(). Include the other Unicode
# boundaries recognized by Python; ordinary vertical tabs are also lines.
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_LINE_BATCH_CHARS = 64 * 1024


def _document_lines(text: str) -> Iterator[str]:
    """Split large documents by complete-line batches, not one huge list."""
    if (len(text) < 1024 * 1024
            or _LINE_BREAK.search(text, 0, _LINE_BATCH_CHARS) is None):
        # A long unbroken prefix is not a dense line-list hotspot.
        yield from text.splitlines()
        return
    start = 0
    while start < len(text):
        target = start + _LINE_BATCH_CHARS
        if target >= len(text):
            yield from text[start:].splitlines()
            return
        # Search forward to a real line boundary. Never divide CRLF or a
        # long logical line; splitlines() still owns the line semantics.
        boundary = _LINE_BREAK.search(text, target - 1)
        end = boundary.end() if boundary else len(text)
        yield from text[start:end].splitlines()
        start = end


def _snippet(text: str, budget: int = SNIPPET_CHARS) -> str:
    """One line, one space between words, cut at a word boundary."""
    collapsed = _WHITESPACE.sub(" ", text or "").strip()
    if len(collapsed) <= budget:
        return collapsed
    cut = collapsed[:budget]
    space = cut.rfind(" ")
    if space >= budget // 2:
        cut = cut[:space]
    return cut.rstrip() + "…"


def _matching_line_excerpt(text: str, words: list[str], budget: int = MATCH_LINE_CHARS) -> str:
    """Keep the useful match in a long log line, within its excerpt budget."""
    collapsed = _WHITESPACE.sub(" ", text).strip()
    if len(collapsed) <= budget:
        return collapsed
    # Match escaped literal words in the display text to get offsets in the
    # original string (Unicode lowercase can change its character count).
    spans = [match.span() for word in words
             if (match := re.search(re.escape(word), collapsed, re.IGNORECASE))]
    if not spans:
        return _snippet(collapsed, budget - 1)
    first = min(start for start, _ in spans)
    last = max(end for _, end in spans)
    usable = budget - 2  # reserve room for both possible truncation markers
    start = max(0, first - usable // 3)
    if last - first <= usable:
        start = max(start, last - usable)
    end = min(start + usable, len(collapsed))
    prefix = "\u2026" if start else ""
    suffix = "\u2026" if end < len(collapsed) else ""
    return prefix + collapsed[start:end].strip() + suffix


def _line_offset(text: str, line: int) -> int:
    """Character offset of a 1-based line number."""
    if line <= 1:
        return 0
    offset = 0
    for _ in range(line - 1):
        found = text.find("\n", offset)
        if found == -1:
            return len(text)
        offset = found + 1
    return offset


_ENTRY_NAMES = frozenset({
    "readme.md", "readme.rst", "readme.txt", "main.py", "app.py", "index.js",
    "index.ts", "main.rs", "main.go", "cargo.toml", "package.json",
    "pyproject.toml", "makefile", "dockerfile", "setup.py",
})


def _python_header_end(chunk: str) -> int:
    """Find the colon ending a Python declaration, ignoring nested tokens."""
    from io import StringIO
    from tokenize import NEWLINE, OP, TokenError, generate_tokens

    depth = 0
    try:
        # The chunk is already bounded by the symbol budget; stop at the
        # first declaration's colon instead of parsing the rest of the file.
        for token in generate_tokens(StringIO(chunk).readline):
            if token.type == NEWLINE:
                break
            if token.type != OP:
                continue
            if token.string in ("(", "[", "{"):
                depth += 1
            elif token.string in (")", "]", "}"):
                depth = max(0, depth - 1)
            elif token.string == ":" and depth == 0:
                return token.end[0]
    except (TokenError, SyntaxError):
        pass  # malformed or budget-truncated header: retain the old fallback
    return 1


def _symbol_body(text: str, line: int, budget: int, path: str = "") -> str:
    """The definition and its body, stopping where the block ends.

    A fixed window is wrong in both directions: five lines of function padded
    to 1200 characters bills the model for the next function, and a long one
    gets cut mid-statement. The block ends at the first line that dedents back
    to the definition's own level — which is exactly how Python, C, Go and the
    rest are laid out. A multiline Python header is part of the declaration,
    so only apply the indentation boundary after its terminating colon.
    """
    start = _line_offset(text, line)
    chunk = text[start:start + budget * 3]
    if not chunk:
        return ""
    lines = chunk.splitlines(keepends=True)
    head = lines[0]
    indent = len(head) - len(head.lstrip())
    python_declaration = (Path(path).suffix.lower() in (".py", ".pyi")
                          and re.match(r"\s*(?:async\s+)?(?:def|class)\b", head) is not None)
    header_end = _python_header_end(chunk) if python_declaration else 1
    brace_header = not python_declaration and head.rstrip().endswith("{")
    kept = [head]
    size = len(head)
    for number, raw in enumerate(lines[1:], start=2):
        stripped = raw.strip()
        if stripped and number > header_end:
            level = len(raw) - len(raw.lstrip())
            if level <= indent and not stripped.startswith(("#", "//", "*", "/*", "*/")):
                # A brace-delimited definition ends at its closing brace,
                # not just before it. Keep the matching indentation closer
                # without consuming the following definition.
                if brace_header and level == indent and stripped in ("}", "};", "},"):
                    kept.append(raw)
                break
        kept.append(raw)
        size += len(raw)
        # At exactly the budget, inspect the next line's block boundary
        # before deciding whether the returned definition really ends here.
        if size > budget:
            break
    body = "".join(kept)
    return body[:budget - 1] + "…" if len(body) > budget else body


def _looks_like_entry(name: str) -> bool:
    return name.lower() in _ENTRY_NAMES


def _path_arg(value) -> str:
    """A path in the form the index stores: native separators, no trailing slash.

    Clients hand over paths from JSON, from URLs and from their own path
    joining, and on Windows that often means forward slashes. The index keys
    files by the string the scanner saw, so `C:/x/y.py` used to answer "not in
    the index" for a file that is right there.
    """
    path = str(value or "").strip()
    if not path:
        return ""
    if os.sep == "\\":
        path = path.replace("/", "\\")
    stripped = path.rstrip("\\/")
    return stripped if len(stripped) > 2 else path


def _text(payload) -> dict:
    # Compact, not indented: this text is a tool result an agent pays for by
    # the token, and the pretty-print cost 17% of every response for nothing.
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]}


def _error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _collapse_snippets(hits: list[dict]) -> int:
    """Show one copy of repeated boilerplate and point the others at it.

    A licence header sits after a different first line in every file, so
    comparing whole snippets misses it. Six-word shingles find the shared run
    wherever it appears; the first file keeps the text, the rest get a
    `same_as` pointer. Returns how many snippets were collapsed.
    """
    shingle_sets = []
    for hit in hits:
        words = _WHITESPACE.sub(" ", hit.get("snippet") or "").strip().lower().split()
        shingles = {tuple(words[index:index + 6]) for index in range(max(0, len(words) - 5))}
        if len(words) >= 2:
            shingles.add(tuple(words))
        shingle_sets.append(shingles)
    counts: Counter = Counter()
    for shingles in shingle_sets:
        counts.update(shingles)
    repeated = {shingle for shingle, n in counts.items() if n > 1}
    owner: dict[tuple, int] = {}
    collapsed = 0
    for index, (hit, shingles) in enumerate(zip(hits, shingle_sets)):
        common = shingles & repeated
        if not common or "snippet" not in hit:
            continue
        key = min(common)
        if key in owner:
            # An index into this page is cheaper than a full Windows path and
            # unambiguous inside the answer the agent is already reading.
            hit["same_as"] = owner[key]
            del hit["snippet"]
            collapsed += 1
        else:
            owner[key] = index
    return collapsed


def _too_long(payload, budget: int) -> bool:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) > budget


def _budget_reply(payload, budget: int) -> dict:
    """A hard answer budget: ask for a narrower question instead of dumping.

    Truncating a search page to an arbitrary character count leaves a partial
    list the agent may mistake for the whole answer. Returning `need_narrower`
    is honest and teaches the next query to carry a folder, name or date.
    """
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= budget:
        return _text(payload)
    return _text({
        "need_narrower": True,
        "hint": (
            f"answer is longer than {budget} characters — add a folder, "
            "filename or date filter, or ask a narrower question."
        ),
        "preview": _snippet(text, min(200, max(60, budget // 3))),
    })


def _same_path(left: str, right: str) -> bool:
    """Windows paths differ by case and separator; the index stores one form."""
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def _shared_path_table(paths: list[str]) -> tuple[str | None, list[str]]:
    """One path table for a batch, split into a common folder plus tails.

    Five answers about one project otherwise pay for the same ``C:\\Users\\...``
    prefix five times. A shared folder and bare file names cost a fraction of
    that; a short or absent common folder is dropped rather than charged for.
    """
    unique = list(dict.fromkeys(paths))
    if not unique:
        return None, []
    parts = [[part for part in re.split(r"[\\/]+", path) if part] for path in unique]
    # The last component is a file name, never part of the shared folder.
    limit = min(len(item) - 1 for item in parts)
    common: list[str] = []
    for index in range(max(0, limit)):
        if len({item[index].lower() for item in parts}) != 1:
            break
        common.append(parts[0][index])
    separator = "\\" if any("\\" in path for path in unique) else "/"
    folder = separator.join(common)
    if len(common) < 2 or len(folder) < 12:
        return None, unique
    return folder + separator, [separator.join(item[len(common):]) for item in parts]


def _like(value: str) -> str:
    """A user string made safe for LIKE with ESCAPE '\\'."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _missing_file_error(store: Store, path: str) -> dict:
    """A dead end that hands back the next step.

    "not in the index" is true and useless: the agent usually has the right
    file and a wrong path, and the index knows the right one. Naming it turns
    a failed call into a corrected one instead of a switch back to `rg`.
    """
    name = os.path.basename(path.rstrip("\\/")) or path
    parent = os.path.dirname(path.rstrip("\\/"))
    # A typo inside the filename (`app2.py` for `app.py`) breaks every LIKE
    # pattern, but the folder is usually right — and a folder holds few enough
    # names to compare properly.
    if parent:
        siblings = store.conn.execute(
            "SELECT name, path FROM files WHERE dir_id = "
            "(SELECT dir_id FROM dirs WHERE path = ? COLLATE NOCASE)",
            (parent,),
        ).fetchall()
        if siblings:
            by_name = {str(item["name"]): str(item["path"]) for item in siblings}
            close = difflib.get_close_matches(name, list(by_name), n=3, cutoff=0.5)
            if close:
                found = " | ".join(by_name[item] for item in close)
                return _error(
                    f"not in the index: {path}. Did you mean: {found} — pass one of these paths."
                )
            # No name is close enough, but a small folder is itself a useful
            # answer: the path was probably right and only the filename wrong.
            if 0 < len(siblings) <= 8:
                found = " | ".join(by_name[item] for item in list(by_name)[:3])
                return _error(
                    f"not in the index: {path}. Files in that folder: {found} — "
                    "pass one of these paths."
                )
    rows = store.conn.execute(
        "SELECT path FROM files WHERE name = ? COLLATE NOCASE "
        "ORDER BY length(path) LIMIT 3", (name,),
    ).fetchall()
    if not rows:
        rows = store.conn.execute(
            "SELECT path FROM files WHERE name LIKE ? ESCAPE '\\' "
            "ORDER BY length(path) LIMIT 3", (f"%{_like(name)}%",),
        ).fetchall()
    if rows:
        found = " | ".join(str(row["path"]) for row in rows)
        return _error(f"not in the index: {path}. Did you mean: {found} — pass one of these paths.")
    return _error(
        f"not in the index: {path}. The file may sit outside the indexed roots — "
        "call guide to see which folders are covered."
    )


def _encode_cursor(offset: int) -> str:
    # The decoder accepts any non-empty digit run, so never emit one that a
    # round-trip would reject.
    return f"o{min(max(int(offset), 0), 9999999)}"


def _decode_cursor(cursor: str | None) -> int:
    """An offset encoded as 'o<digits>'. Raises on a malformed cursor.

    An invalid cursor used to fall back to 0 silently, which meant a client
    that passed a stale or hand-mangled cursor restarted the listing from the
    top and could loop forever. Failing loudly tells the agent to re-read the
    first page instead.
    """
    if not cursor:
        return 0
    match = re.fullmatch(r"o(\d+)", str(cursor))
    if not match:
        raise ValueError(f"bad cursor {cursor!r}: call the tool again without it")
    return int(match.group(1))


TOOLS = [
    {
        "name": "search",
        "description": (
            "Search the local file index (names, paths and document text). Read-only. "
            "Understands the autofind query grammar: type:, ext:, in:, path:, name:, "
            "content:, modified:<7d, size:>2mb, re:\"...\", sym:parse_query, -exclude, "
            "mode:exhaustive, sort:newest. Plain Russian or English phrasing also works "
            "(\"скриншоты за прошлую неделю\"). Returns up to 5 hits per page as "
            "{path, modified, snippet}: a snippet appears only when the query matched "
            "inside the file, and it is one line — call read_snippet for more. "
            "Pass next_cursor for the next page. short_paths:true returns f1/f2 "
            "file IDs with a one-time `files` map; those IDs work as `path` "
            "arguments. max_chars refuses to dump a page that is too long. Repeated "
            "boilerplate is shown once; later hits carry `same_as` with the index "
            "of the first hit on the page."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "page_size": {
                    "type": "integer", "minimum": 1, "maximum": MAX_PAGE, "default": DEFAULT_PAGE,
                    "description": "Results per page.",
                },
                "cursor": {"type": "string", "description": "next_cursor from the previous page."},
                "sort": {
                    "type": "string", "enum": ["best", "newest", "oldest", "largest", "name"],
                    "description": "Result order. Default: best match.",
                },
                "short_paths": {
                    "type": "boolean", "default": False,
                    "description": "Use short file IDs and send a files map only for new IDs.",
                },
                "max_chars": {
                    "type": "integer", "minimum": 300, "maximum": 8000,
                    "description": "Ask for a narrower query instead of exceeding this size.",
                },
                "dedupe": {
                    "type": "boolean", "default": True,
                    "description": "Collapse repeated boilerplate snippets to one copy.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "answer",
        "description": (
            "One call that searches, reads the matching lines and answers with "
            "1-2 lines plus {path, line}. Use it for a fact, not for exploration: "
            "it hides the intermediate search and read steps. If the answer will "
            "not fit max_chars it asks for a narrower question instead of dumping "
            "text. short_paths:true returns a f1/f2 ID and a one-time files map."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Question or search query."},
                "max_chars": {
                    "type": "integer", "minimum": 200, "maximum": 1200, "default": 600,
                    "description": "Hard character budget for the whole answer.",
                },
                "short_paths": {
                    "type": "boolean", "default": False,
                    "description": "Use a short file ID instead of a full path.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "batch",
        "description": (
            "Answer several fact questions in one call. Up to five queries; "
            "each answer carries its own source line. Cheaper than five "
            "separate calls because the model loads the tool result once."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array", "items": {"type": "string"},
                    "minItems": 1, "maxItems": 5,
                    "description": "Questions to answer in this batch.",
                },
                "max_chars": {
                    "type": "integer", "minimum": 200, "maximum": 4000, "default": 1200,
                    "description": "Hard character budget for the whole batch.",
                },
            },
            "required": ["queries"],
            "additionalProperties": False,
        },
    },
    {
        "name": "filter_results",
        "description": (
            "Narrow the last search page by a second query, reading only those "
            "files. No new search of the whole index and no second page of "
            "metadata. Call search first; short file IDs are accepted."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words that must all appear in the file."},
                "max_chars": {
                    "type": "integer", "minimum": 200, "maximum": 4000, "default": 900,
                    "description": "Hard character budget for the answer.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_snippet",
        "description": (
            "Read a bounded snippet from an indexed file, centred on the first match "
            "for an optional query. Never returns more than the token budget."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of an indexed file."},
                "query": {"type": "string", "description": "Text to centre the snippet on."},
                "max_chars": {
                    "type": "integer", "minimum": 200, "maximum": 8000, "default": SNIPPET_BUDGET,
                    "description": "Approximate character budget.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_matches",
        "description": (
            "Read only the lines of an indexed document that contain every word of a "
            "query, with line numbers. Cheaper than `read_snippet` when the answer is "
            "scattered: three matching lines cost ~300 tokens, a 1200-character window "
            "around the first one costs the same and hides the other two. Repeated "
            "boilerplate is collapsed. At most 20 distinct lines are returned; truncated "
            "indicates additional matches or a character-budget cutoff. Use it for logs, manuals, docs and transcripts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of an indexed file."},
                "query": {"type": "string", "description": "Words that must all appear on one line."},
                "max_chars": {
                    "type": "integer", "minimum": 100, "maximum": 4000,
                    "default": MATCH_DEFAULT_CHARS,
                    "description": "Total character budget for the returned lines.",
                },
            },
            "required": ["path", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "index_state",
        "description": (
            "Report index size and freshness: file, chunk, image and vector counts, "
            "database size, embedder and OCR engine, and the age of the newest file."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "regex_search",
        "description": (
            "Bounded regular-expression search over indexed content. Read-only and "
            "slower than `search` (it scans), so keep the pattern narrow."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Python regular expression."},
                "page_size": {
                    "type": "integer", "minimum": 1, "maximum": MAX_PAGE, "default": DEFAULT_PAGE,
                },
                "cursor": {"type": "string"},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "open",
        "description": (
            "Open an indexed file in the operating system's default application. "
            "The only tool that acts on the machine; the agent must have a path "
            "from `search` first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Absolute path of an indexed file."}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "tag",
        "description": "Add or remove a tag on an indexed file (agent memory).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "tag": {"type": "string"},
                "remove": {"type": "boolean", "default": False},
            },
            "required": ["path", "tag"],
            "additionalProperties": False,
        },
    },
    {
        "name": "index_status",
        "description": "Alias of index_state: index size, freshness and engines.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "find_similar_image",
        "description": "Alias of similar_images: screenshots that look like a given indexed image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
                "cursor": {"type": "string"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "summarize_recent",
        "description": (
            "Agent memory: recent indexed files and sealed screen-memory captures "
            "from the last N days, newest first, with bounded snippets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 7},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "find_symbol",
        "description": (
            "Find where a function, class, struct, type or method is defined in indexed "
            "code, rather than where the name appears. Exact name first, then prefix, "
            "then substring. Answers with file, line and the definition line itself — "
            "the cheapest way for an agent to jump to a definition without reading files. "
            "short_paths:true returns f1/f2 IDs with a one-time `files` map."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Symbol name, or a prefix of it."},
                "page_size": {
                    "type": "integer", "minimum": 1, "maximum": 100, "default": 20,
                    "description": "Definitions per page.",
                },
                "cursor": {"type": "string", "description": "next_cursor from the previous page."},
                "short_paths": {
                    "type": "boolean", "default": False,
                    "description": "Use short file IDs and send a files map only for new IDs.",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_symbol",
        "description": (
            "Read a function, class or method body from an indexed file, bounded to "
            "max_chars and cut where the block ends. Use it instead of reading the whole "
            "file after `find_symbol`: one definition is ~300 tokens, the file around it "
            "is thousands. Pass `path` when several files define the same name — the "
            "answer lists `also_in` when they do."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Symbol name, or a prefix of it."},
                "path": {
                    "type": "string",
                    "description": "File to read from, when the name is defined in several.",
                },
                "line": {
                    "type": "integer", "minimum": 1,
                    "description": "Line from find_symbol, to read a definition without a name.",
                },
                "max_chars": {
                    "type": "integer", "minimum": 200, "maximum": 8000, "default": 1200,
                    "description": "Approximate character budget.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "project_map",
        "description": (
            "A cheap map of a project folder: subdirectories with file counts, size and "
            "dominant kinds, plus entry-point files at the root. brief:true answers "
            "with 3-5 main definitions and where they live instead of a listing. "
            "Answers \"what is this project\" without reading any file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Folder to map (absolute, indexed)."},
                "depth": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                "max_entries": {
                    "type": "integer", "minimum": 5, "maximum": 100, "default": 30,
                },
                "brief": {
                    "type": "boolean", "default": False,
                    "description": "Return 3-5 main definitions instead of the full listing.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "guide",
        "description": (
            "Call this once per session before searching. It answers what a search "
            "engine cannot guess: which folders this index covers and how much of each, "
            "which file kinds are present, the date range, and the query grammar with "
            "worked examples. Costs about 200 tokens and saves a wrong first query."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "file_outline",
        "description": (
            "The definitions in one indexed file: names, kinds and line numbers, nothing "
            "else. Use it to decide what to read before reading anything — a 1000-line "
            "file outlines in ~150 tokens where reading it costs thousands. Follow with "
            "`read_symbol` (name + path) or `read_snippet`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of an indexed file."},
                "limit": {
                    "type": "integer", "minimum": 5, "maximum": 200, "default": 60,
                    "description": "Maximum definitions to list.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "similar_images",
        "description": (
            "Find screenshots that look like a given indexed image (layout and colour). "
            "Useful for near-duplicates and for 'that screenshot from the same app'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of an indexed image."},
                "page_size": {
                    "type": "integer", "minimum": 1, "maximum": 30, "default": 10,
                    "description": "Hits per page.",
                },
                "cursor": {"type": "string", "description": "next_cursor from the previous page."},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]


# The MCP spec lets a tool declare what it does to the world, and clients use
# that hint to decide whether a call needs a permission prompt. Every search
# and read below is safe to auto-approve; `open` launches an application and
# `tag` writes one row, and both say so. Without this block a client that
# gates unknown tools asks the user before *every* search, which is the
# fastest way to make an agent go back to shell grep.
_READ_ONLY = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_ACTING = {
    "open": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True,
             "openWorldHint": True},
    "tag": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True,
            "openWorldHint": False},
}
for _tool in TOOLS:
    _tool["annotations"] = dict(_ACTING.get(str(_tool["name"]), _READ_ONLY))


# Prompts are the human-facing entry point: a client renders them as
# /find, /explain-file and /project-brief. The text is a script for the model
# that receives the command, and its whole job is to steer it onto the cheap
# chain instead of shell grep and whole-file reads.
PROMPTS = [
    {
        "name": "find",
        "description": "Find a file from a half-remembered description, name, topic or date.",
        "arguments": [
            {"name": "what", "description": "What the user remembers about the file.", "required": True},
            {"name": "where", "description": "Optional folder to narrow the search to.", "required": False},
        ],
    },
    {
        "name": "explain-file",
        "description": "Explain an indexed file by reading only the definitions that matter.",
        "arguments": [
            {"name": "path", "description": "Absolute path of the indexed file.", "required": True},
        ],
    },
    {
        "name": "project-brief",
        "description": "Give a short architecture brief for an indexed project folder.",
        "arguments": [
            {"name": "path", "description": "Absolute path of the project folder.", "required": True},
        ],
    },
]

# Resources are the same answers, attachable as context without a tool call.
# The static one is named; the two templated ones take a percent-encoded path
# because Windows paths contain ':' and '\\', which are not legal URI segments.
GUIDE_URI = "autofind://guide"
MAP_PREFIX = "autofind://map/"
OUTLINE_PREFIX = "autofind://outline/"
RESOURCES = [{
    "uri": GUIDE_URI,
    "name": "AutoFind search guide",
    "description": (
        "Indexed folders, file kinds, date span and query grammar. Attach once "
        "when working with this index — it prevents a wrong first query."
    ),
    "mimeType": "application/json",
}]
RESOURCE_TEMPLATES = [
    {
        "uriTemplate": "autofind://map/{path}",
        "name": "Project map",
        "description": "Folders with counts and entry points for an indexed folder.",
        "mimeType": "application/json",
    },
    {
        "uriTemplate": "autofind://outline/{path}",
        "name": "File outline",
        "description": "Definitions and line numbers in one indexed file.",
        "mimeType": "application/json",
    },
]


def _prompt_text(name: str, arguments: dict) -> str:
    """The message a client sends to the model when the user runs /<name>."""
    if name == "find":
        what = str(arguments.get("what") or "")
        where = str(arguments.get("where") or "")
        scope = f" Limit the search to {where}." if where else ""
        return (
            f"Find the file the user is describing: {what}.{scope}\n"
            "1. Call `guide` once if you have not yet in this session: it states "
            "which folders are indexed and the query grammar.\n"
            "2. Call `search` with the most distinctive words from the request. "
            "Use `name:<fragment>` for a half-remembered filename, `in:<folder>` "
            "to narrow, `modified:<7d` for 'recent', `type:` for a kind.\n"
            "3. If the question is a single fact, call `answer` with the same words: "
            "it searches, reads and answers in one step. For several facts use "
            "`batch` (up to five questions in one call); to narrow the page you "
            "already have, use `filter_results` instead of searching again. "
            "Use `next_cursor` for more pages; if a page is empty, follow its "
            "`hint` instead of inventing another query shape.\n"
            "4. Once the file is found, call `file_outline` for code or "
            "`read_matches` for the lines that answer the question in a document; "
            "use `read_snippet` only when the surrounding context matters.\n"
            "Do not use shell `find`/`grep` for this: the index answers in tens "
            "of milliseconds and every answer is bounded."
        )
    if name == "explain-file":
        path = str(arguments.get("path") or "")
        return (
            f"Explain what {path} does without reading the whole file.\n"
            f"1. Call `file_outline` on {path} to get definitions with line numbers.\n"
            "2. For the two or three definitions that matter, call `read_symbol` "
            "with its name and path (or the line from `find_symbol`).\n"
            "3. Use `read_snippet` only for the parts that are not code.\n"
            "Answer with what those definitions do. Do not paste the file."
        )
    if name == "project-brief":
        path = str(arguments.get("path") or "")
        return (
            f"Give a short architecture brief for {path}.\n"
            f"1. Call `project_map` on {path} with brief:true and depth 2: the "
            "main definitions and where they live, plus three folder counts.\n"
            "2. Call `file_outline` on at most three entry-point files.\n"
            "3. Summarise what the project does, where the code lives and which "
            "files to open first. Under 200 words; no file dumps."
        )
    raise ValueError(f"unknown prompt: {name}")


def _bad_params(request_id, message: str) -> dict:
    return {
        "jsonrpc": "2.0", "id": request_id,
        "error": {"code": -32602, "message": message},
    }


class McpServer:
    def __init__(self, db_path: Path, config: IndexConfig, *, before_search=None) -> None:
        self.db_path = Path(db_path)
        self.config = config
        self._before_search = before_search
        self._store: Store | None = None
        # Short file IDs live for the life of this server, which is one agent
        # session. The map is sent only for IDs the agent has not seen yet.
        self._path_to_id: dict[str, str] = {}
        self._id_to_path: dict[str, str] = {}
        self._seen_ids: set[str] = set()
        # Paths from the most recent search page, for filter_results. Kept in
        # memory only; a restart simply asks the agent to search again.
        self._last_paths: list[str] = []
        # stdio is single-threaded, but the HTTP MCP endpoint shares one
        # McpServer across request threads. Serialize tool calls so a single
        # Store is never used concurrently.
        self._lock = threading.RLock()

    # ------------------------------------------------------------- plumbing

    def close(self) -> None:
        """Let go of the index. A read-only handle still blocks a delete on Windows."""
        if self._store is not None:
            self._store.close()
            self._store = None

    def _open(self) -> Store:
        if self._store is None:
            # A client process starts with no vault in memory, and a sealed
            # index stores every chunk encrypted. The desktop window loads the
            # key at boot; this process has to do the same or every text search
            # answers with "the vault key is not loaded". Silent by design:
            # DPAPI unwraps on its own account, a passphrase comes from the
            # environment, and search surfaces the error when neither works.
            vault_mod.try_autoload(self.config.home)
            embedder = get_embedder("auto", self.config.model_dir)
            self._store = Store(self.db_path, embedder.name, embedder.dim, readonly=True, vector_backend=self.config.vector_backend)
        else:
            self._store.touch_check()
        return self._store

    def _short_id(self, path: str, fresh: dict[str, str]) -> str:
        """A stable f1/f2 token for one path; `fresh` collects first sightings."""
        token = self._path_to_id.get(path)
        if token is None:
            token = f"f{len(self._path_to_id) + 1}"
            self._path_to_id[path] = token
            self._id_to_path[token] = path
        if token not in self._seen_ids:
            fresh[token] = path
        return token

    def _resolve_path(self, value) -> str:
        """Accept either a full path or an f1/f2 token from an earlier answer."""
        raw = _path_arg(value)
        return self._id_to_path.get(raw, raw)

    def handle(self, request: object) -> dict | None:
        if (not isinstance(request, dict) or not isinstance(request.get("method"), str)
                or request.get("jsonrpc", "2.0") != "2.0"):
            return {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32600, "message": "invalid request"}}
        request_id = request.get("id")
        if request_id is not None and (isinstance(request_id, bool)
                                       or not isinstance(request_id, (int, float, str))):
            return {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32600, "message": "invalid request id"}}
        # Valid notifications have no id and must not send a reply.
        notification = "id" not in request
        if request.get("params") is not None and not isinstance(request["params"], dict):
            return None if notification else _bad_params(request_id, "params must be an object")
        with self._lock:
            response = self._handle(request)
        return None if notification else response

    def _handle(self, request: dict) -> dict | None:
        method = request.get("method")
        request_id = request.get("id")
        params = request.get("params") or {}

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            return self._result(request_id, {
                "protocolVersion": version,
                "capabilities": {
                    "tools": {},
                    "prompts": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {"name": SERVER_NAME, "version": _version()},
                "instructions": (
                    "Local file index for this machine. Prefer these tools over shell "
                    "`find`, `grep` and `ls` when you need to locate or read a file: one "
                    "call answers in tens of milliseconds where a recursive grep costs "
                    "tens of seconds, and every answer is size-bounded on purpose.\n"
                    "Start with `guide` — it states which folders are indexed and the "
                    "query grammar. Then `search` (5 hits a page, pass next_cursor for "
                    "more), `answer` (one step from question to fact with a source line), "
                    "`file_outline` (definitions in one file), `read_symbol` (one "
                    "definition body), `read_matches` (only the lines that match a query), "
                    "`read_snippet` (a bounded window). `find_symbol` "
                    "locates a definition by name. Pass short_paths:true to replace long "
                    "paths with f1/f2 IDs after a one-time map; IDs work as path arguments. "
                    "A max_chars limit asks for a narrower question instead of dumping text.\n"
                    "When you have several fact questions, `batch` answers up to five in one "
                    "call with one shared path table — that is cheaper in tokens than five "
                    "`answer` calls. `filter_results` narrows the last search page by a word "
                    "without searching the index again.\n"
                    "All tools are read-only except `open` (launches a file in its app) "
                    "and `tag` (writes one tag)."
                ),
            })
        if method in ("notifications/initialized", "initialized"):
            return None
        if method == "ping":
            return self._result(request_id, {})
        if method == "tools/list":
            return self._result(request_id, {"tools": TOOLS})
        if method == "tools/call":
            return self._result(request_id, self._call(params))
        if method == "prompts/list":
            return self._result(request_id, {"prompts": PROMPTS})
        if method == "prompts/get":
            return self._prompt(request_id, params)
        if method == "resources/list":
            return self._result(request_id, {"resources": RESOURCES})
        if method == "resources/templates/list":
            return self._result(request_id, {"resourceTemplates": RESOURCE_TEMPLATES})
        if method == "resources/read":
            return self._resource(request_id, params)
        if "id" not in request:
            return None
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"unknown method: {method}"},
        }

    @staticmethod
    def _result(request_id, result) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    # ------------------------------------------------------------- prompts

    def _prompt(self, request_id, params: dict) -> dict:
        name = str(params.get("name") or "")
        definition = next((item for item in PROMPTS if item["name"] == name), None)
        if definition is None:
            return _bad_params(request_id, f"unknown prompt: {name}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _bad_params(request_id, "prompt arguments must be an object")
        missing = [item["name"] for item in definition["arguments"]
                   if item.get("required") and not str(arguments.get(item["name"]) or "").strip()]
        if missing:
            return _bad_params(request_id, f"missing prompt argument: {', '.join(missing)}")
        try:
            text = _prompt_text(name, arguments)
        except ValueError as exc:
            return _bad_params(request_id, str(exc))
        return self._result(request_id, {
            "description": definition["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
        })

    # ----------------------------------------------------------- resources

    def _resource(self, request_id, params: dict) -> dict:
        uri = str(params.get("uri") or "")
        if uri == GUIDE_URI:
            result = self._guide({})
        elif uri.startswith((MAP_PREFIX, OUTLINE_PREFIX)):
            path = unquote(uri.split("/", 3)[-1])
            if not path:
                return _bad_params(request_id, f"empty path in resource URI: {uri}")
            if uri.startswith(MAP_PREFIX):
                result = self._project_map({"path": path, "depth": 2})
            else:
                result = self._file_outline({"path": path})
        else:
            return _bad_params(request_id, f"unknown resource: {uri}")
        text = result["content"][0]["text"]
        if result.get("isError"):
            return _bad_params(request_id, text)
        return self._result(request_id, {
            "contents": [{"uri": uri, "mimeType": "application/json", "text": text}],
        })

    # ---------------------------------------------------------------- tools

    def _call(self, params: dict) -> dict:
        name = params.get("name")
        arguments = params.get("arguments", {})
        handlers = {
            "search": self._search,
            "answer": self._answer,
            "batch": self._batch,
            "filter_results": self._filter_results,
            "read_snippet": self._read_snippet,
            "read_matches": self._read_matches,
            "index_state": self._index_state,
            "regex_search": self._regex_search,
            "similar_images": self._similar_images,
            "find_symbol": self._find_symbol,
            "read_symbol": self._read_symbol,
            "project_map": self._project_map,
            "file_outline": self._file_outline,
            "guide": self._guide,
            "open": self._open_file,
            "tag": self._tag_file,
            "index_status": self._index_state,
            "find_similar_image": self._similar_images,
            "summarize_recent": self._summarize_recent,
        }
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _error("tool name must be a string and arguments must be an object")
        handler = handlers.get(name)
        if handler is None:
            return _error(f"unknown tool: {name}")
        try:
            return handler(arguments)
        except Exception as exc:  # a tool failure must not kill the session
            return _error(f"{type(exc).__name__}: {exc}")

    def _search(self, arguments: dict) -> dict:
        query = str(arguments.get("query") or "").strip()
        if not query:
            return _error("query is required")
        size = max(1, min(int(arguments.get("page_size") or DEFAULT_PAGE), MAX_PAGE))
        offset = _decode_cursor(arguments.get("cursor"))
        sort = arguments.get("sort") or None

        if self._before_search is not None:
            self._before_search()
        store = self._open()
        embedder = get_embedder("auto", self.config.model_dir)
        # The dictionary is expanded before parsing, so an alias means the same
        # thing here as it does in the window.
        query, applied = expand_aliases(store, query)
        page = search_page(
            store, embedder, query, limit=size, offset=offset, sort=sort,
            parsed=understand(query), load_usage=True, applied=applied,
        )
        next_offset = page.next_offset
        short = bool(arguments.get("short_paths"))
        fresh: dict[str, str] = {}
        hits = []
        for hit in page.hits:
            # Name, kind, size and score are all derivable from the path or
            # from the order; charging the model for them cost ~17% of every
            # response. The snippet stays because it is the answer, not metadata.
            row = {
                ("file" if short else "path"): (
                    self._short_id(hit.path, fresh) if short else hit.path
                ),
                "modified": format_file_date(hit.mtime, date_only=True),
            }
            if CONTENT_CHANNELS.intersection(hit.channels):
                snippet = _snippet(hit.snippet)
                if snippet:
                    row["snippet"] = snippet
            hits.append(row)
        # Keep the real paths, not the short IDs the agent saw: filter_results
        # resolves both forms through _resolve_path anyway.
        self._last_paths = [hit.path for hit in page.hits]
        collapsed = _collapse_snippets(hits) if arguments.get("dedupe") is not False else 0
        payload = {
            "query": query,
            # The label, not the raw token: for a dictionary hit the raw token is
            # the word the agent typed, and the agent needs to see what it became.
            "interpreted_as": [chip.get("label") or chip["raw"] for chip in page.chips],
            "total": page.total,
            "total_is_approximate": page.approx,
            "next_cursor": _encode_cursor(next_offset) if next_offset is not None else None,
            "hits": hits,
        }
        if collapsed:
            payload["snippets_collapsed"] = collapsed
        if fresh:
            payload["files"] = fresh
        if not hits:
            # An empty page is the moment an agent gives up and reaches for
            # grep. Say which lever to pull instead: a filter it cannot see is
            # usually the one that emptied the page.
            filters = payload["interpreted_as"]
            payload["hint"] = (
                f"nothing matched {', '.join(filters)} — drop a filter, try fewer words, "
                "or search a filename fragment instead."
                if filters else
                "nothing matched. Try fewer words, a shorter fragment, or call guide "
                "to see which folders are indexed."
            )
        cap = int(arguments.get("max_chars") or 0)
        if cap >= 300:
            # A refused answer must not consume the ID map: the next, narrower
            # call still owes the agent those filenames.
            return _budget_reply(payload, cap)
        self._seen_ids.update(fresh)
        return _text(payload)

    def _answer(self, arguments: dict) -> dict:
        """Search, read and answer in one bounded step.

        A fact question normally costs an agent three calls and a page of
        metadata. This returns the matching line with its source and hides the
        intermediate steps; a question too large for the budget gets a request
        to narrow it instead of a partial dump.
        """
        query = str(arguments.get("query") or "").strip()
        if not query:
            return _error("query is required")
        budget = max(200, min(int(arguments.get("max_chars") or 600), 1200))
        short = bool(arguments.get("short_paths"))
        fresh: dict[str, str] = {}

        if self._before_search is not None:
            self._before_search()
        store = self._open()
        embedder = get_embedder("auto", self.config.model_dir)
        query, applied = expand_aliases(store, query)
        parsed = understand(query)
        page = search_page(
            store, embedder, query, limit=3, parsed=parsed,
            load_usage=True, applied=applied,
        )
        if not page.hits:
            self._seen_ids.update(fresh)
            return _text({
                "answer": None,
                "hint": "nothing matched — try fewer words, a filename fragment, "
                        "or call guide to see which folders are indexed.",
            })

        hit = page.hits[0]
        words = [word for word in re.findall(r"\w+", (parsed.text or "").lower()) if len(word) > 2]
        body = store.file_text(int(hit.file_id))
        exact: list[tuple[int, str]] = []
        partial: list[tuple[int, str]] = []
        for number, raw in enumerate(_document_lines(body), 1):
            lowered = raw.lower()
            if not raw.strip():
                continue
            if words and all(word in lowered for word in words):
                exact.append((number, raw))
            elif len(partial) < 2 and words and any(word in lowered for word in words):
                partial.append((number, raw))
            if len(exact) >= 2:
                break
        chosen = exact[:2] or partial[:2]
        source = {
            ("file" if short else "path"): (
                self._short_id(hit.path, fresh) if short else hit.path
            ),
            "line": chosen[0][0] if chosen else 1,
        }
        if not chosen:
            self._seen_ids.update(fresh)
            return _text({
                "answer": _snippet(hit.snippet, 240) or hit.name,
                "source": source,
                "hint": "no single line matched all the words; read_snippet may help.",
                **({"files": fresh} if fresh else {}),
            })
        answer = " ".join(
            f"{number}: {_snippet(raw, 240)}" for number, raw in chosen
        )
        payload = {
            "answer": answer,
            "source": source,
            "confidence": "high" if (len(page.hits) == 1 or
                                     hit.score - page.hits[1].score > 0.15) else "low",
            **({"files": fresh} if fresh else {}),
        }
        if _too_long(payload, budget):
            return _budget_reply(payload, budget)
        self._seen_ids.update(fresh)
        return _text(payload)

    def _batch(self, arguments: dict) -> dict:
        """Several fact questions in one tool result.

        Each answer still comes from `_answer` (same search, same hard budget),
        but the shared context is paid once: one folder prefix, one path table,
        no repeated question, source object or confidence label in every row.
        Rows are ``[answer, file index, line]``; a row with a null answer carries
        a hint in the third slot. Order matches `queries`.
        """
        queries = arguments.get("queries")
        if not isinstance(queries, list) or not 1 <= len(queries) <= 5:
            return _text({"hint": "batch accepts between one and five queries"})
        cap = max(200, min(int(arguments.get("max_chars") or 1200), 4000))
        # The cap is for the whole batch: five answers of 1200 characters each
        # ignored the caller's budget. Split it, with a readable floor.
        per_answer = max(200, min(1200, cap // len(queries)))
        rows: list[list] = []
        sources: list[str] = []
        source_index: dict[str, int] = {}
        for raw in queries:
            result = self._answer({"query": str(raw).strip(), "max_chars": per_answer})
            try:
                payload = json.loads(result["content"][0]["text"])
            except (KeyError, TypeError, ValueError):
                payload = {}
            answer = payload.get("answer")
            source = payload.get("source") or {}
            path = str(source.get("path") or "")
            if answer and path:
                key = os.path.normcase(os.path.normpath(path))
                if key not in source_index:
                    source_index[key] = len(sources)
                    sources.append(path)
                rows.append([answer, source_index[key], int(source.get("line") or 1)])
            else:
                rows.append([None, None, payload.get("hint") or "no answer"])
        root, files = _shared_path_table(sources)
        payload = {
            "root": root,
            "files": files,
            "a": rows,
        }
        if _too_long(payload, cap):
            return _budget_reply(payload, cap)
        return _text(payload)

    def _filter_results(self, arguments: dict) -> dict:
        """Keep only files from the last page that contain every query word."""
        query = str(arguments.get("query") or "").strip()
        if not query:
            return _error("query is required")
        if not self._last_paths:
            return _text({
                "paths": [],
                "hint": "call search first — there is no page to filter yet",
            })
        words = [word for word in re.findall(r"\w+", query.lower()) if len(word) > 2]
        store = self._open()
        kept: list[str] = []
        for raw in self._last_paths[:MAX_PAGE]:
            path = self._resolve_path(raw)
            if path is None:
                continue
            row = store.get_file(path)
            if row is None:
                continue
            body = store.file_text(int(row["id"])).lower()
            if words and all(word in body for word in words):
                kept.append(path)
        payload = {"paths": kept, "checked": min(len(self._last_paths), MAX_PAGE)}
        if not kept:
            payload["hint"] = "nothing on the last page contains all those words"
        cap = max(200, min(int(arguments.get("max_chars") or 900), 4000))
        if _too_long(payload, cap):
            return _budget_reply(payload, cap)
        return _text(payload)

    def _read_snippet(self, arguments: dict) -> dict:
        path = self._resolve_path(arguments.get("path"))
        query = str(arguments.get("query") or "")
        budget = max(1, min(int(arguments.get("max_chars") or SNIPPET_BUDGET), 8000))
        if not path:
            return _error("path is required")
        store = self._open()
        row = store.get_file(path)
        if row is None:
            return _missing_file_error(store, path)
        body = store.file_text(int(row["id"]))
        start = 0
        if query:
            lowered = body.lower()
            position = lowered.find(query.lower())
            expanded = len(lowered) != len(body)
            del lowered
            if position != -1:
                if expanded and position:
                    # Unicode lowercase can expand a code point into several
                    # (e.g. capital dotted I). A match offset in the lowered
                    # string is not necessarily an offset into the source.
                    # Map just the selected position without an offset table.
                    remaining = position
                    for index, character in enumerate(body):
                        remaining -= len(character.lower())
                        if remaining < 0:
                            position = index
                            break
                start = max(position - budget // 3, 0)
        end = start + budget
        truncated = start > 0 or end < len(body)
        body = body[start:end]
        return _text({
            "path": path,
            "modified": format_file_date(float(row["mtime"])),
            "size": int(row["size"]),
            "text": body,
            "truncated": truncated,
        })

    def _read_matches(self, arguments: dict) -> dict:
        """Only the lines that answer the question, not the text around one hit.

        A window is the right shape when context matters (a paragraph, a
        comment). It is the wrong shape for a log or a manual: the answer is
        four lines in 80 KB, and a window around the first one bills the
        model for boilerplate while hiding the other three. Every word of the
        query has to appear on the same line, and identical lines — repeated
        headers, stack-trace noise — are counted once.
        """
        path = self._resolve_path(arguments.get("path"))
        query = str(arguments.get("query") or "").strip()
        budget = max(100, min(int(arguments.get("max_chars") or MATCH_DEFAULT_CHARS), 4000))
        if not path or not query:
            return _error("path and query are required")
        store = self._open()
        row = store.get_file(path)
        if row is None:
            return _missing_file_error(store, path)

        words = [word.lower() for word in query.split()]
        body = store.file_text(int(row["id"]))
        found: list[dict] = []
        seen: set[str] = set()
        more_matches = False
        for number, raw in enumerate(_document_lines(body), 1):
            lowered = raw.lower()
            if not all(word in lowered for word in words):
                continue
            key = _WHITESPACE.sub(" ", lowered).strip()
            if key in seen:
                continue
            if len(found) >= 20:
                # Probe one additional distinct line to tell a full response
                # from a response that omitted matches at the fixed cap.
                more_matches = True
                break
            seen.add(key)
            found.append({"n": number, "text": _matching_line_excerpt(raw, words)})

        payload = {
            "path": path,
            "query": query,
            "matches": len(found),
            "lines": [],
            "truncated": more_matches,
        }
        used = 0
        for entry in found:
            cost = len(entry["text"]) + 20  # line number, keys and punctuation
            if used + cost > budget:
                payload["truncated"] = True
                break
            payload["lines"].append(entry)
            used += cost
        if not found:
            payload["hint"] = (
                "no line contains every word. Try fewer words, or read_snippet "
                "if the answer spans several lines."
            )
        return _text(payload)

    def _index_state(self, _arguments: dict) -> dict:
        store = self._open()
        stats = store.stats()
        newest = store.conn.execute("SELECT MAX(mtime) AS m FROM files").fetchone()
        embedder = get_embedder("auto", self.config.model_dir)
        return _text({
            "db": str(self.db_path),
            **stats,
            "embedder": embedder.name,
            "semantic": bool(getattr(embedder, "semantic", False)),
            "newest_file": (
                format_file_date(float(newest["m"]))
                if newest and newest["m"] is not None else None
            ),
            "index_age_seconds": (
                int(time.time() - float(newest["m"])) if newest and newest["m"] is not None else None
            ),
        })

    def _find_symbol(self, arguments: dict) -> dict:
        name = str(arguments.get("name") or "").strip()
        if not name:
            return _error("name is required")
        size = max(1, min(int(arguments.get("page_size") or 20), 100))
        offset = _decode_cursor(arguments.get("cursor"))
        store = self._open()
        # One extra row tells us whether a next page exists without a count.
        rows = store.find_symbols(name, size + 1, offset=offset)
        window = rows[:size]
        next_offset = offset + size if len(rows) > size else None
        short = bool(arguments.get("short_paths"))
        fresh: dict[str, str] = {}
        definitions = []
        for row in window:
            entry = {
                "symbol": row["name"],
                "kind": row["kind"],
                "line": int(row["line"]),
                ("file" if short else "path"): (
                    self._short_id(str(row["path"]), fresh) if short else row["path"]
                ),
                "source": _snippet(row["text"], 110),
            }
            definitions.append(entry)
        self._seen_ids.update(fresh)
        return _text({
            "name": name,
            "next_cursor": _encode_cursor(next_offset) if next_offset is not None else None,
            "definitions": definitions,
            **({"files": fresh} if fresh else {}),
        })

    def _read_symbol(self, arguments: dict) -> dict:
        """The body of one definition, not the file it lives in.

        After `find_symbol` an agent knows file and line; the cheap next step is
        this, because the file is often 10-30 KB and the definition 1 KB. A
        name alone is not enough when several files define it, so `path` and
        `line` are accepted and `also_in` names the others rather than
        silently answering with whichever sorts first.
        """
        name = str(arguments.get("name") or "").strip()
        path = self._resolve_path(arguments.get("path"))
        line = arguments.get("line")
        budget = max(200, min(int(arguments.get("max_chars") or 1200), 8000))
        if not name and not (path and line):
            return _error("name is required (or path and line from find_symbol)")
        store = self._open()

        if path:
            row = store.get_file(path)
            if row is None:
                return _missing_file_error(store, path)
            body = store.file_text(int(row["id"]))
            target = int(line) if line else None
            if target is None:
                if not name:
                    return _error("pass name, or line, to know what to read")
                found = store.conn.execute(
                    "SELECT name, kind, line FROM symbols WHERE file_id = ? "
                    "AND lowered = ? ORDER BY line LIMIT 1",
                    (int(row["id"]), name.lower()),
                ).fetchone()
                if found is None:
                    return _error(
                        f"no definition of {name} in {path} — call file_outline on it, "
                        "or search for the text."
                    )
                target = int(found["line"])
                kind = str(found["kind"])
                symbol = str(found["name"])
            else:
                kind, symbol = "definition", name or f"line {target}"
            text = _symbol_body(body, target, budget, path)
            return _text({
                "symbol": symbol, "kind": kind, "line": target, "path": path,
                "text": text, "truncated": text.endswith("…"),
            })

        rows = store.find_symbols(name, 20)
        if not rows:
            return _error(
                f"no definition of {name} in the index — it may be a call, not a "
                f"definition: use search \"{name}\" to find where it appears."
            )
        row = rows[0]
        body = store.file_text(int(row["file_id"]))
        text = _symbol_body(body, int(row["line"]), budget, str(row["path"]))
        payload = {
            "symbol": row["name"],
            "kind": row["kind"],
            "line": int(row["line"]),
            "path": row["path"],
            "text": text,
            "truncated": text.endswith("…"),
        }
        others = []
        for other in rows[1:]:
            if _same_path(str(other["path"]), str(row["path"])):
                continue
            if str(other["path"]) not in others:
                others.append(str(other["path"]))
            if len(others) == 3:
                break
        if others:
            payload["also_in"] = others
        return _text(payload)

    def _guide(self, arguments: dict) -> dict:
        """What a search engine cannot guess, answered once.

        A model arriving at an unfamiliar index guesses the grammar wrong:
        it types a path as a filter, or searches `*.pdf` as text. One cheap
        call that states the covered folders, the kinds, the date span and a
        few worked queries removes most of that guesswork.
        """
        store = self._open()
        # The guide does not report OCR, seal, vector, recent-query or text
        # metrics. Avoid those unrelated scans and preserve the same canonical
        # counts and on-disk database size that Store.stats would supply.
        if store.sealed:
            stats = store.stats()
        else:
            stats = {
                "files": int(store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]),
                "chunks": int(store.conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]),
                "symbols": int(store.conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]),
                "db_bytes": store.path.stat().st_size if store.path.exists() else 0,
            }
        rules = read_index_rules(self.config.home)

        roots = []
        enabled_roots = [path for path, rule in list((rules.get("roots") or {}).items())[:6]
                         if rule.get("enabled", True)]
        compact = (not store.sealed and store._table_exists("dirs")
                   and not store._table_exists("files"))
        for path in enabled_roots:
            prefix = path.rstrip("\\/") + os.sep
            pattern = _like(prefix) + "%"
            if compact and "\x00" not in prefix and len(prefix) <= 4096:
                # A root prefix either fits entirely in the directory part,
                # or crosses into a legacy basename containing separators.
                # Count the first case by directory id. In the second, the
                # directory must itself be an escaped literal prefix of the
                # requested root; verify the complete canonical path as before.
                count = store.conn.execute(
                    "SELECT (SELECT COUNT(*) FROM files WHERE dir_id IN ("
                    "SELECT dir_id FROM dirs WHERE (path || '\\') LIKE ? ESCAPE '\\')) + "
                    "(SELECT COUNT(*) FROM files WHERE dir_id IN (SELECT dir_id FROM dirs WHERE "
                    "CASE WHEN length(path || '\\') < ? THEN ? LIKE "
                    "replace(replace(replace(path || '\\','\\','\\\\'),'%','\\%'),'_','\\_') || '%' "
                    "ESCAPE '\\' ELSE 0 END) AND path LIKE ? ESCAPE '\\')",
                    (pattern, len(prefix), prefix, pattern),
                ).fetchone()[0]
            else:
                count = store.conn.execute(
                    "SELECT COUNT(*) FROM files WHERE path LIKE ? ESCAPE '\\'", (pattern,),
                ).fetchone()[0]
            roots.append({"path": path, "files": int(count)})

        kinds = [
            {"kind": str(row["kind"]), "files": int(row["n"])}
            for row in store.conn.execute(
                "SELECT kind, COUNT(*) AS n FROM files GROUP BY kind ORDER BY n DESC LIMIT 6"
            )
        ]
        span = store.conn.execute("SELECT MIN(mtime) AS lo, MAX(mtime) AS hi FROM files").fetchone()

        # Ground the examples in what is actually here: the top non-code kind
        # is the one the agent is most likely to be asked about.
        top_kind = next((row["kind"] for row in kinds if row["kind"] != "code"), None)
        examples = [
            f'type:{top_kind} contract' if top_kind else "budget report",
            "in:Downloads modified:<7d",
            'content:"exact phrase" -draft',
            "name:report sort:newest",
        ]
        return _text({
            "files": int(stats.get("files", 0)),
            "chunks": int(stats.get("chunks", 0)),
            "symbols": int(stats.get("symbols", 0)),
            "db_mb": round(int(stats.get("db_bytes", 0)) / 1048576, 1),
            "span": [
                format_file_date(float(span["lo"]), date_only=True) if span["lo"] is not None else None,
                format_file_date(float(span["hi"]), date_only=True) if span["hi"] is not None else None,
            ],
            "roots": roots,
            "kinds": kinds,
            "grammar": [
                "type:pdf  ext:py,md  in:Downloads  path:src/",
                "name:report  content:\"exact phrase\"  re:\"^def \"",
                "modified:<7d  modified:>2025-01-01  size:>2mb",
                "-word excludes  sort:newest|name|largest  mode:exhaustive",
                "sym:parse_query finds a definition; plain phrasing works too",
            ],
            "examples": examples,
            "tips": [
                "For one fact call answer: it searches and reads in one step. "
                "search gives 5 hits a page, next_cursor for more; "
                "read_symbol reads one definition.",
                "Pass short_paths:true to replace long paths with f1/f2 IDs after "
                "a one-time map; pass those IDs as path arguments.",
                "Pass brief:true to project_map for 3-5 entities in a folder. "
                "max_chars refuses to dump an answer that is too long.",
                "A snippet appears only when the query matched inside the file; "
                "repeated boilerplate is shown once with same_as.",
            ],
        })

    def _file_outline(self, arguments: dict) -> dict:
        """Definitions with line numbers — the table of contents of one file.

        Reading a file to find out what is in it is the most expensive way to
        ask. The symbols table already holds the answer, so an agent can pick
        a definition and read only that.
        """
        path = self._resolve_path(arguments.get("path"))
        if not path:
            return _error("path is required")
        limit = max(5, min(int(arguments.get("limit") or 60), 200))
        store = self._open()
        row = store.get_file(path)
        if row is None:
            return _missing_file_error(store, path)
        symbols = store.conn.execute(
            "SELECT name, kind, line FROM symbols WHERE file_id = ? "
            "ORDER BY line LIMIT ?", (int(row["id"]), limit + 1),
        ).fetchall()
        payload = {
            "path": path,
            "bytes": int(row["size"]),
            "symbols": [
                {"name": str(item["name"]), "kind": str(item["kind"]), "line": int(item["line"])}
                for item in symbols[:limit]
            ],
            "truncated": len(symbols) > limit,
        }
        if not symbols:
            payload["hint"] = (
                f"no definitions recorded for this {row['kind']} file — "
                "use read_snippet, or search its text."
            )
        return _text(payload)

    def _project_map(self, arguments: dict) -> dict:
        """Directories with counts, not a listing of every path.

        `ls -R` on a real project is thousands of lines; the shape of it —
        which folders carry the code, which are vendor or assets, where the
        entry points are — is about forty. This reads the index, not the disk.
        """
        root = _path_arg(arguments.get("path"))
        if not root:
            return _error("path is required")
        depth = max(1, min(int(arguments.get("depth") or 1), 3))
        limit = max(5, min(int(arguments.get("max_entries") or 30), 100))
        store = self._open()

        prefix = root.rstrip("\\/") + os.sep
        # A prefix comparison, not LIKE: the old pattern escaped `_` and `%`
        # but did not declare ESCAPE, so a folder with an underscore in its
        # name silently produced an empty map. Backslashes need no escaping
        # when nothing is treated as a wildcard.
        cursor = store.conn.execute(
            "SELECT d.path AS dir, f.kind AS kind, COUNT(*) AS n, SUM(f.size) AS bytes "
            "FROM files f JOIN dirs d ON d.dir_id = f.dir_id "
            "WHERE d.path = ? COLLATE NOCASE "
            "OR substr(d.path, 1, ?) = ? COLLATE NOCASE GROUP BY d.dir_id, f.kind",
            (root, len(prefix), prefix),
        )

        buckets: dict[str, dict] = {}
        try:
            for row in cursor:
                relative = str(row["dir"])[len(root):].strip("\\/")
                parts = [part for part in re.split(r"[\\/]", relative) if part]
                key = "\\".join(parts[:depth]) if parts else "."
                bucket = buckets.setdefault(key, {"path": key, "files": 0, "bytes": 0, "kinds": {}})
                bucket["files"] += int(row["n"])
                bucket["bytes"] += int(row["bytes"] or 0)
                bucket["kinds"][row["kind"]] = bucket["kinds"].get(row["kind"], 0) + int(row["n"])
        finally:
            cursor.close()

        dirs = []
        # Only the returned prefix needs sorting/materializing, while the
        # complete bucket count preserves the truncation signal.
        keep = 3 if arguments.get("brief") else limit
        for bucket in heapq.nsmallest(keep, buckets.values(), key=lambda b: (-b["files"], b["path"])):
            kinds = sorted(bucket["kinds"].items(), key=lambda item: -item[1])[:3]
            dirs.append({
                "path": bucket["path"],
                "files": bucket["files"],
                "kb": int(bucket["bytes"] / 1024),
                "kinds": [kind for kind, _ in kinds],
            })

        if arguments.get("brief"):
            # Three to five entities answer "what lives here" better than a
            # file list. The same prefix comparison keeps folders with `_` or
            # `%` in their names working.
            entity_rows = store.conn.execute(
                "SELECT s.name AS name, s.kind AS kind, MIN(s.line) AS line, "
                "f.path AS path FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = ? COLLATE NOCASE "
                "OR substr(f.path, 1, ?) = ? COLLATE NOCASE "
                "GROUP BY lower(s.name) "
                "ORDER BY COUNT(DISTINCT f.id) DESC, MIN(s.line) LIMIT 5",
                (root, len(prefix), prefix),
            ).fetchall()
            entities = []
            for row in entity_rows:
                relative = str(row["path"])[len(root):].strip("\\/")
                entities.append({
                    "name": str(row["name"]),
                    "kind": str(row["kind"]),
                    "line": int(row["line"]),
                    "file": relative or str(row["path"]),
                })
            return _text({
                "root": root,
                "entities": entities,
                "dirs": dirs[:3],
                "truncated": len(buckets) > 3,
            })

        entry_cursor = store.conn.execute(
            "SELECT name, kind, size FROM files WHERE dir_id = "
            "(SELECT dir_id FROM dirs WHERE path = ?)",
            (root,),
        )
        entry_points = []
        try:
            for row in entry_cursor:
                if _looks_like_entry(str(row["name"])):
                    kb = int((row["size"] or 0) / 1024)
                    if len(entry_points) < 8:
                        entry_points.append({"name": row["name"], "kb": kb})
        finally:
            entry_cursor.close()
        return _text({
            "root": root,
            "dirs": dirs[:limit],
            "truncated": len(buckets) > limit,
            "entry_points": entry_points,
        })

    def _regex_search(self, arguments: dict) -> dict:
        pattern = str(arguments.get("pattern") or "")
        if not pattern:
            return _error("pattern is required")
        size = max(1, min(int(arguments.get("page_size") or DEFAULT_PAGE), MAX_PAGE))
        offset = _decode_cursor(arguments.get("cursor"))
        try:
            re.compile(pattern)
        except re.error as exc:
            return _error(f"bad pattern: {exc}")

        store = self._open()
        rows = store.regex_chunks(pattern, offset + size + 1)
        window = rows[offset:offset + size]
        return _text({
            "pattern": pattern,
            "next_cursor": _encode_cursor(offset + size) if len(rows) > offset + size else None,
            "hits": [
                {
                    "path": row["path"],
                    "snippet": _snippet(row["text"] or "", 120),
                }
                for row in window
            ],
        })

    def _similar_images(self, arguments: dict) -> dict:
        from .search import similar_images

        path = self._resolve_path(arguments.get("path"))
        size = max(1, min(int(arguments.get("page_size") or 10), 30))
        offset = _decode_cursor(arguments.get("cursor"))
        if not path:
            return _error("path is required")
        store = self._open()
        row = store.get_file(path)
        if row is None:
            return _missing_file_error(store, path)
        # One extra hit detects the next page; the ranking is stable, so
        # slicing a wider prefix is a correct page of it.
        hits = similar_images(store, None, int(row["id"]), limit=offset + size + 1)
        window = hits[offset:offset + size]
        next_offset = offset + size if len(hits) > offset + size else None
        return _text({
            "path": path,
            "next_cursor": _encode_cursor(next_offset) if next_offset is not None else None,
            "hits": [
                {"path": hit.path, "width": hit.width, "height": hit.height}
                for hit in window
            ],
        })

    def _open_file(self, arguments: dict) -> dict:
        """Acting tool: only on a path that is actually in the index."""
        from .launcher import open_target

        path = self._resolve_path(arguments.get("path"))
        if not path:
            return _error("path is required")
        # An indexed file is not automatically safe to execute: .bat/.cmd/.exe
        # and shortcuts would run arbitrary content from a tool call. The
        # explicit `open` tool stays available for documents and folders.
        suffix = Path(path).suffix.lower()
        if suffix in {".bat", ".cmd", ".exe", ".msi", ".scr", ".ps1", ".vbs",
                      ".js", ".jar", ".lnk", ".url", ".reg", ".hta"}:
            return _error(f"refusing to launch an executable file: {path}")
        store = self._open()
        if store.get_file(path) is None:
            return _error(f"not in the index: {path}")
        return _text({"path": path, "opened": open_target(path)})

    def _tag_file(self, arguments: dict) -> dict:
        """Write a tag through the same store the UI writes through."""
        path = self._resolve_path(arguments.get("path"))
        tag = str(arguments.get("tag") or "").strip()
        if not path or not tag:
            return _error("path and tag are required")
        store = self._open()
        row = store.get_file(path)
        if row is None:
            return _missing_file_error(store, path)
        # The MCP store is read-only by design; tagging reopens the same
        # database for writing for this one bounded operation.
        from .store import Store

        embedder = get_embedder("auto", self.config.model_dir)
        writable = Store(
            self.db_path, embedder.name, embedder.dim,
            vector_backend=self.config.vector_backend,
        )
        try:
            removed = bool(arguments.get("remove"))
            result = writable.set_tag(int(row["id"]), tag, on=not removed)
            writable.commit()
        finally:
            writable.close()
        return _text({"path": path, "tag": tag, "removed": removed, "result": result})

    def _summarize_recent(self, arguments: dict) -> dict:
        """Recent files + screen memory, bounded to fit an agent's context."""
        days = max(1, min(int(arguments.get("days") or 7), 365))
        limit = max(1, min(int(arguments.get("limit") or 10), 50))
        store = self._open()
        cutoff = time.time() - days * 86400
        rows = store.conn.execute(
            "SELECT path, name, mtime FROM files WHERE mtime >= ? "
            "ORDER BY mtime DESC LIMIT ?",
            (cutoff, limit),
        ).fetchall()
        files = [
            {"path": row["path"],
             "modified": format_file_date(float(row["mtime"]), date_only=True)}
            for row in rows
        ]
        screen: list[dict] = []
        try:
            from .screen_memory import ScreenMemory

            screen_path = self.config.home / "screen-memory.db"
            if screen_path.exists():
                screen = ScreenMemory(self.config.home).recent(days=days, limit=limit)
        except Exception:
            screen = []  # screen memory is optional; file index still answers
        return _text({"days": days, "files": files, "screen_memory": screen})

    # ----------------------------------------------------------------- loop

    def run(self) -> int:
        # JSON-RPC text is UTF-8 on every platform; an OEM codepage on Windows
        # turned Cyrillic queries into mojibake before json.loads ever saw them.
        try:
            sys.stdin.reconfigure(encoding="utf-8")
        except (AttributeError, OSError, ValueError):
            pass
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                print(json.dumps({
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "parse error"},
                }), flush=True)
                continue

            # A JSON-RPC batch is an array of requests; answer with an array
            # of responses in the same order (notifications produce none).
            batch = isinstance(request, list)
            if batch and not request:
                print(json.dumps({"jsonrpc": "2.0", "id": None,
                                  "error": {"code": -32600, "message": "invalid request"}}), flush=True)
                continue
            items = request if batch else [request]
            responses = []
            for item in items:
                if not isinstance(item, dict):
                    responses.append({
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "invalid request"},
                    })
                    continue
                try:
                    response = self.handle(item)
                except Exception as exc:  # one broken tool must not kill stdio
                    response = {
                        "jsonrpc": "2.0", "id": item.get("id"),
                        "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"},
                    }
                if response is not None:
                    responses.append(response)
            if batch and responses:
                print(json.dumps(responses, ensure_ascii=False), flush=True)
            else:
                for response in responses:
                    print(json.dumps(response, ensure_ascii=False), flush=True)

        if self._store is not None:
            self._store.close()
        return 0


def _version() -> str:
    """One source of truth: core.__version__, not a second literal."""
    return __version__


def serve(db_path: Path, config: IndexConfig) -> int:
    return McpServer(db_path, config).run()
