"""CLI writes the window settings consumed by the native shell, not fallback geometry."""
import json
from types import SimpleNamespace

from core.cli import _cmd_config
from core.config import IndexConfig


def test_window_flag_preserves_existing_native_geometry_and_python_geometry(tmp_path, capsys):
    config = IndexConfig(home=tmp_path)
    native = tmp_path / "window.txt"
    fallback = tmp_path / "window.json"
    native.write_text("-20 30 1000 800 1 0 1", encoding="utf-8")
    original = {"x": 12, "y": 45, "width": 900, "height": 700}
    fallback.write_text(json.dumps(original), encoding="utf-8")

    assert _cmd_config(SimpleNamespace(key="start_minimized", value="on"), config) == 0
    assert native.read_text(encoding="utf-8").split() == ["-20", "30", "1000", "800", "1", "1", "1"]
    assert json.loads(fallback.read_text(encoding="utf-8")) == original

    capsys.readouterr()
    assert _cmd_config(SimpleNamespace(key="start_minimized", value=None), config) == 0
    assert json.loads(capsys.readouterr().out) is True


def test_first_native_config_write_uses_shell_default_geometry(tmp_path):
    config = IndexConfig(home=tmp_path)
    assert _cmd_config(SimpleNamespace(key="start_minimized", value="on"), config) == 0
    assert (tmp_path / "window.txt").read_text(encoding="utf-8").split() == [
        "0", "0", "920", "720", "0", "1", "0"
    ]
    assert not (tmp_path / "window.json").exists()


def test_only_boolean_minimize_and_numeric_content_size_are_accepted(tmp_path, capsys):
    config = IndexConfig(home=tmp_path)
    assert _cmd_config(SimpleNamespace(key="content_skip_over_mb", value="on"), config) == 2
    assert "integer number of MB" in capsys.readouterr().err
    assert _cmd_config(SimpleNamespace(key="content_skip_over_mb", value="1"), config) == 0
    settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert type(settings["content_skip_over_mb"]) is int
    assert settings["content_skip_over_mb"] == 1

def test_failed_window_write_returns_command_error(tmp_path, capsys):
    config = IndexConfig(home=tmp_path)
    (tmp_path / "window.txt").mkdir()
    assert _cmd_config(SimpleNamespace(key="start_minimized", value="on"), config) == 2
    captured = capsys.readouterr()
    assert "cannot save setting start_minimized" in captured.err
    assert captured.out == ""
