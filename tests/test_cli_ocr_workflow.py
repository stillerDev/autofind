"""OCR CLI validates ordinary input and reports unavailable recognition cleanly."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from core.cli import _cmd_ocr
from core.config import IndexConfig
from core.ocr import OcrUnavailable
from core.ocr.engine import OcrResult


def test_unreadable_image_is_a_command_error_not_traceback(tmp_path, capsys):
    config = IndexConfig(home=tmp_path)
    args = SimpleNamespace(action="read", target=str(tmp_path / "missing.png"), lang=None, json=False)
    with patch("core.ocr.ocr_image", side_effect=OcrUnavailable("cannot decode image")):
        assert _cmd_ocr(args, config) != 0
    captured = capsys.readouterr()
    assert "cannot decode image" in captured.err
    assert captured.out == ""


def test_invalid_read_language_is_rejected_before_ocr(tmp_path, capsys):
    config = IndexConfig(home=tmp_path)
    args = SimpleNamespace(action="read", target="fixture.png", lang="not-a-model", json=True)
    with patch("core.ocr.ocr_image") as recognize:
        assert _cmd_ocr(args, config) == 2
        recognize.assert_not_called()
    assert "unknown OCR model" in capsys.readouterr().err


def test_invalid_download_target_is_rejected_without_engine_construction(tmp_path, capsys):
    config = IndexConfig(home=tmp_path)
    args = SimpleNamespace(action="download", target="not-a-model", lang=None, json=False)
    with patch("core.ocr.engine.RapidOcrMulti") as engine, patch("core.ocr.engine.downloaded_models", return_value=[]):
        assert _cmd_ocr(args, config) == 2
        engine.assert_not_called()
    assert "unknown OCR model" in capsys.readouterr().err


def test_valid_mock_ocr_still_returns_json(tmp_path, capsys):
    config = IndexConfig(home=tmp_path)
    args = SimpleNamespace(action="read", target="fixture.png", lang="multi", json=True)
    with patch("core.ocr.ocr_image", return_value=OcrResult(text="hello", engine="fixture")) as recognize:
        assert _cmd_ocr(args, config) == 0
        assert recognize.call_args.args[2] == "rapidocr:multi"
    assert json.loads(capsys.readouterr().out) == {"engine": "fixture", "text": "hello"}
