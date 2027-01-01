"""EPUB normal single spaces need no replacement; changed runs remain exact."""
from __future__ import annotations

import random
import re
from unittest.mock import patch

from core.extract import office


def _reference(blob):
    text = blob.decode("utf-8", errors="replace")
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    # The reference performs one pass over named XML entities, preserving
    # escaped visible reference text; horizontal whitespace always uses regex.
    entities = {"&nbsp;": " ", "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&apos;": "'"}
    text = re.sub(r"&(?:nbsp|amp|lt|gt|quot|apos);", lambda match: entities[match.group()], text)
    return re.sub(r"[ \t]+", " ", text)


def test_exact_sparse_spaces_tabs_newlines_and_entities():
    values = [b"ordinary words", b"single\ttab", b"multiple  spaces\t\tand\nline",
              b"<p>Some &amp;lt; markup &nbsp; and &quot; text</p>",
              b"<style>ignore  this</style><p>visible</p>",
              b"<script>ignore\nthis</script>", b"bad \xff UTF8",
              "unicode \u00a0 space \u2003 and \u2028 separator".encode()]
    rng = random.Random(78)
    values.extend("".join(rng.choices("abc &;<>\t \n\r\x0b\u00a0\u2003\u0410", k=rng.randrange(200))).encode()
                  for _ in range(2000))
    for blob in values:
        assert office._strip_markup(blob) == _reference(blob)


def test_only_unchanged_whitespace_bypasses_regex():
    with patch.object(office.re, "sub", wraps=re.sub) as substitute:
        assert office._strip_markup(b"<p>ordinary text</p>\n") == " ordinary text \n"
        assert substitute.call_count == 2
        assert office._strip_markup(b"<p>multiple  spaces\ttab</p>") == " multiple spaces tab "
        assert substitute.call_count == 5
