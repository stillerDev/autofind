from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.store import Store
from core.symbols import extract_for

SOURCE = (
    "def \u0444\u0443\u043d\u043a\u0446\u0438\u044f():\n    return 42\n"
    "class \u4e2d\u6587:\n    pass\n"
    "async def e\u0301():\n    return 3\n"
    "def ascii_name():\n    pass\n"
)


def test_python_definitions_accept_actual_unicode_identifiers():
    compile(SOURCE, "<fixture>", "exec")
    assert [(s.name, s.kind, s.line) for s in extract_for("fixture.py", SOURCE)] == [
        ("\u0444\u0443\u043d\u043a\u0446\u0438\u044f", "function", 1),
        ("\u4e2d\u6587", "class", 3),
        ("e\u0301", "function", 5),
        ("ascii_name", "function", 7),
    ]


def test_indexed_unicode_python_symbols_can_be_found(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "fixture.py"
    path.write_text(SOURCE, encoding="utf-8")
    embedder = HashingEmbedder()
    with Store(tmp_path / "index.db", embedder.name, embedder.dim) as store:
        run_index([root], IndexConfig(home=tmp_path / "home"), store, embedder)
        assert [r["name"] for r in store.find_symbols("\u0424\u0423\u041d\u041a\u0426\u0418\u042f")] == [
            "\u0444\u0443\u043d\u043a\u0446\u0438\u044f"
        ]
        assert [r["name"] for r in store.find_symbols("\u4e2d\u6587")] == ["\u4e2d\u6587"]
        assert [r["name"] for r in store.find_symbols("e\u0301")] == ["e\u0301"]


def test_python_symbol_candidates_reject_invalid_names_and_keep_generic_class():
    source = "class Generic[T]:\n    pass\nclass \u00b2invalid:\n    pass\ndef invalid-name():\n    pass"
    assert [(s.name, s.kind) for s in extract_for("fixture.py", source)] == [
        ("Generic", "class")
    ]
