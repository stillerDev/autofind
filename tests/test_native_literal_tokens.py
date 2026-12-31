"""Native dense multi-token nomination preserves the regex sets and tie order."""

import os
import random
import re
from unittest.mock import patch

import numpy as np
import pytest

from core import nameindex, native_fuzzy


def _packed(records):
    offsets = np.array([0, *list(np.cumsum([len(x) + 1 for x in records]))], dtype=np.int64)
    blob = np.frombuffer(b"\x00".join(records) + b"\x00", dtype=np.uint8)
    return blob, offsets


def test_native_literal_byte_positions_match_regex():
    if native_fuzzy._load_literal() is None:
        pytest.skip("optional Windows DLL missing")
    rng = random.Random(127)
    tokens = [b"abc", b"xx", "отчет".encode(), b"\xed\xa0\x80", b"\\0", b"0", b"[x]"]
    records = [
        b"", b"abcabc", b"x\x00abc", b"abc\x00abc", b"xxxx", b"abc",
        "отчет".encode(), b"\xed\xa0\x80", b"\\0", b"[x]", b"\x00",
    ]
    for _ in range(6000):
        records.append(b"".join(rng.choices([*tokens, b"z", b"\x00", b"/"], k=rng.randrange(0, 10))))
    blob, offsets = _packed(records)
    for token in [*tokens, b"missing", b"ab", b"cabc", b"x\x00a"]:
        expected = nameindex.NameIndex._literal_positions(re.finditer(re.escape(token), memoryview(blob)), offsets)
        actual = native_fuzzy.literal_positions(blob, offsets, token)
        if b"\x00" in token:
            assert actual is None
        else:
            assert actual == expected
            assert list(actual) == list(expected)  # set insertion/tie order
    assert native_fuzzy.literal_positions(blob, offsets.astype(np.int32), b"abc") is None
    malformed = offsets.copy()
    malformed[10] = -1
    assert native_fuzzy.literal_positions(blob, malformed, b"abc") is None
    damaged = blob.copy()
    damaged[int(offsets[3]) - 1] = 65
    assert native_fuzzy.literal_positions(damaged, offsets, b"abc") is None


def test_native_multitoken_search_parity_and_fallback():
    names = [
        f"invoice_project-{i}" if i % 3 == 0 else
        f"отчет_проект-{i}" if i % 3 == 1 else f"browser_extension-{i}"
        for i in range(33000)
    ]
    paths = [f"C:/project/catalog{i % 7}/{name}.txt" for i, name in enumerate(names)]
    rows = [
        {"id": i + 1, "path": path, "name": name + ".txt",
         "char_mask": 0, "kind": "text", "size": 1, "mtime": 1}
        for i, (name, path) in enumerate(zip(names, paths))
    ]
    index = nameindex.NameIndex.from_rows(rows)
    queries = ["invoice project", "project catalog", "project project",
               "отчет проект", "browser extension", "invoice 1027",
               "invoice missing", "missing project", "project\x00 catalog"]
    with patch.dict(os.environ, {"AUTOFIND_NATIVE_FUZZY": "0"}):
        with patch.object(native_fuzzy, "literal_positions", side_effect=AssertionError("disabled native called")):
            expected = [index.search(q, 200) for q in queries]
    with patch.dict(os.environ, {"AUTOFIND_NATIVE_FUZZY": "1"}):
        with patch.object(native_fuzzy, "_load_literal", return_value=None):
            assert [index.search(q, 200) for q in queries] == expected
        if native_fuzzy._load_literal() is None:
            pytest.skip("optional Windows DLL missing")
        with patch.object(native_fuzzy, "literal_positions", wraps=native_fuzzy.literal_positions) as scan:
            assert [index.search(q, 200) for q in queries] == expected
            assert scan.call_count > 0
