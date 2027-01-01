"""Opt-in scope acceleration: exact path predicates and lexical top-k."""

from pathlib import Path
from unittest.mock import patch

import numpy as np

from core import nameindex, search
from core.bm25 import InRamBM25
from core.embed import HashingEmbedder
from core.search import build_match_query, hybrid_search, scoped_file_ids, search_page
from core.store import Store


def test_sorted_positions_equivalent_and_bounded(monkeypatch):
    monkeypatch.setattr(nameindex, "_SCOPE_PACK_MIN_FILES", 1)
    paths = [
        r"C:\Docs\Ä.txt",
        "C:/Docs/a.txt",
        r"C:\DocsOld\a.txt",
        r"C:\документы\ёж.txt",
        r"C:\Docs",
        "relative/file.txt",
        "相対/資料.txt",
        "C:/Docs/a.txt",
    ]
    paths += [rf"C:\folder{i % 9}\file{i}.txt" for i in range(600)]
    rows = [
        {"id": i, "path": path, "name": path.split("/")[-1], "char_mask": 0, "kind": "text", "size": 1, "mtime": 1}
        for i, path in enumerate(paths, 1)
    ]
    index = nameindex.NameIndex.from_rows(rows)
    cases = [
        [],
        [""],
        ["c:"],
        [r"c:\docs"],
        ["c:/docs"],
        [r"c:\docs\ä.txt"],
        [r"c:\документы"],
        ["相対"],
        ["relative"],
        ["docs"],
        ["missing"],
        [r"c:\folder1", r"c:\folder1\file1.txt", r"c:\folder2"],
        [r"c:\folder1"] * 1000,
    ]
    for case in cases:
        monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "0")
        expected = index.scope_positions(case).tolist()
        monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
        assert index.scope_positions(case).tolist() == expected
    assert index._scope_order.nbytes == len(paths) * 4
    monkeypatch.setattr(nameindex, "SCOPE_ORDER_BUILD_BUDGET", 0)
    assert index._ordered_scope_positions([r"c:\docs"]) is None
    assert index.scope_positions([r"c:\docs"]).tolist() == [0, 4]


