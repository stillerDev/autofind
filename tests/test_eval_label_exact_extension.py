from core.embed import HashingEmbedder
from core.evaluate import evaluate, matches
from core.store import Store


def test_explicit_extension_label_does_not_match_another_extension():
    assert not matches("C:/docs/report.docx.bak", "report.docx")
    assert not matches("C:/docs/report.docx.bak", "docs/report.docx")
    assert matches("C:/docs/report.docx", "docs/report.docx")
    assert matches("C:/docs/report.docx", "docs/report")
    assert matches("C:/docs/.hidden", ".hidden")
    assert not matches("C:/docs/.hidden.bak", ".hidden")


def test_backup_file_does_not_inflate_evaluation_recall(tmp_path):
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        fid = store.upsert_file(str(tmp_path / "report.docx.bak"), 100, 1, "digest", "text")
        store.replace_chunks(fid, ["fixture words unique"], None)
        store.commit()
        labels = {"queries": [{"q": "fixture words", "expected": ["report.docx"]}]}
        report = evaluate(store, embedder, labels, channels=("bm25",))
        assert report.scores[0].top == [str(tmp_path / "report.docx.bak")]
        assert report.recall == 0.0
        assert report.mrr == 0.0
        labels["queries"][0]["expected"] = ["report.docx.bak"]
        exact = evaluate(store, embedder, labels, channels=("bm25",))
        assert exact.recall == 1.0 and exact.mrr == 1.0
