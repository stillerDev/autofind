"""The optional Rust listing top-k kernel preserves every ordered path tie."""
from dataclasses import asdict
from unittest.mock import patch

import numpy as np
import pytest

from core import nameindex, native_listing, search
from core.embed import HashingEmbedder
from core.store import Store


def _index(*, surrogate=False):
    rng = np.random.default_rng(2027)
    keys = ["b/x", "A/x", "a/x", "a/x\x00", "A/x", "é/x", "Отчёт/x",
            "Ω/x", "😀/x", "a/x\x00z", "", "a/\x00", "中文/x"]
    if surrogate:
        keys.append("\ud800/x")
    paths = [f"C:/{key}/{i%83}" for i, key in enumerate(rng.choice(keys, size=6100).tolist())]
    paths.extend(["C:/x\x00", "C:/x", "C:/x\x00", "C:/a\x00z"])
    names = [path.rsplit("/", 1)[-1] for path in paths]
    index = nameindex.NameIndex(
        np.arange(len(paths)), np.zeros(len(paths), dtype=np.int64),
        names, [name.lower() for name in names], paths, ["text"] * len(paths),
        np.full(len(paths), 2**63 - 1, dtype=np.int64), np.full(len(paths), -0.0),
    )
    return index


@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize("sort", ["best", "largest", "oldest"])
def test_stable_path_and_numeric_ties(monkeypatch, mapped, sort):
    index = _index()
    if mapped:
        # Same unaligned native i64 offset shape as packed sidecars.
        storage = bytearray(b"?" + index.path_offsets.tobytes())
        index.path_offsets = np.frombuffer(storage, dtype=np.int64, offset=1)
        assert not index.path_offsets.flags.aligned
    positions = np.random.default_rng(19).permutation(len(index)).astype(np.int64)
    positions[-20:] = positions[:20]  # repeated candidate IDs remain stable too

    def run(keep):
        if sort == "best":
            return search._listing_path_prefix(index, positions, keep)
        return search._listing_numeric_prefix(index, positions, sort, keep)

    monkeypatch.setenv("AUTOFIND_NATIVE_LISTING", "0")
    with patch.object(native_listing, "path_prefix_native", side_effect=AssertionError("disabled native called")):
        expected = [run(k) for k in (0, 1, 17, 512, 1220, len(positions), len(positions)+1)]
    monkeypatch.setenv("AUTOFIND_NATIVE_LISTING", "1")
    with patch.object(native_listing, "_load_prefix", return_value=None):
        assert [run(k) for k in (0, 1, 17, 512, 1220, len(positions), len(positions)+1)] == expected

    if native_listing._load_prefix() is None:
        pytest.skip("optional checksummed Windows x64 DLL unavailable")
    for k, want in zip((1, 17, 512, 1220), expected[1:5]):
        assert native_listing.path_prefix_native(index, positions, k, strict_utf8=sort != "best") == want
        assert run(k) == want


def test_surrogates_invalid_layout_and_corrupt_offsets(monkeypatch, tmp_path):
    index = _index(surrogate=True)
    pos = np.arange(len(index), dtype=np.int64)
    monkeypatch.setenv("AUTOFIND_NATIVE_LISTING", "0")
    expected = search._listing_path_prefix(index, pos, 20)
    expected_numeric = search._listing_numeric_prefix(index, pos, "largest", 20)
    monkeypatch.setenv("AUTOFIND_NATIVE_LISTING", "1")
    if native_listing._load_prefix() is not None:
        assert native_listing.path_prefix_native(index, pos, 20) == expected
        assert native_listing.path_prefix_native(index, pos, 20, strict_utf8=True) is None
        assert search._listing_numeric_prefix(index, pos, "largest", 20) == expected_numeric
        for bad in (-1, len(index), 2**63 - 1):
            invalid = pos.copy()
            invalid[-1] = bad
            assert native_listing.path_prefix_native(index, invalid, 20) is None
        offsets = index.path_offsets.copy()
        for bad in (-1, len(index.path_blob_array)+1):
            index.path_offsets = offsets.copy()
            index.path_offsets[-1] = bad
            assert native_listing.path_prefix_native(index, pos, 20) is None
        index.path_offsets = offsets
    assert native_listing.path_prefix_native(index, pos[::2], 20) is None
    assert native_listing.path_prefix_native(index, pos.astype(np.int32), 20) is None
    assert native_listing.path_prefix_native(index, pos, len(pos)) is None
    assert native_listing.path_prefix_native(index, pos, 0) is None

    (tmp_path / "af_listing.dll").write_bytes(b"not a library")
    (tmp_path / "af_listing.sha256").write_text("0"*64, encoding="ascii")
    loader = native_listing._load_prefix
    loader.cache_clear()
    try:
        with patch.object(native_listing, "_DLL_DIR", tmp_path), patch.object(native_listing.C, "CDLL") as load:
            assert loader() is None
            load.assert_not_called()
    finally:
        loader.cache_clear()


def test_full_grouped_listing_payload_with_native_prefix(tmp_path, monkeypatch):
    e = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, e.name, e.dim, ram_bm25=False) as w:
        for i in range(5800):
            if i < 500:
                path = tmp_path / f"report_v{i:03d}.txt"
                digest = f"version{i}"
            elif i < 600:
                path = tmp_path / f"copy{i:04d}" / "a-copy.txt"
                digest = "same"
            else:
                path = tmp_path / f"Отчёт{i:04d}.txt"
                digest = f"u{i}"
            fid = w.upsert_file(str(path), 8192, 1700000000, digest, "text")
            if i % 11 == 0:
                w.set_pin(fid, True)
        w.conn.execute("INSERT INTO usage(file_id,opens,last_open) SELECT id, id%99, 12345 FROM files")
        w.commit()
    monkeypatch.setattr(nameindex, "MMAP_MIN_FILES", 1)
    with Store(db, e.name, e.dim, readonly=True, ram_bm25=False) as r:
        nameindex.NAME_CACHE.clear()
        nameindex.load(r)
        nameindex.NAME_CACHE.clear()
        mapped = nameindex.load(r)
        assert isinstance(mapped.path_blob_array, np.memmap)
        if native_listing._load_prefix() is not None:
            rows = np.arange(len(mapped), dtype=np.int64)
            assert native_listing.path_prefix_native(mapped, rows, 17) == sorted(
                rows.tolist(), key=mapped.path
            )[:17]
        del mapped
        for sort in ("best", "largest", "oldest", "newest", "name"):
            for offset in (0, 510, 513, 1000, 5800):
                for group in (True, False):
                    args = {"sort": sort, "offset": offset, "limit": 17, "group": group}
                    monkeypatch.setenv("AUTOFIND_NATIVE_LISTING", "0")
                    expected = search.search_page(r, e, "ext:txt", **args)
                    monkeypatch.setenv("AUTOFIND_NATIVE_LISTING", "1")
                    actual = search.search_page(r, e, "ext:txt", **args)
                    assert asdict(actual) == asdict(expected), (sort, offset, group)
    nameindex.NAME_CACHE.clear()
