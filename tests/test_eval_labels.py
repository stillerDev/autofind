"""Evaluation labels must be validated before any benchmark query is run."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.cli import _cmd_eval
from core.config import IndexConfig
from core.evaluate import load_labels


@pytest.mark.parametrize("data", [
    [],
    {"queries": ["report"]},
    {"queries": [{"q": "report", "expected": "report.txt"}]},
    {"queries": [{"q": "report", "expected": {"report.txt": True}}]},
    {"queries": [{"q": "report", "expected": [None]}]},
    {"queries": [{"q": 17, "expected": ["report.txt"]}]},
    {"queries": [{"q": " ", "expected": ["report.txt"]}]},
    {"queries": [{"q": "report", "expected": [" "]}]},
])
def test_malformed_label_schema_is_rejected(tmp_path, data):
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_labels(labels)


def test_eval_cli_reports_schema_error_before_opening_store(tmp_path, capsys):
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps({"queries": [{"q": "report", "expected": "report.txt"}]}), encoding="utf-8")
    db = tmp_path / "index.db"
    db.touch()
    args = SimpleNamespace(labels=labels, limit=10, candidates=200, ablate=False, json=True, verbose=False)
    with patch("core.cli.get_embedder") as embed:
        assert _cmd_eval(args, IndexConfig(home=tmp_path), db) == 2
        embed.assert_not_called()
    captured = capsys.readouterr()
    assert "cannot read labels:" in captured.err
    assert captured.out == ""

@pytest.mark.parametrize("limit,candidates", [(0, 20), (-1, 20), (10, 0), (10, -1)])
def test_eval_cli_rejects_nonpositive_page_or_candidate_limits(tmp_path, capsys, limit, candidates):
    from core.embed import HashingEmbedder
    from core.store import Store

    db = tmp_path / "index.db"
    embedder = HashingEmbedder()
    with Store(db, embedder.name, embedder.dim) as store:
        file_id = store.upsert_file(str(tmp_path / "report.txt"), 12, 1.0, "x" * 64, "text")
        store.replace_chunks(file_id, ["report budget"], None)
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps({"queries": [{"q": "report", "expected": ["report.txt"]}]}), encoding="utf-8")
    args = SimpleNamespace(labels=labels, limit=limit, candidates=candidates, ablate=False, json=True, verbose=False)
    assert _cmd_eval(args, IndexConfig(home=tmp_path), db) == 2
    captured = capsys.readouterr()
    assert "positive" in captured.err
    assert captured.out == ""
