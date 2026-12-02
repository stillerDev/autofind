"""CJK-aware indexing helpers.

SQLite's unicode61 tokenizer splits on whitespace and punctuation, and Chinese,
Japanese and unspaced Korean have neither inside a sentence. A run like 数据库
索引 becomes ONE token, and a query for 索引 then matches nothing. The fix is
the classic CJK bigram: at index time each contiguous CJK run is rewritten as
space-separated overlapping pairs (`数据库索引` -> `数据 据库 库索 索引`), and
at query time a run becomes a phrase of the same pairs, so adjacency — the only
thing bigrams preserve — is checked by FTS5 itself.

Only the full-text index sees the transformed text: since schema v9 the
bigrams are written into the single contentless FTS table alongside the latin
words, so there is no separate CJK copy of the corpus. The stored document text
and every snippet stay exactly as written.
"""

from __future__ import annotations

import re

# Han (incl. ext-A and compatibility), kana, hangul syllables and jamo. CJK
# punctuation is deliberately left out: unicode61 already breaks tokens there.
CJK_RE = re.compile(
    "[\u1100-\u11ff\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    "\uac00-\ud7af\u3130-\u318f]+"
)


def has_cjk(text: str) -> bool:
    return CJK_RE.search(text) is not None


def cjk_bigrams(text: str) -> str:
    """Index-side form: every CJK run rewritten as overlapping bigrams.

    A single character has no pair; it is kept as its own token so one-char
    queries still have something to find. Each run is padded with spaces so a
    latin neighbour (`CUDA数据库`) cannot swallow the first bigram into one
    unicode61 token.
    """
    # Pure-ASCII text cannot contain a CJK run. `isascii` is a C-level flag and
    # skips the regex scan for the bulk of a typical corpus (code, English
    # prose), which measured as ~10% of indexing wall time.
    if text.isascii() or not CJK_RE.search(text):
        return text

    def run(match: re.Match) -> str:
        run_text = match.group(0)
        if len(run_text) == 1:
            return f" {run_text} "
        return " " + " ".join(run_text[i : i + 2] for i in range(len(run_text) - 1)) + " "

    # The padding spaces are the point: without them `CUDA数据库` stays one
    # unicode61 token and a 数据 phrase can never match inside it. Double
    # spaces are harmless to FTS.
    return re.sub(r"  +", " ", CJK_RE.sub(run, text)).strip()


# Russian inflection as feature #1 against AnyTXT (plan 1.3). A suffix table
# is enough to bridge the common cases a person actually types: the document
# says "договора", the query says "договор". Deliberately small and regular —
# a full morphological dictionary would add tens of MB to a tool whose whole
# selling point is a cold start under two seconds.
_RU_SUFFIXES = (
    "ами", "ями", "ов", "ев", "ий", "ый", "ая", "ое", "ые",
    "ой", "ей", "ом", "ем", "у", "ю", "а", "я", "ы", "и", "е", "ь",
)


def morph_variants(word: str) -> list[str]:
    """Case/inflection variants of one Russian word for query expansion.

    The base form and every stripped-suffix form are returned; the caller
    expands a query with these before FTS. English and CJK words pass through
    unchanged (lowercased), so the helper is safe on mixed queries.
    """
    base = word.strip().lower()
    if not base:
        return []
    if not any("\u0400" <= ch <= "\u04ff" for ch in base):
        return [base]
    variants = [base]
    for suffix in _RU_SUFFIXES:
        if len(base) > len(suffix) + 2 and base.endswith(suffix):
            stem = base[: -len(suffix)]
            if stem not in variants:
                variants.append(stem)
    # The reverse direction matters more for queries: a person typing the
    # dictionary form ("договор") expects a document saying "договора" to hit.
    # Inflect the base itself with the common endings, not just strip them.
    for suffix in ("а", "ы", "у", "ом", "е", "ов", "ам", "ами"):
        form = base + suffix
        if form not in variants:
            variants.append(form)
    return variants


def cjk_query_phrase(run: str) -> str | None:
    """Query-side phrase for one CJK run, or None for a single character.

    `数据库索引` -> `"数据 据库 库索 索引"`: an FTS5 phrase over the same
    bigrams the index stored, which enforces the original character order.
    """
    if len(run) < 2:
        return None
    return " ".join(run[i : i + 2] for i in range(len(run) - 1))
