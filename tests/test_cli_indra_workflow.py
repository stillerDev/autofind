from types import SimpleNamespace
from unittest.mock import patch

from core.cli import _cmd_ocr
from core.config import IndexConfig
from core.ocr import indra


def test_indra_status_reports_unreadable_artifact(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOFIND_INDRA_PACK_DIR", str(tmp_path))
    artifact = indra.Artifact("fixture", 3, "unused")
    (tmp_path / artifact.name).write_bytes(b"abc")
    with patch.object(indra, "INDRA_ARTIFACTS", (artifact,)), patch.object(
        indra, "PACK_FILES", (artifact.name,)
    ), patch.object(indra, "file_sha256", side_effect=PermissionError("read failed")):
        status = indra.indra_status()
    assert not status["available"]
    assert status["problem"] == "fixture: unreadable"


def test_indra_download_reports_blocked_directory(tmp_path, monkeypatch, capsys):
    blocked = tmp_path / "pack"
    blocked.write_bytes(b"not a directory")
    monkeypatch.setenv("AUTOFIND_INDRA_PACK_DIR", str(blocked))
    args = SimpleNamespace(action="download", target="indra")
    with patch.object(indra.urllib.request, "urlopen") as opener:
        assert _cmd_ocr(args, IndexConfig(home=tmp_path)) == 1
        opener.assert_not_called()
    captured = capsys.readouterr()
    assert "download failed:" in captured.err
    assert captured.out == ""


def test_indra_download_does_not_report_ready_on_verify_failure(tmp_path, capsys):
    args = SimpleNamespace(action="download", target="indra")
    with patch.object(indra, "download_pack", return_value=tmp_path), patch.object(
        indra, "verify_pack", return_value="fixture: unreadable"
    ):
        assert _cmd_ocr(args, IndexConfig(home=tmp_path)) == 1
    captured = capsys.readouterr()
    assert "fixture: unreadable" in captured.err
    assert "ready" not in captured.out
