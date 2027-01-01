import pytest

from core.embed import HashingEmbedder
from core.query import understand
from core.search import search_page
from core.store import Store

MB = 1024 * 1024


def test_repeated_size_bounds_are_intersected_in_either_order():
    for text in ("size:>=5mb size:<10mb", "size:<10mb size:>=5mb"):
        parsed = understand(text)
        assert (parsed.size.low, parsed.size.high) == (5 * MB, 10 * MB)


@pytest.mark.parametrize("word", ["", "fixture "])
def test_size_builder_min_and_max_both_constrain_search(tmp_path, word):
    embedder = HashingEmbedder()
    db = tmp_path / "index.db"
    with Store(db, embedder.name, embedder.dim) as store:
        for i, size in enumerate((1, 6, 12)):
            fid = store.upsert_file(str(tmp_path / f"note{i}.txt"), size * MB, i + 1, str(i), "text")
            store.replace_chunks(fid, ["fixture"], None)
        store.commit()
        for filters, names in (
            ("size:>=5mb size:<10mb", ["note1.txt"]),
            ("size:<10mb size:>=5mb", ["note1.txt"]),
            ("size:>=10mb size:<5mb", []),
            ("size:>=5mb size:>=8mb", ["note2.txt"]),
        ):
            page = search_page(store, embedder, word + filters, group=False, limit=10)
            assert [hit.name for hit in page.hits] == names
            assert page.total == len(names)

def test_zero_max_size_filter_selects_only_empty_file(tmp_path):
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        for i, size in enumerate((0, 1, 1024)):
            store.upsert_file(str(tmp_path / f"note{i}.txt"), size, i + 1, str(i), "text")
        store.commit()
        parsed = understand("size:<0b")
        assert parsed.size.high == 0
        page = search_page(store, embedder, "size:<0b", group=False, limit=10)
        assert [hit.name for hit in page.hits] == ["note0.txt"]
        assert page.total == 1
