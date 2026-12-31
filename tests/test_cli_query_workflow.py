"""CLI result actions follow the same alias expansion as search, without real OS actions."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from core.cli import _cmd_export, _cmd_open_top, _results_markdown, _top_hit
from core.config import IndexConfig
from core.embed import HashingEmbedder
from core.indexer import run_index
from core.store import Store


def _fixture(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    path = root / "notes.txt"
    path.write_text("Quarterly budget review with searchable ordinary words and details", encoding="utf-8")
    config = IndexConfig(home=tmp_path / "home")
    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    store = Store(db, embedder.name, embedder.dim)
    try:
        run_index([root], config, store, embedder)
        store.set_alias("xyzalias", "budget")
        store.commit()
    finally:
        store.close()
    return config, db, embedder, path


def test_export_resolves_alias(tmp_path):
    config, db, _, path = _fixture(tmp_path)
    out = tmp_path / "out.json"
    assert _cmd_export(SimpleNamespace(query="xyzalias", limit=10, format="json", out=out), config, db) == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert [row["path"] for row in payload["hits"]] == [str(path)]


def test_share_and_top_resolution_follow_alias(tmp_path):
    config, db, embedder, path = _fixture(tmp_path)
    store = Store(db, embedder.name, embedder.dim, readonly=True, vector_backend=config.vector_backend)
    try:
        assert str(path) in _results_markdown(store, embedder, "xyzalias", 10)
        hit = _top_hit(store, embedder, "xyzalias")
        assert hit is not None
        assert hit.path == str(path)
    finally:
        store.close()


def test_export_write_error_reports_nonzero_exit(tmp_path, capsys):
    config, db, _, _ = _fixture(tmp_path)
    blocked = tmp_path / "output-directory"
    blocked.mkdir()
    assert _cmd_export(SimpleNamespace(query="budget", limit=10, format="json", out=blocked), config, db) != 0
    output = capsys.readouterr()
    assert "cannot write export" in output.err
    assert "exported" not in output.out


def test_open_top_reports_os_failure_without_false_success(tmp_path, capsys):
    config, db, _, _ = _fixture(tmp_path)
    with patch("core.cli.os.startfile", side_effect=OSError("file unavailable"), create=True):
        assert _cmd_open_top(SimpleNamespace(query="budget"), config, db) != 0
    assert "cannot open" in capsys.readouterr().err
