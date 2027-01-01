from core.api import KIND_MAP
from core.embed import HashingEmbedder
from core.query import understand
from core.search import search_page
from core.store import Store


def test_docs_query_token_matches_existing_documents_category():
    parsed = understand("type:docs")
    assert parsed.kinds == set(KIND_MAP["docs"])
    assert not parsed.exts
    excluded = understand("-type:docs")
    assert excluded.not_kinds == set(KIND_MAP["docs"])
    assert not excluded.not_exts
    # Keep the older documented singular language unchanged.
    assert understand("type:doc").kinds == {"pdf", "docx", "text"}


def test_docs_filter_builder_token_returns_documents_instead_of_docs_extension(tmp_path):
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        expected = set(KIND_MAP["docs"])
        for i, kind in enumerate((*KIND_MAP["docs"], "image", "other")):
            fid = store.upsert_file(str(tmp_path / f"fixture{i}.{kind}"), 100, i + 1, str(i), kind)
            store.replace_chunks(fid, ["fixture words"], None)
        store.commit()
        docs = search_page(store, embedder, "type:docs", group=False, limit=30)
        assert {hit.kind for hit in docs.hits} == expected
        assert docs.total == len(expected)
        ranked = search_page(store, embedder, "fixture type:docs", group=False, limit=30)
        assert {hit.kind for hit in ranked.hits} == expected
        excluded = search_page(store, embedder, "-type:docs", group=False, limit=30)
        assert {hit.kind for hit in excluded.hits} == {"image", "other"}
        assert excluded.total == 2
        old = search_page(store, embedder, "type:doc", group=False, limit=30)
        assert {hit.kind for hit in old.hits} == {"pdf", "docx", "text"}
