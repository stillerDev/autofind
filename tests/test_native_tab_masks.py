"""Check the packed matcher against independent Python fnmatchcase."""

from fnmatch import fnmatchcase
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from core import native_tab_masks as native
from core import search
from core.embed import HashingEmbedder
from core.query import understand
from core.store import Store, basename


def _index(names, *, unaligned=False):
    paths = [
        f"C:/dir.png/{i % 19}\\İstanbul/Σ/" + name
        for i, name in enumerate((names * (4096 // len(names) + 1))[:4096])
    ]
    lower = [p.lower().encode("utf-8", "surrogatepass") for p in paths]
    bounds = np.cumsum([0] + [len(p) + 1 for p in lower], dtype=np.int64)
    if unaligned:
        bounds = np.frombuffer(b"x" + bounds.tobytes(), dtype=np.int64, offset=1)

    class Packed:
        def __len__(self):
            return len(paths)

    index = Packed()
    index.path_lower_array = np.frombuffer(b"\0".join(lower) + b"\0", dtype=np.uint8)
    index.path_lower_offsets = bounds
    return index, [basename(p.lower()) for p in paths]


@pytest.mark.parametrize("unaligned", [False, True])
def test_native_exact_union_order_and_unicode(unaligned):
    if native._load_filter() is None:
        pytest.skip("optional Windows DLL unavailable")
    names = [
        "фото-77.png",
        "photo_1.png",
        "photo_",
        "xphoto_1.png",
        "PHOTO_ONE.PNG",
        "X]Y",
        "x*y",
        "a",
        "aa",
        "aaa",
        "İSTANBUL",
        "ΟΣ",
        "手帳🌊.png",
        "hi\nthErE.txt",
        "a\ud800x.txt",
        "",
        "目录/猫.jpg",
        "FAKE.PNG/thing.doc",
    ]
    index, names = _index(names, unaligned=unaligned)
    masks = [
        ["photo_*.png"],
        ["a*a"],
        ["a*aa"],
        ["*i̇s*", "φ*", "ο*ς", "*🌊.png"],
        ["a\ud800*.txt"],
        ["*.jpg", "*фото*", "photo_", "*]y"],
        ["X*"],
        ["*\nth*", "*手*"],
        ["nope"],
        ["a*a", "a*a", "*.png"],
        ["*"],
        ["**"],
        ["猫.jpg"],
        ["*目录*"],
    ]
    for items in masks:
        for stride in (1, 2, 4):
            keep = np.arange(len(index)) % stride == 0
            oracle = [
                bool(k) and any(fnmatchcase(n, p) for p in items) for k, n in zip(keep, names)
            ]
            assert native.filter_name_tab(index, keep, items)
            assert keep.tolist() == oracle


def test_rejection_does_not_change_input():
    idx, _ = _index(["alpha", "beta", "beta.txt"])
    keep = np.arange(len(idx)) % 2 == 0
    before = keep.copy()
    for masks in (
        [],
        ["a?"],
        ["[abc]"],
        ["a*b*c"],
        ["*/folder"],
        ["*a\\b"],
        ["\x00"],
        ["a" * 257],
        ["a" * 256 + str(i) for i in range(17)],
    ):
        assert not native.filter_name_tab(idx, keep, masks)
    with patch.object(native, "_load_filter", return_value=None):
        assert not native.filter_name_tab(idx, keep, ["a*"])
    assert np.array_equal(keep, before)
    if native._load_filter() is None:
        pytest.skip("optional Windows DLL unavailable")
    # Fail late, after writing earlier results to scratch, never to caller.
    offset = idx.path_lower_offsets.copy()
    offset[-2] = 2**63 - 1
    idx.path_lower_offsets = offset
    assert not native.filter_name_tab(idx, keep, ["beta*"])
    assert np.array_equal(keep, before)
    idx, _ = _index(["alpha", "nonpath\x00.txt", "beta"])
    keep = np.ones(len(idx), dtype=bool)
    assert not native.filter_name_tab(idx, keep, ["beta*"])
    assert keep.all()
    keep[32:] = False
    assert not native.filter_name_tab(idx, keep, ["beta*"])


def test_matching_respects_opt_out_and_sealed(monkeypatch, tmp_path):
    e = HashingEmbedder()
    with Store(tmp_path / "index.db", e.name, e.dim, ram_bm25=False) as store:
        store.upsert_file(str(tmp_path / "One.png"), 10, 1, "aa", "text")
        store.upsert_file(str(tmp_path / "Nope.txt"), 10, 1, "bb", "text")
        store.commit()
        parsed = understand("sort:newest")
        parsed.masks = ["one*.png"]
        with patch.object(
            native, "filter_name_tab", side_effect=AssertionError("unexpected kernel")
        ):
            for enabled, sealed in (("0", False), ("1", True)):
                monkeypatch.setenv("AUTOFIND_NATIVE_TAB_MASKS", enabled)
                # Isolate the plan's policy decision without changing the DB contents.
                with patch.object(Store, "sealed", new=property(lambda self, value=sealed: value)):
                    result = search.search_page(store, e, "sort:newest", parsed=parsed)
                assert [hit.name for hit in result.hits] == ["One.png"]


def test_missing_optional_export():
    native._load_filter.cache_clear()
    try:
        with patch.object(native, "_checked_library", return_value=SimpleNamespace()):
            assert native._load_filter() is None
    finally:
        native._load_filter.cache_clear()
