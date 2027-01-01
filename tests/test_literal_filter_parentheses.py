from core.embed import HashingEmbedder
from core.query import understand
from core.search import search_page
from core.store import Store


def test_unquoted_literal_filter_preserves_filename_punctuation():
    assert understand("name:report(1)").names == ["report(1)"]
    assert understand("-name:(1)").not_names == ["(1)"]
    assert understand("content:call()").contents == ["call()"]
    assert understand("path:C:/fixture(1)").in_paths == ["C:/fixture(1)"]


def test_literal_name_and_folder_filters_keep_parentheses_in_real_listing(tmp_path):
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        for i, name in enumerate(("report(1).txt", "report(10).txt", "file1.txt")):
            fid = store.upsert_file(str(tmp_path / "folder(1)" / name), 100, i + 1, str(i), "text")
            store.replace_chunks(fid, [("call()" if i == 0 else "call(123)") + " fixture"], None)
        store.commit()
        cases = (
            ("name:report(1)", {"report(1).txt"}),
            ("-name:(1)", {"report(10).txt", "file1.txt"}),
            ("in:" + str(tmp_path / "folder(1)"), {"report(1).txt", "report(10).txt", "file1.txt"}),
            ('name:"report(1)"', {"report(1).txt"}),
            ("content:call()", {"report(1).txt"}),
            ("-content:call()", {"report(10).txt", "file1.txt"}),
        )
        for query, names in cases:
            page = search_page(store, embedder, query, group=False, limit=10)
            assert {hit.name for hit in page.hits} == names
            assert page.total == len(names)
