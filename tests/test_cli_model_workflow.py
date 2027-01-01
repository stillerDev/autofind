import json
from types import SimpleNamespace
from unittest.mock import patch

from core import models
from core.cli import _cmd_model
from core.config import IndexConfig


def test_model_status_reports_unreadable_artifact(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AUTOFIND_MODELS_DIR", str(tmp_path))
    artifact = models.Artifact("fixture", "fixture", 3, "unused")
    pack = models.Pack("e5", "fixture", (artifact,), "test")
    with patch.dict(models.PACKS, {"e5": pack}):
        directory = models.pack_dir("e5")
        directory.mkdir()
        (directory / "fixture").write_bytes(b"abc")
        with patch.object(models, "file_sha256", side_effect=PermissionError("read failed")):
            args = SimpleNamespace(action="status", pack="e5")
            assert _cmd_model(args, IndexConfig(home=tmp_path)) == 1
        status = json.loads(capsys.readouterr().out)
        assert not status["available"]
        assert status["problem"] == "fixture: unreadable"


def test_model_download_reports_blocked_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AUTOFIND_MODELS_DIR", str(tmp_path))
    models.pack_dir("e5").write_bytes(b"not a directory")
    args = SimpleNamespace(action="download", pack="e5")
    with patch.object(models.urllib.request, "urlopen") as opener:
        assert _cmd_model(args, IndexConfig(home=tmp_path)) == 1
        opener.assert_not_called()
    captured = capsys.readouterr()
    assert "download failed:" in captured.err
    assert captured.out == ""