def test_generation_after_rename_update_delete(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    old = str(tmp_path / "old" / "old.txt")
    new = str(tmp_path / "new" / "new.txt")
    with Store(db, e.name, e.dim) as writer:
        fid = writer.upsert_file(old, 10, 1, "same", "text")
        for i in range(520):
            writer.upsert_file(str(tmp_path / "other" / f"{i}.txt"), 10, 1, str(i), "text")
        writer.commit()
        with Store(db, e.name, e.dim, readonly=True) as reader:
            assert scoped_file_ids(reader, [str(Path(old).parent).upper() + "\\"]) == {fid}
            old_index = nameindex.load(reader)
            assert old_index._scope_order is not None
            assert writer.relocate_stale("same", new) == fid
            writer.commit()
            assert scoped_file_ids(reader, [str(Path(old).parent)]) == set()
            assert scoped_file_ids(reader, [str(Path(new).parent)]) == {fid}
            assert nameindex.load(reader) is not old_index
            writer.upsert_file(new, 23, 1, "changed", "text")
            writer.commit()
            assert scoped_file_ids(reader, [new]) == {fid}
            writer.drop_file(fid)
            writer.commit()
            assert scoped_file_ids(reader, [new]) == set()
    nameindex.NAME_CACHE.clear()


def test_ram_scoped_top_k_matches_all_score_oracle():
    rows = [
        (i, "invoice " * (1 + i % 9) + "project " + ("filler " * (i % 6))) for i in range(1, 1001)
    ]
    index = InRamBM25.build(rows)
    allowed = [*list(range(901, 1001)), 3, 4, 5]
    for query in ("invoice", "project", "invoice project", "invo"):
        all_scores = index.search(query, len(rows))
        oracle = sorted((r for r in all_scores if r[0] in allowed), key=lambda r: (-r[1], r[0]))[
            :20
        ]
        assert index.search(query, 20, allowed_chunks=allowed) == oracle
    assert index.search("invoice", 20, allowed_chunks=[]) == []


def test_fts_scope_topk_and_full_hybrid_parity_with_exhaustive(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        outside = tmp_path / "outside"
        inside = tmp_path / "inside"
        deeper = inside / "deeper"
        wanted = set()
        for i in range(620):
            directory = outside if i < 600 else deeper if i < 610 else inside
            fid = store.upsert_file(str(directory / f"doc{i}.txt"), 20, 1, str(i), "text")
            # Strong outside matches crowd the global pool. Two chunks per file.
            store.replace_chunks(
                fid, ["invoice " * (10 if i < 600 else 1), "invoice project"], None
            )
            if i >= 600:
                wanted.add(fid)
        store.commit()
        match = build_match_query("invoice")
        assert match
        scope = scoped_file_ids(store, [str(inside)])
        assert scope == wanted
        allowed = set(store.scoped_chunk_ids(scope))
        all_rows = store.bm25(match, 2000)
        oracle = sorted((r for r in all_rows if r[0] in allowed), key=lambda r: (r[1], r[0]))[:20]
        assert store.bm25_scoped(match, 20, scope) == oracle
        query = f'invoice in:"{inside}" in:"{deeper}"'
        page = search_page(store, e, query, limit=20, group=False)
        assert page.total == 10 and page.facets == {"text": 10}
        assert all(Path(h.path).parent == deeper for h in page.hits)
        assert all("bm25" in h.channels for h in page.hits)
        lexical = hybrid_search(store, e, query, channels=("bm25",), limit=20)
        exhaustive = hybrid_search(
            store, e, query + " mode:exhaustive", channels=("bm25",), limit=20
        )
        assert {h.file_id for h in lexical} == {h.file_id for h in exhaustive}
        assert (
            search_page(store, e, f'invoice in:"{inside}" in:"{outside}"', group=False).total == 0
        )
    nameindex.NAME_CACHE.clear()


def test_sealed_without_key_does_not_read_or_publish_name_sidecar(tmp_path, monkeypatch):
    from core import vault

    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    db = tmp_path / "index.db"
    e = HashingEmbedder()
    filename = str(tmp_path / "doc.txt")
    try:
        vault.install(None)
        with Store(db, e.name, e.dim) as store:
            fid = store.upsert_file(filename, 10, 1, "digest", "text")
            store.replace_chunks(fid, ["secret document"], None)
            store.commit()
            assert scoped_file_ids(store, [filename]) == {fid}
            assert list(tmp_path.glob("index.db.nameidx*"))
            nameindex.NAME_CACHE.clear()
            vault.install(vault.Vault(b"v" * 32))
            store.seal_index()
            assert not list(tmp_path.glob("index.db.nameidx*"))
        vault.install(None)
        with Store(db, e.name, e.dim, readonly=True) as reader:
            assert reader.sealed
            with patch.object(
                nameindex, "_load_sidecar", side_effect=AssertionError("sealed sidecar read")
            ):
                assert scoped_file_ids(reader, [filename]) == {fid}
            assert not list(tmp_path.glob("index.db.nameidx*"))
    finally:
        nameindex.NAME_CACHE.clear()
        vault.install(None)

def test_negative_scope_boundary_matches_canonical_path_strings():
    paths = [
        "C:/Docs", "C:/Docs/a.txt", "C:/DocsOld/a.txt", "C:/DocsOther",
        "C:/other/C:/Docs/inner.txt", "C:\\Docs\\a.txt",
        "C:/DOCS/\u0130stanbul.txt", "C:/Docs\x00", "C:/Docs\x00junk",
        "C:/Docs\x00junk/a.txt", "C:/\u039f\u03a3/a.txt",
        "relative/file.txt", "relative-old/file.txt", "relative",
    ] * 48
    rows = [
        {"id": i, "path": path, "name": path.rsplit("/", 1)[-1],
         "char_mask": 0, "kind": "text", "size": 1, "mtime": 1}
        for i, path in enumerate(paths, 1)
    ]
    index = nameindex.NameIndex.from_rows(rows)
    cases = [
        ["C:/Docs"], ["C:/DOCS/"], ["C:\\Docs\\"], ["C:/Docs/a.txt"],
        ["C:/Docs", "relative"], ["C:/Docs\x00junk"], ["C:/Docs\x00"],
        ["C:/\u03bf\u03c2"], ["C:/DocsOld", "relative"], ["/", "\\", ""],
        ["missing"], ["x" * 5000], ["C:/Docs"] * 9,
    ]
    for prefixes in cases:
        for selected in (np.arange(len(paths)), np.arange(10), np.arange(0, len(paths), 3)):
            matched = np.zeros(len(paths), dtype=bool)
            matched[selected] = True
            expected = matched.copy()
            for row in selected:
                path = index.path(row).lower()
                for prefix in prefixes:
                    prefix = prefix.lower().rstrip("\\/")
                    if prefix and (path == prefix or (
                        path.startswith(prefix) and path[len(prefix)] in "\\/"
                    )):
                        expected[row] = False
            search._exclude_directory_scopes(index, matched, prefixes)
            assert np.array_equal(matched, expected), prefixes
    assert index._paths_view is None


def test_negative_scope_compact_page_parity_and_invalidation(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_BOUNDED_NAME_MEMORY", "1")
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    excluded = tmp_path / "archive"
    sibling = tmp_path / "archive-old"
    included = tmp_path / "work"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        ids = []
        for i in range(900):
            directory = (excluded, sibling, included)[i % 3]
            kind = "text" if i % 4 else "code"
            ids.append(w.upsert_file(str(directory / f"report{i}.txt"),
                                     100 + i % 9, 1700000000 + i % 31, f"h{i}", kind))
        w.commit()
        with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
            queries = [
                f'-in:"{excluded}"', f'-in:"{str(excluded).upper()}"',
                f'-in:"{excluded}" -in:"{included}"',
                f'in:"{sibling}" -in:"{excluded}"',
                f'-in:"{excluded}" modified:>2020-01-01',
                f'-in:"{excluded}" size:>103b type:text -path:report1',
                '-in:"/"',
            ]
            for q in queries:
                for sort in ("name", "newest", "oldest", "largest"):
                    for group, offset in ((True, 0), (True, 550), (False, 50)):
                        kwargs = {"group": group, "offset": offset, "limit": 17, "sort": sort}
                        with patch.object(search, "_simple_index_filters", return_value=False):
                            expected = search.search_page(r, e, q, **kwargs)
                        assert search.search_page(r, e, q, **kwargs) == expected
            first = search.search_page(r, e, f'-in:"{excluded}"', limit=900, group=False)
            assert first.total == 600 and ids[0] not in {h.file_id for h in first.hits}
            assert w.relocate_stale("h0", str(included / "moved.txt")) == ids[0]
            w.commit()
            second = search.search_page(r, e, f'-in:"{excluded}"', limit=900, group=False)
            assert second.total == 601 and ids[0] in {h.file_id for h in second.hits}
    nameindex.NAME_CACHE.clear()


def test_packed_scope_order_exact_arbitrary_byte_keys(monkeypatch):
    rng = np.random.default_rng(2027)
    monkeypatch.setattr(nameindex, "_SCOPE_PACK_MIN_FILES", 1)
    monkeypatch.setattr(nameindex, "_SCOPE_PACK_TILE_BYTES", 53)

    def compare(paths):
        blob = np.frombuffer(b"".join(path + b"\x00" for path in paths), dtype=np.uint8)
        offsets = np.r_[0, np.cumsum([len(path) + 1 for path in paths])].astype(np.int64)
        actual = nameindex._packed_scope_order(blob, offsets)
        assert actual is not None
        assert actual.dtype == np.int32
        assert actual.tolist() == sorted(range(len(paths)), key=paths.__getitem__)
        return blob, offsets

    # Padded keys can collide when one path has extra literal NUL bytes.
    paths = [b"", b"a", b"a\x00", b"a\x00b", b"\x00", b"\xff", b"\x00\xff"]
    paths.extend(bytes([i]) for i in range(256))
    paths.extend(rng.bytes(i % 159) for i in range(700))
    paths.extend([b"same", b"same\x00", b"same", b""] * 20)
    compare(paths)

    # Verified common prefix, including one outlier earlier than the shared
    # root; removing a sample-only prefix would silently corrupt ordering.
    root = b"x" * 40 + b"\x00root/path/"
    common = [root + rng.bytes(i % 37) for i in range(1000)]
    compare(common)
    common[91] = b"a" + common[91][1:]
    blob, offsets = compare(common)
    monkeypatch.setattr(nameindex, "_SCOPE_PACK_MAX_BYTES", 0)
    assert nameindex._packed_scope_order(blob, offsets) is None
    monkeypatch.setattr(nameindex, "_SCOPE_PACK_MAX_BYTES", 32 * 1024 * 1024)
    assert nameindex._packed_scope_order(np.zeros(193+1, dtype=np.uint8),
                                        np.array([0,194], dtype=np.int64)) is None


def test_packed_scope_budget_falls_back_to_exact_original_order(monkeypatch):
    monkeypatch.setenv("AUTOFIND_SCOPE_INDEX", "1")
    monkeypatch.setattr(nameindex, "_SCOPE_PACK_MIN_FILES", 1)
    monkeypatch.setattr(nameindex, "_SCOPE_PACK_MAX_BYTES", 0)
    paths = [f"C:/docs/{i % 31}/{'报告' if i % 2 else 'Résumé'}{i}.txt" for i in range(600)]
    rows = [{"id": i+1, "path": path, "name": Path(path).name, "kind": "text",
             "size": 1, "mtime": 1, "char_mask": 0} for i, path in enumerate(paths)]
    index = nameindex.NameIndex.from_rows(rows)
    expected = sorted(range(len(paths)), key=index._scope_key)
    assert index.scope_positions(["c:/docs/2"]).tolist() == [i for i in range(len(paths)) if i % 31 == 2]
    assert index._scope_order.tolist() == expected
