"""Multi-token counts must preserve every legacy candidate, score and tie."""
from __future__ import annotations

import re
from unittest.mock import patch

from core import nameindex


def reference(index, tokens, limit):
    names = memoryview(index.blob)
    paths = memoryview(index.path_lower_array)
    name_hits = []
    path_hits = []
    matched = None
    for token in tokens:
        if len(token) < 2:
            return []
        pattern = re.compile(re.escape(token.encode("utf-8", "surrogatepass")))
        a = index._literal_positions(pattern.finditer(names), index.offsets)
        b = index._literal_positions(pattern.finditer(paths), index.path_lower_offsets)
        name_hits.append(a)
        path_hits.append(b)
        union = a | b
        matched = union if matched is None else matched & union
        if not matched:
            return []
    scored = []
    for position in matched:
        score = 200.0 if all(position in hits for hits in name_hits) else 170.0
        score += sum(6.0 for hits in name_hits if position in hits)
        score += sum(2.0 for hits in path_hits if position in hits)
        scored.append((int(index.ids[position]), score))
    scored.sort(key=lambda item: -item[1])
    return scored[:limit]


def test_compact_multitoken_order_including_directory_only_and_repeated_tokens():
    rows = []
    names = ("invoice_project", "invoice_invoice", "report",
             "\u041E\u0442\u0447\u0435\u0442_\u041F\u0440\u043E\u0435\u043A\u0442",
             "browser_extension", "report_invoice_project")
    for i in range(6000):
        name = f"{names[i % len(names)]}_{i // len(names)}.txt"
        # Deliberately include rows where metadata name differs from the path
        # component, to prevent any naive inference that a name hit is a path hit.
        base = "other.txt" if i % 11 == 0 else name
        d = "project/catalog/alpha/beta/gamma" if i % 7 else "archive"
        rows.append({"id": i * 7 + 1, "path": f"C:/synthetic/{d}/{base}",
                     "name": name, "char_mask": 0, "kind": "text", "size": 1, "mtime": i})
    idx = nameindex.NameIndex.from_rows(rows)
    queries = (
        "invoice project", "invoice invoice", "project catalog", "project catalog alpha beta gamma",
        "project catalog alpha beta gamma report", "browser extension",
        "\u043e\u0442\u0447\u0435\u0442 \u043f\u0440\u043e\u0435\u043a\u0442",
        "invoice missing", "a project", "missing other",
    )
    for q in queries:
        for limit in (1, 7, 50, 9000):
            expected = reference(idx, q.split(), limit)
            assert idx._all_tokens(q.split(), limit) == expected
            with patch.object(nameindex.NameIndex, "_all_tokens", reference):
                expected_search = idx.search(q, limit)
            assert idx.search(q, limit) == expected_search



def test_dense_ascii_name_tokens_preserve_overlap_and_set_order(monkeypatch):
    monkeypatch.setenv("AUTOFIND_NATIVE_FUZZY", "0")
    names = ("invoice_project", "invoice_invoice", "ababa-report", "ababa",
             "x\x00invoice", "\ud800invoice", "\u043e\u0442\u0447\u0435\u0442", "catalog", "report")
    rows = []
    for i in range(33000):
        name = f"{names[i % len(names)]}-{i % 7}.txt"
        base = "other.txt" if i % 11 == 0 else name
        directory = "project/catalog/aba" if i % 7 else "archive/invoice"
        rows.append({"id": i * 7 + 1, "path": f"C:/synthetic/{directory}/{base}",
                     "name": name, "char_mask": 1, "kind": "text", "size": 1, "mtime": i})
    idx = nameindex.NameIndex.from_rows(rows)
    queries = (
        "invoice project", "invoice invoice", "aba report", "aba aba", "invoice catalog report",
        "project catalog", "\u043e\u0442\u0447\u0435\u0442 invoice", "invoice 0000",
        "invoice missing", "x\x00invoice project", "invoice \ud800invoice",
    )
    assert idx._ascii_literal_starts("invoice", b"invoice") is not None
    for q in queries:
        for limit in (1, 200, 40000):
            expected = reference(idx, q.split(), limit)
            with patch.object(nameindex.NameIndex, "_ascii_literal_starts", wraps=idx._ascii_literal_starts) as pivot:
                actual = idx._all_tokens(q.split(), limit)
            assert actual == expected
            if q == "invoice project":
                assert pivot.called
