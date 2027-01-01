"""The personal layer: pins, saved searches and the personal dictionary.

Three things kensaku has that a search engine does not get for free, and the
three things that make a switch expensive if they do not come along: the files
you keep on the empty screen, the queries you run every week, and the words you
type instead of the ones the files contain.

They live in the same SQLite file as the index, in `pins`, `saved` and `aliases`,
which means they travel with a backup, they are readable with any SQLite client,
and they never leave the machine. That is the whole argument against a cloud
favourites list, and it is also why `autofind import kensaku` can move them over
in one step instead of asking anyone to retype them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .query import tokenize
from .store import Store

# A dictionary with a hundred entries is a dictionary nobody reads. Expansion is
# capped so a pathological alias (`a → a b`) cannot grow a query without bound.
MAX_EXPANSIONS = 8
MAX_EXPANDED_CHARS = 600
# Python's Unicode IGNORECASE also equates these four characters with
# ASCII letters. Casefold may admit false positives, but this mapping
# ensures the conservative ASCII substring probe cannot reject a match.
_ASCII_CASE_EQUIVALENTS = str.maketrans({"\u0130": "i", "\u0131": "i", "\u017f": "s", "\u212a": "k"})


def _alias_ascii_probe(text: str) -> str:
    return text.lower() if text.isascii() else text.translate(_ASCII_CASE_EQUIVALENTS).casefold()


@dataclass(frozen=True, slots=True)
class Applied:
    """One alias that actually fired, for the chip row."""

    alias: str
    expand: str

    def as_dict(self) -> dict:
        return {
            "kind": "alias",
            "value": f"{self.alias} → {self.expand}",
            "label": f"{self.alias} → {self.expand}",
            "raw": self.alias,
            "source": self.alias,
        }


def expand_aliases(store: Store, text: str) -> tuple[str, list[Applied]]:
    """Replace dictionary words with what they stand for.

    Whole words only, case-insensitively, and never inside a `key:value` pair:
    `type:cv` is a filter for `.cv` files, not a request to expand `cv`. The
    replacement is a plain substitution into the query, which is what makes the
    result explainable — the chips row shows exactly what was replaced.
    """
    table = store.aliases()
    if not table or not text:
        return text, []

    applied: list[Applied] = []
    out = text
    probe = _alias_ascii_probe(out) if len(table) >= 32 else None
    for alias, expand in sorted(table.items(), key=lambda item: -len(item[0])):
        if len(applied) >= MAX_EXPANSIONS:
            break
        if probe is not None and alias.isascii() and alias.lower() not in probe:
            continue
        # `(?<![\w:-])` keeps the alias out of `type:cv` and `re:cv`; the
        # trailing guard keeps `cv` from firing inside `cvs`.
        pattern = re.compile(rf"(?<![\w:-]){re.escape(alias)}(?![\w-])", re.IGNORECASE)
        if not pattern.search(out):
            continue
        # Protect the full raw span of key:value and regex tokens, not just
        # their first word. Quoted paths, comma-separated types, and escaped
        # regexes can otherwise be silently changed by an unrelated alias.
        protected = [token.span for token in tokenize(out) if token.kind in {"key", "regex"}]
        changed = False

        def replacement(
            match: re.Match[str], value: str = expand,
            spans: list[tuple[int, int]] = protected,
        ) -> str:
            nonlocal changed
            if any(start < match.end() and match.start() < end for start, end in spans):
                return match.group()
            changed = True
            return value  # callable emits backslashes literally

        out = pattern.sub(replacement, out)
        if not changed:
            continue
        applied.append(Applied(alias, expand))
        if len(out) > MAX_EXPANDED_CHARS:
            break
        if probe is not None:
            probe = _alias_ascii_probe(out)
    return out, applied


def pin(store: Store, file_id: int, pinned: bool = True) -> bool:
    """Pin or unpin one file. Returns the resulting state."""
    return store.set_pin(file_id, pinned)


def toggle_pin(store: Store, file_id: int) -> bool:
    return store.set_pin(file_id, file_id not in store.pinned_ids())


def _normalize_query_whitespace(text: str) -> str:
    """Collapse separators, never the literal contents of a query token."""
    parts: list[str] = []
    pos = 0
    for token in tokenize(text):
        start, end = token.span
        parts.append(re.sub(r"\s+", " ", text[pos:start]))
        parts.append(text[start:end])
        pos = end
    parts.append(re.sub(r"\s+", " ", text[pos:]))
    return "".join(parts).strip()


def save(store: Store, query: str, label: str = "") -> dict:
    """Remember a query. Saving the same one twice is a rename, not a duplicate."""
    query = _normalize_query_whitespace(query)
    if not query:
        raise ValueError("empty query")
    saved_id = store.save_search(query, label or query)
    store.commit()
    return {"id": saved_id, "query": query, "label": label or query}


def drop(store: Store, saved_id: int) -> bool:
    gone = store.drop_search(saved_id)
    store.commit()
    return gone


def teach(store: Store, alias: str, expand: str) -> dict:
    """Add or replace one dictionary entry."""
    alias = alias.strip().lower()
    expand = _normalize_query_whitespace(expand)
    if not alias or not expand:
        raise ValueError("alias and expansion are both required")
    if " " in alias:
        raise ValueError("an alias is one word")
    store.set_alias(alias, expand)
    store.commit()
    return {"alias": alias, "expand": expand}


def forget(store: Store, alias: str) -> bool:
    gone = store.drop_alias(alias.strip().lower())
    store.commit()
    return gone
